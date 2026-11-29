"""Fix Proof L2 for TypeScript (integrations/tsc_check.py): tsc output parsing, error multiset comparison, the npm
excuse, tsconfig merging, not_run statuses, and one real tsc run on a three-file git fixture (skipped without tsc)."""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from repojudge.integrations import tsc_check as tc

REAL_TOOLS = Path(os.environ.get("REPOJUDGE_TOOLS_DIR") or Path.home() / "hackatum-tools").expanduser()  # read before conftest blanks it
HAS_TSC = (REAL_TOOLS / "tsc" / "node_modules" / ".bin" / "tsc").exists() and shutil.which("node") is not None
needs_tsc = pytest.mark.skipif(not HAS_TSC, reason="node or the installed tsc is missing")


def err(code, message, file="a.ts", line=1):
    return dict(file=file, line=line, code=code, message=message)


def test_parse_output_relative_paths_continuations_and_global_errors(tmp_path):
    out = (f"{tmp_path}/src/a.ts(3,7): error TS2304: Cannot find name 'Foo'.\n"
           "src/b.ts(10,1): error TS2322: Type 'A' is not assignable to type 'B'.\n"
           "  Property 'x' is missing.\n"
           f"error TS5083: Cannot read file '{tmp_path}/tsconfig.base.json'.\n")
    errors = tc.parse_tsc_output(out, tmp_path)
    assert [(e["file"], e["line"], e["code"]) for e in errors] == [("src/a.ts", 3, "TS2304"), ("src/b.ts", 10, "TS2322"),
                                                                   ("", 0, "TS5083")]
    assert errors[1]["message"].endswith("Property 'x' is missing.")
    assert errors[2]["message"] == "Cannot read file 'tsconfig.base.json'."


def test_moved_errors_cancel_and_line_numbers_are_not_in_the_key():
    before = [err("TS2307", "Cannot find module 'zod'", "a.ts", 3)] * 2
    after = [err("TS2307", "Cannot find module 'zod'", "a.ts", 1), err("TS2307", "Cannot find module 'zod'", "b.ts", 9),
             err("TS2304", "Cannot find name 'X'.", "b.ts", 12)]
    surplus = tc.subtract_error_multisets(after, before)
    assert [(e["file"], e["code"]) for e in surplus] == [("b.ts", "TS2304")]
    assert tc.build_error_key(err("TS1", "see a.ts(3,4) and b.ts:5:6")) == tc.build_error_key(err("TS1", "see a.ts and b.ts"))


def test_only_npm_module_errors_are_excused():
    errors = [err("TS2307", "Cannot find module 'lodash' or its corresponding type declarations."),
              err("TS2307", "Cannot find module './gone' or its corresponding type declarations."),
              err("TS2307", "Cannot find module '@/services/x' or its corresponding type declarations."),
              err("TS2304", "Cannot find name 'AgentPlanService'.")]
    new, excused = tc.split_excused_errors(errors, ["@/"])
    assert [e["reason"] for e in excused] == ["npm package lodash (no node_modules)"]
    assert [e["message"][:6] for e in new] == ["TS2307", "TS2307", "TS2304"]


def test_tsconfig_chain_merges_workspace_packages_and_makes_paths_absolute(tmp_path):
    (tmp_path / "cfg").mkdir()
    (tmp_path / "cfg" / "package.json").write_text('{"name": "@acme/tsconfig"}')
    (tmp_path / "cfg" / "base.json").write_text('{"compilerOptions": {"strict": true, "target": "es2021",}}')
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "tsconfig.json").write_text(
        '// comment\n{"extends": ["@acme/tsconfig/base.json", "./missing.json"], /* x */\n'
        '"compilerOptions": {"target": "es2022", "composite": true, "paths": {"@/*": ["./src/*"]}, "types": ["node"]}}')
    (tmp_path / "app" / "src").mkdir()
    (tmp_path / "app" / "src" / "a.ts").write_text("export const a = 1;\n")
    assert tc.find_owning_tsconfig(tmp_path, "app/src/a.ts") == tmp_path / "app" / "tsconfig.json"
    gen = tc.write_generated_tsconfig(tmp_path, tmp_path / "app" / "tsconfig.json", ["app/src/a.ts"], tmp_path / "g.json")
    cfg = json.loads(gen.read_text())
    opts = cfg["compilerOptions"]
    assert opts["strict"] is True and opts["target"] == "es2022" and opts["composite"] is False and opts["types"] == []
    assert opts["noEmit"] and opts["skipLibCheck"] and opts["allowJs"] is False
    assert opts["paths"] == {"@/*": [str(tmp_path / "app" / "src" / "*")]}
    assert cfg["files"] == [str(tmp_path / "app" / "src" / "a.ts")]
    assert tc.read_path_alias_prefixes(tmp_path, ["app/src/a.ts"]) == ["@/"]


def test_not_run_without_tool_or_without_ts_change(tmp_path):
    res = tc.compile_before_and_after_ts(str(tmp_path), "abc", {"a.ts": b"x"}, [])
    assert res["status"] == "not_run" and "tsc not installed" in res["reason"] and res["new_errors"] == []
    assert set(res) >= {"status", "reason", "units_checked", "errors_before", "errors_after", "new_errors", "excused",
                        "seconds", "tool_version"}


def make_fixture_repo(root: Path) -> tuple[str, str]:
    files = {
        "pkg/tsconfig.json": '{"compilerOptions": {"strict": true, "target": "es2022", "module": "esnext", '
                             '"moduleResolution": "bundler"}}',
        "pkg/src/util.ts": "export function twice(n: number): number {\n  return n * 2;\n}\n",
        "pkg/src/main.ts": "import { twice } from './util';\nimport { z } from 'zod';\n\n"
                           "export const four: number = twice(2);\nexport const s = z;\n",
    }
    for path, text in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
    git = lambda *a: subprocess.run(["git", "-C", str(root), *a], check=True, capture_output=True, text=True).stdout
    git("init", "-q")
    git("add", ".")
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
    return str(root), git("rev-parse", "HEAD").strip()


@needs_tsc
def test_real_tsc_unchanged_is_clean_and_removed_import_is_new_error(tmp_path, monkeypatch):
    tools = tmp_path / "tools"
    (tools / "tsc").mkdir(parents=True)
    (tools / "tsc" / "node_modules").symlink_to(REAL_TOOLS / "tsc" / "node_modules")
    monkeypatch.setenv("REPOJUDGE_TOOLS_DIR", str(tools))
    repo, sha = make_fixture_repo(tmp_path / "repo")
    main = (Path(repo) / "pkg/src/main.ts").read_bytes()
    same = tc.compile_before_and_after_ts(repo, sha, {"pkg/src/main.ts": main}, [])
    assert same["status"] == "ok" and same["new_errors"] == [] and same["errors_before"] >= 1   # 'zod' is baseline
    broken = main.replace(b"import { twice } from './util';\n", b"")
    res = tc.compile_before_and_after_ts(repo, sha, {"pkg/src/main.ts": broken}, [])
    assert res["status"] == "ok" and any("twice" in e["message"] for e in res["new_errors"])
    added = tc.compile_before_and_after_ts(repo, sha, {"pkg/src/main.ts": main + b"import { y } from 'yup';\n"}, [])
    assert added["new_errors"] == [] and added["excused"][0]["reason"].startswith("npm package yup")
    assert (Path(repo) / "pkg/src/main.ts").read_bytes() == main                               # working tree untouched
