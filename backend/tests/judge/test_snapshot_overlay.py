"""Fix Proof re-analysis: an overlay of B + patch must equal a fresh load of a commit with the same change."""
import json
import subprocess

import pytest

from repojudge.judge import manifest_rules
from repojudge.judge.patch_apply import apply_edits, insert_maven_dependency
from repojudge.judge.snapshot_overlay import (ProofBaseError, build_after_state, detect_findings, finding_identity,
                                              load_proof_base, overlay_snapshot)
from repojudge.judge.snapshots import load_snapshot

BARS = {"controller_wmc": 6.0, "repository_query": 10.0}
RESOURCE = "team/src/main/java/de/app/team/web/TeamResource.java"
TEAM_SERVICE = "team/src/main/java/de/app/team/service/TeamService.java"
COURSE_SERVICE = "course/src/main/java/de/app/course/service/CourseService.java"
COURSE_REPO = "course/src/main/java/de/app/course/repository/CourseRepository.java"


def pom(artifact: str, deps=(), packaging="jar") -> str:
    dep_xml = "".join(f"    <dependency>\n      <groupId>de.app</groupId>\n      <artifactId>{d}</artifactId>\n    </dependency>\n"
                      for d in deps)
    return (f"<project>\n  <parent><artifactId>root</artifactId></parent>\n  <artifactId>{artifact}</artifactId>\n"
            f"  <packaging>{packaging}</packaging>\n  <dependencies>\n{dep_xml}  </dependencies>\n</project>\n")


RESOURCE_SRC = """package de.app.team.web;

import de.app.team.service.TeamService;
import org.springframework.http.ResponseEntity;

@RestController
public class TeamResource {

    private final TeamService teamService;

    public TeamResource(TeamService teamService) {
        this.teamService = teamService;
    }

    @PutMapping("teams/{id}")
    public ResponseEntity<String> updateTeam(long id, String name) {
        if (id < 0) {
            return null;
        }
        if (name == null) {
            return null;
        }
        if (name.isEmpty() || name.length() > 10) {
            return null;
        }
        for (int i = 0; i < 3; i++) {
            if (i == id) {
                return null;
            }
        }
        while (id > 100) {
            id--;
        }
        return ResponseEntity.ok(teamService.update(id, name));
    }
}
"""
FILES = {
    "pom.xml": pom("root", packaging="pom"),
    "team/pom.xml": pom("team"),
    "course/pom.xml": pom("course"),
    RESOURCE: RESOURCE_SRC,
    TEAM_SERVICE: ("package de.app.team.service;\n\nimport de.app.course.service.CourseService;\n"
                   "import org.springframework.http.ResponseEntity;\n\n@Service\npublic class TeamService {\n"
                   "    private CourseService courseService;\n\n    public String update(long id, String name) {\n"
                   "        return name;\n    }\n}\n"),
    COURSE_SERVICE: ("package de.app.course.service;\n\nimport de.app.course.repository.CourseRepository;\n\n"
                     "@Service\npublic class CourseService {\n    private CourseRepository repo;\n}\n"),
    COURSE_REPO: "package de.app.course.repository;\n\npublic interface CourseRepository extends JpaRepository<Long, Long> {\n}\n",
}


def git(d, *args) -> str:
    return subprocess.run(["git", "-C", str(d), *args], check=True, capture_output=True, text=True).stdout.strip()


def write_and_commit(d, files: dict, msg: str) -> str:
    for path, text in files.items():
        f = d / path
        if text is None:
            f.unlink()
            continue
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(text if isinstance(text, bytes) else text.encode())
    git(d, "add", "-A")
    git(d, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", msg)
    return git(d, "rev-parse", "HEAD")


@pytest.fixture()
def repo(tmp_path):
    d = tmp_path / "repo"
    d.mkdir()
    git(d, "init", "-q")
    write_and_commit(d, FILES, "base")
    return d


@pytest.fixture()
def out(tmp_path, repo):
    o = tmp_path / "out"
    o.mkdir()
    (o / "judge.json").write_text(json.dumps({"hash": "h123", "b": {"sha": git(repo, "rev-parse", "HEAD")},
                                              "thresholds": BARS}))
    return o


def comparable(findings: list[dict]) -> list[tuple]:
    return [(f["id"], f["kind"], f["key"], json.dumps(f["facts"], sort_keys=True), f["files"], f["evidence"]) for f in findings]


def build_change(base) -> dict[str, bytes | None]:
    """Shrink updateTeam (brain controller), add a service, delete the repository, declare course in team's pom."""
    patch = apply_edits(base.snap.blobs, [
        {"op": "replace_method", "file": RESOURCE, "method": "updateTeam", "start_line": 16,
         "new_source": "public ResponseEntity<String> updateTeam(long id, String name) {\n"
                       "    return ResponseEntity.ok(teamService.update(id, name));\n}"},
        {"op": "create_file", "file": "team/src/main/java/de/app/team/service/TeamUpdateService.java",
         "source": "package de.app.team.service;\n\nimport de.app.course.service.CourseService;\n\n@Service\n"
                   "public class TeamUpdateService {\n    private CourseService courseService;\n}\n"}])
    changed = patch.changed_blobs()
    changed[COURSE_REPO] = None
    changed["team/pom.xml"] = insert_maven_dependency(FILES["team/pom.xml"].encode(), "de.app", "course")
    return changed


def test_load_proof_base_reads_judge_json_and_detects_baseline(repo, out):
    base = load_proof_base(str(repo), out)
    assert base.b_sha == git(repo, "rev-parse", "HEAD") and base.judge_hash == "h123" and base.bars == BARS
    assert base.manifests.kind == "maven" and base.manifests.is_usable()
    kinds = {finding_identity(f) for f in base.baseline}
    assert ("brain_controller", RESOURCE) in kinds and ("layer_leak", TEAM_SERVICE) in kinds
    assert any(k == "rule_divergence" and key.startswith("team|course|transitive-only") for k, key in kinds)
    assert all(f["id"].startswith(f["kind"] + ":") for f in base.baseline)


def test_overlay_equals_a_fresh_load_of_the_same_commit(repo, out):
    base = load_proof_base(str(repo), out)
    changed = build_change(base)
    after = build_after_state(base, changed)
    sha = write_and_commit(repo, changed, "same change, committed")
    fresh = load_snapshot(str(repo), sha)
    fresh_findings = detect_findings(fresh, BARS, manifest_rules.read_manifests(str(repo), sha))
    assert comparable(after.findings) == comparable(fresh_findings)
    assert list(after.snap.blobs) == list(fresh.blobs) and after.snap.blobs == fresh.blobs
    assert list(after.snap.files) == list(fresh.files)
    assert after.snap.model.edge_lines == fresh.model.edge_lines
    assert after.snap.declared == fresh.declared and after.snap.roles == fresh.roles
    assert after.snap.classes == fresh.classes
    gone = {finding_identity(f) for f in base.baseline} - {finding_identity(f) for f in after.findings}
    assert ("brain_controller", RESOURCE) in gone
    assert any(k == "rule_divergence" for k, _ in gone)          # the pom now declares course


def test_overlay_does_not_mutate_the_input_snapshot(repo, out):
    base = load_proof_base(str(repo), out)
    blobs, files, classes = dict(base.snap.blobs), dict(base.snap.files), dict(base.snap.classes)
    edges = dict(base.snap.model.edge_lines)
    overlay_snapshot(base.snap, build_change(base))
    assert base.snap.blobs == blobs and base.snap.files == files and base.snap.classes == classes
    assert base.snap.model.edge_lines == edges


def test_overlay_without_cached_configs_reads_them_from_repo(repo):
    sha = git(repo, "rev-parse", "HEAD")
    snap = load_snapshot(str(repo), sha)
    changed = {RESOURCE: RESOURCE_SRC.replace("while (id > 100)", "while (id > 99)").encode()}
    assert overlay_snapshot(snap, changed, repo=str(repo)).blobs[RESOURCE] == changed[RESOURCE]


def test_unchanged_manifests_are_reused(repo, out):
    base = load_proof_base(str(repo), out)
    after = build_after_state(base, {RESOURCE: RESOURCE_SRC.encode()})
    assert {finding_identity(f) for f in after.findings} == {finding_identity(f) for f in base.baseline}


def test_clear_errors_for_missing_judge_json_and_unknown_commit(repo, tmp_path):
    with pytest.raises(ProofBaseError, match="judge.json not found"):
        load_proof_base(str(repo), tmp_path / "nowhere")
    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "judge.json").write_text(json.dumps({"hash": "h", "b": {"sha": "0" * 40}, "thresholds": BARS}))
    with pytest.raises(ProofBaseError, match="is not in"):
        load_proof_base(str(repo), bad)
    (bad / "judge.json").write_text(json.dumps({"hash": "h"}))
    with pytest.raises(ProofBaseError, match="lacks b.sha"):
        load_proof_base(str(repo), bad)


# --- TypeScript (n8n): the overlay re-parses changed .ts files, so import edges follow added / removed imports -----

TS_FILES = {
    "tsconfig.json": '{"compilerOptions": {"baseUrl": "."}}\n',
    "package.json": '{"name": "app"}\n',
    "src/a.ts": "import { helper } from './b';\n\nexport function useA(): number {\n\treturn helper();\n}\n",
    "src/b.ts": "export function helper(): number {\n\treturn 1;\n}\n",
    "src/c.ts": "export class C {\n\tprivate n = 1;\n}\n",
}


def test_overlay_updates_ts_import_edges_after_adding_and_removing_imports(tmp_path):
    d = tmp_path / "ts"
    d.mkdir()
    git(d, "init", "-q")
    sha = write_and_commit(d, TS_FILES, "base")
    snap = load_snapshot(str(d), sha)
    assert snap.model.file_graph.has_edge("src/a.ts", "src/b.ts")
    patch = apply_edits(snap.blobs, [
        {"op": "add_members", "file": "src/c.ts", "position": "module_end",
         "source": "export interface Shape {\n\tsize: number;\n}"},
        {"op": "remove_imports", "file": "src/a.ts", "imports": ["import { helper } from './b';"]},
        {"op": "add_imports", "file": "src/a.ts", "imports": ["import type { Shape } from './c';"]},
        {"op": "replace_method", "file": "src/a.ts", "method": "useA", "start_line": 3,
         "new_source": "export function useA(s: Shape): number {\n\treturn s.size;\n}"}])
    after = overlay_snapshot(snap, patch.changed_blobs(), str(d))
    assert after.model.file_graph.has_edge("src/a.ts", "src/c.ts")
    assert not after.model.file_graph.has_edge("src/a.ts", "src/b.ts")
    assert snap.model.file_graph.has_edge("src/a.ts", "src/b.ts")          # input snapshot untouched
    fresh = load_snapshot(str(d), write_and_commit(d, {p: c.after for p, c in patch.changes.items()}, "patched"))
    assert sorted(fresh.model.file_graph.edges) == sorted(after.model.file_graph.edges)
