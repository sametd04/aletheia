"""Fix Proof L2 (integrations/jdt_check.py + scripts/jdt-check/DiffCompile.java): error multiset comparison, the
library excuse rules, source-root detection, not_run statuses, and one real JDT run on a two-file fixture."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from repojudge.integrations import jdt_check as jc

REAL_TOOLS = Path(os.environ.get("REPOJUDGE_TOOLS_DIR") or Path.home() / "hackatum-tools").expanduser()  # read before conftest blanks it
HAS_TOOL = (REAL_TOOLS / "jdt-check" / "classes" / "DiffCompile.class").exists() \
    and (REAL_TOOLS / "designite" / "DesigniteJava.jar").exists() and shutil.which("java") is not None
needs_jdt = pytest.mark.skipif(not HAS_TOOL, reason="java or the compiled jdt-check tool is missing")
REPO = jc.RepoNames({"de.app.web", "de.app.service"}, {"TeamService", "TeamResource"})


def err(message, file="A.java", line=1, missing=False):
    return dict(file=file, line=line, message=message, id=1, missing_hierarchy=missing)


def test_moved_errors_cancel_across_units_and_surplus_is_new():
    before = [err("ResponseEntity cannot be resolved to a type", "Web.java", 10)] * 2
    after = [err("ResponseEntity cannot be resolved to a type", "Web.java", 3),
             err("ResponseEntity cannot be resolved to a type", "Service.java", 40),
             err("ResponseEntity cannot be resolved to a type", "Service.java", 41)]
    surplus = jc.subtract_error_multisets(after, before)
    assert [(e["file"], e["line"]) for e in surplus] == [("Service.java", 41)]       # one extra, not three


def test_library_excuses_need_an_explicit_import_from_outside_the_repo():
    src = "package de.app.service;\nimport org.springframework.http.ResponseEntity;\nimport de.app.web.Missing;\n"
    excuse = lambda m, missing=False: jc.find_excuse(err(m, missing=missing), REPO, src)
    assert "library" in excuse("ResponseEntity cannot be resolved to a type")
    assert excuse("Missing cannot be resolved to a type") is None                    # in-repo package: a real error
    assert excuse("Other cannot be resolved to a type") is None                      # not imported at all
    assert "library import" in excuse("The import org.springframework cannot be resolved")
    assert excuse("The import de.app.web.Gone cannot be resolved") is None
    assert "library type" in excuse("The method f() from the type X refers to the missing type HttpHeaders")
    assert excuse("The method f() from the type X refers to the missing type TeamService") is None
    assert "supertype" in excuse("The method save(Team) is undefined for the type TeamRepository", missing=True)
    assert excuse("The method save(Team) is undefined for the type TeamRepository") is None


def test_dropped_library_import_is_a_new_error_not_a_cancellation():
    with_import = "import org.springframework.http.ResponseEntity;\nclass A {}"
    without = "class A {}"
    msg = "ResponseEntity cannot be resolved to a type"
    before = jc.list_errors({"A.java": [dict(id=1, line=5, message=msg, error=True)]}, {"A.java": with_import}, REPO)
    after = jc.list_errors({"A.java": [dict(id=1, line=5, message=msg, error=True)]}, {"A.java": without}, REPO)
    new, excused = jc.split_excused_errors(jc.subtract_error_multisets(after, before), REPO, {"A.java": without})
    assert len(new) == 1 and new[0]["message"].endswith(jc.NOT_IMPORTED) and excused == []
    star = "import org.springframework.http.*;\nclass A {}"                          # a wildcard could supply it
    assert jc.build_error_key(msg, star, REPO) == msg
    assert jc.build_error_key("TeamService cannot be resolved to a type", without, REPO).endswith("type")


def test_source_layout_detects_roots_and_skips_templates(tmp_path):
    for rel, pkg in [("src/main/java/de/app/A.java", "de.app"), ("src/test/java/de/app/T.java", "de.app"),
                     ("templates/x/Y.java", "${packageName}")]:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(f"package {pkg};\nclass X {{}}\n")
    layout = jc.read_or_detect_source_layout(tmp_path)
    assert layout["roots"] == ["src/main/java", "src/test/java"] and layout["packages"] == ["de.app"]
    assert jc.read_or_detect_source_layout(tmp_path) == layout                       # cached


def test_not_run_without_tool():
    r = jc.compile_before_and_after("/nonexistent", "abc", {"A.java": b"class A {}"}, [])
    assert r["status"] == "not_run" and "not installed" in r["reason"] and r["new_errors"] == []


def test_crash_is_not_run_never_ok(tmp_path, monkeypatch):
    def crash(*a, **k):
        raise jc.DiffCompileError("DiffCompile failed (exit 1: OutOfMemoryError)")
    monkeypatch.setattr(jc, "find_diff_compiler", lambda: tmp_path)
    monkeypatch.setattr(jc, "export_java_tree_once", lambda repo, sha: tmp_path)
    monkeypatch.setattr(jc, "run_diff_compiler", crash)
    r = jc.compile_before_and_after("r", "s", {"A.java": b"package p;\nclass A {}"}, [])
    assert r["status"] == "not_run" and "OutOfMemoryError" in r["reason"]


# ---------------------------------------------------------------- real JDT

def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def _fixture_repo(tmp_path):
    repo = tmp_path / "repo"
    files = {"src/main/java/p/A.java": "package p;\npublic class A {\n    int use(B b) { return b.m(); }\n}\n",
             "src/main/java/p/B.java": "package p;\nimport java.util.List;\npublic class B {\n    public int m() { return 1; }\n}\n"}
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "fixture")
    return repo, _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def jdt_tools(tmp_path, monkeypatch):
    tools = tmp_path / "tools"
    (tools / "jdt-check").mkdir(parents=True)
    (tools / "designite").mkdir()
    (tools / "jdt-check" / "classes").symlink_to(REAL_TOOLS / "jdt-check" / "classes")
    (tools / "designite" / "DesigniteJava.jar").symlink_to(REAL_TOOLS / "designite" / "DesigniteJava.jar")
    monkeypatch.setenv("REPOJUDGE_TOOLS_DIR", str(tools))


@needs_jdt
def test_real_jdt_unchanged_is_clean_and_broken_caller_is_caught(tmp_path, jdt_tools):
    repo, sha = _fixture_repo(tmp_path)
    b = "src/main/java/p/B.java"
    same = jc.compile_before_and_after(str(repo), sha, {b: (repo / b).read_bytes()}, ["src/main/java/p/A.java"])
    assert same["status"] == "ok" and same["units_checked"] == 2 and same["new_errors"] == []
    renamed = (repo / b).read_bytes().replace(b"int m()", b"int n()")
    broken = jc.compile_before_and_after(str(repo), sha, {b: renamed}, ["src/main/java/p/A.java"])
    assert broken["status"] == "ok" and broken["new_error_count"] == 1
    assert broken["new_errors"][0]["file"] == "src/main/java/p/A.java" and "m()" in broken["new_errors"][0]["message"]
    deleted = jc.compile_before_and_after(str(repo), sha, {b: None}, ["src/main/java/p/A.java"])
    assert deleted["status"] == "ok" and deleted["new_error_count"] >= 1          # the stub hides the base copy
