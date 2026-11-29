"""Fix Proof gates: one passing and one failing patch per gate, on the synthetic Spring fixture (TeamResource brain
controller, bar controller_wmc=20) with scripted edits; JDT and the project build are faked."""
import pytest

from repojudge.judge import fix_proof_gates as G
from repojudge.judge import patch_apply, snapshot_overlay
from repojudge.judge.fix_proof_types import EditError
from repojudge.selftest import fix_proof_decoys as D


@pytest.fixture(scope="module")
def base(tmp_path_factory):
    return D.build_fixture_base(tmp_path_factory.mktemp("fixture") / "repo")


@pytest.fixture(scope="module")
def card(base):
    return base.judged["findings"][0]


def decoy_edits(base, name):
    return next(d["edits"] for d in D.build_decoys(base) if d["name"] == name)


def apply_and_reanalyze(base, edits):
    patch = patch_apply.apply_edits(base.snap.blobs, edits)
    return patch, snapshot_overlay.build_after_state(base, patch.changed_blobs())


def fake_compile(result):
    return lambda repo, sha, changed, extra_units: dict(result)


# ------------------------------------------------------------------ G1

def test_g1_passes_for_a_clean_patch_and_git_apply_accepts_it(base, card):
    edits = D.build_correct_move()
    patch, _ = apply_and_reanalyze(base, edits)
    gate = G.check_applies(base, card, patch, edits)
    assert gate.status == "passed" and gate.evidence["git_apply_check"] == "ok"
    assert gate.evidence["edits"] == 3 and {f["path"] for f in gate.evidence["files"]} == {D.RESOURCE, D.SERVICE}


def test_g1_fails_on_an_edit_error_and_on_an_empty_patch(base, card):
    edits = [dict(op="replace_method", file=D.RESOURCE, method="noSuchMethod", start_line=3, new_source="void x() {}")]
    with pytest.raises(EditError) as err:
        patch_apply.apply_edits(base.snap.blobs, edits)
    gate = G.check_applies(base, card, None, edits, err.value)
    assert gate.status == "failed" and gate.evidence["edit_index"] == 0 and "Edit 1 of 1" in gate.summary
    empty = patch_apply.apply_edits(base.snap.blobs, [])
    assert G.check_applies(base, card, empty, []).status == "failed"


# ------------------------------------------------------------------ G2

def test_g2_passes_inside_the_subject_and_its_service(base, card):
    patch, _ = apply_and_reanalyze(base, D.build_correct_move())
    gate = G.check_scope(base, card, patch)
    assert gate.status == "passed" and D.SERVICE in gate.evidence["allowed_files"]


def test_g2_fails_when_the_patch_writes_a_test_file(base, card):
    patch, _ = apply_and_reanalyze(base, decoy_edits(base, "edits_a_test_file"))
    gate = G.check_scope(base, card, patch)
    assert gate.status == "failed" and "test code" in gate.summary


# ------------------------------------------------------------------ G3

def test_g3_passes_when_the_brain_controller_is_gone_and_records_metric_and_prediction(base, card):
    _patch, after = apply_and_reanalyze(base, D.build_correct_move())
    gate = G.check_finding_gone(base, card, after)
    assert gate.status == "passed" and gate.evidence["detectors_cleared"] == ["brain_controller"]
    assert gate.evidence["measured"] == dict(metric="wmc", before=22, after=10, bar=20.0)
    assert gate.evidence["predicted"]["after"] == 9 and gate.evidence["predicted"]["source"] == "what_if"


def test_g3_fails_when_the_logic_is_only_copied(base, card):
    copy_only = [e for e in D.build_correct_move() if e["file"] == D.SERVICE]
    _patch, after = apply_and_reanalyze(base, copy_only)
    gate = G.check_finding_gone(base, card, after)
    assert gate.status == "failed" and "still there" in gate.summary and "22 -> 22" in gate.summary


# ------------------------------------------------------------------ G4

def test_g4_passes_and_records_the_receiving_service(base, card):
    _patch, after = apply_and_reanalyze(base, D.build_correct_move())
    gate = G.check_nothing_worse(base, card, after)
    assert gate.status == "passed" and gate.evidence["receivers"] == [dict(path=D.SERVICE, before=2, after=15, headroom=32)]
    assert "not re-run" in gate.evidence["note"]


def test_g4_fails_when_web_types_land_in_the_service(base, card):
    _patch, after = apply_and_reanalyze(base, decoy_edits(base, "moves_response_entity"))
    gate = G.check_nothing_worse(base, card, after)
    assert gate.status == "failed" and gate.evidence["new_findings"] == [dict(kind="layer_leak", key=D.SERVICE)]


# ------------------------------------------------------------------ G6

def test_g6_passes_for_a_real_move(base, card):
    patch, after = apply_and_reanalyze(base, D.build_correct_move())
    gate = G.check_not_gamed(base, card, patch, after)
    c = gate.evidence["conservation"]
    assert gate.status == "passed" and c["literals_kept"] == c["literals_removed"] == 6 and c["calls_kept"] == c["calls_removed"]


def test_g6_fails_for_a_stub_a_fqn_dodge_and_a_suppression(base, card):
    for name, words in (("stub_instead_of_move", "deleted, not moved"), ("fqn_instead_of_import", "fully qualified")):
        patch, after = apply_and_reanalyze(base, decoy_edits(base, name))
        gate = G.check_not_gamed(base, card, patch, after)
        assert gate.status == "failed" and words in gate.summary, (name, gate.summary)
    suppressed = D.build_correct_move()
    suppressed[1] = dict(suppressed[1], source='@SuppressWarnings("unused")\n' + suppressed[1]["source"])
    patch, after = apply_and_reanalyze(base, suppressed)
    gate = G.check_not_gamed(base, card, patch, after)
    assert gate.status == "failed" and "suppression" in gate.summary and gate.evidence["offending"]["file"] == D.SERVICE


# ------------------------------------------------------------------ G7

def test_g7_passes_when_endpoints_keep_annotations_and_signatures(base, card):
    patch, after = apply_and_reanalyze(base, D.build_correct_move())
    gate = G.check_api_unchanged(base, card, patch, after)
    assert gate.status == "passed" and dict(file=D.RESOURCE, endpoints=3, security=3) in gate.evidence["files"]


def test_g7_fails_when_request_body_is_dropped(base, card):
    patch, after = apply_and_reanalyze(base, decoy_edits(base, "drops_request_body"))
    gate = G.check_api_unchanged(base, card, patch, after)
    assert gate.status == "failed" and gate.evidence["difference"]["method"] == "updateTeam"


# ------------------------------------------------------------------ G5

def test_g5_passes_with_a_clean_jdt_result_and_lists_dependent_units(base, card):
    patch, _ = apply_and_reanalyze(base, D.build_correct_move())
    seen = {}

    def compile_check(repo, sha, changed, extra_units):
        seen.update(changed=sorted(changed), extra=extra_units)
        return dict(status="ok", units_checked=2, errors_before=4, errors_after=4, new_errors=[], excused=[])
    gate = G.check_source_compile(base, card, patch, compile_check)
    assert gate.status == "passed" and seen["changed"] == [D.SERVICE, D.RESOURCE]
    assert all(u.endswith(".java") and u not in seen["changed"] for u in seen["extra"])


def test_g5_fails_on_the_import_rule_without_jdt_and_on_new_jdt_errors(base, card):
    patch, _ = apply_and_reanalyze(base, decoy_edits(base, "import_removed_still_used"))
    gate = G.check_source_compile(base, card, patch, fake_compile(dict(status="not_run", reason="no java")))
    assert gate.status == "failed" and gate.evidence["unresolved"][0]["type"] == "Team"
    patch, _ = apply_and_reanalyze(base, D.build_correct_move())
    errors = [dict(file=D.SERVICE, line=20, message="x cannot be resolved")]
    gate = G.check_source_compile(base, card, patch, fake_compile(dict(status="ok", new_errors=errors)))
    assert gate.status == "failed" and "TeamService.java:20" in gate.summary
    gate = G.check_source_compile(base, card, patch, fake_compile(dict(status="not_run", reason="no java")))
    assert gate.status == "not_run" and "no java" in gate.summary


# ------------------------------------------------------------------ G8, G9

def test_g8_not_run_passed_and_failed(base, card):
    patch, _ = apply_and_reanalyze(base, D.build_correct_move())
    gate = G.check_project_build(base, patch, env_finder=lambda name, sha: None, tree_compiler=lambda env, ch: {})
    assert gate.status == "not_run" and "not prepared" in gate.summary
    env = lambda name, sha: dict(repo_name=name)
    ok = G.check_project_build(base, patch, env, lambda e, ch: dict(status="passed", seconds=41.2, task="compileJava", jdk="25"))
    assert ok.status == "passed" and ok.evidence["task"] == "compileJava"
    bad = G.check_project_build(base, patch, env, lambda e, ch: dict(status="failed", task="compileJava",
                                                                      errors=[dict(file=D.SERVICE, line=3, message="boom")]))
    assert bad.status == "failed" and "TeamService.java:3" in bad.summary


def test_g9_is_never_run_and_lists_related_tests(base, card):
    gate = G.list_tests_not_run(base, card)
    assert gate.status == "not_run" and gate.evidence["related_tests"] == [D.TEST_FILE]


# ------------------------------------------------------------------ v2 fixtures: a promiscuous controller, an interface

from repojudge.judge.fix_proof_types import FileChange, Patch  # noqa: E402
from repojudge.judge.snapshots import load_snapshot  # noqa: E402

COURSE = "src/main/java/de/app/course/web/CourseResource.java"
USERS = "src/main/java/de/app/user/repository/UserRepository.java"
LOOKUP = "src/main/java/de/app/user/repository/UserLookup.java"
A_SVC = "src/main/java/de/app/a/service/AService.java"
B_SVC = "src/main/java/de/app/b/service/BService.java"


def build_endpoint(i: int, path: str | None = None) -> str:
    return (f'    @GetMapping("{path or f"courses/{{id}}/a{i}"}")\n    @EnforceAtLeastTutor\n'
            f'    public ResponseEntity<String> getA{i}(@PathVariable Long id) {{\n'
            f'        return ResponseEntity.ok(courseService.load("a{i}", id));\n    }}\n')


def build_controller(name: str, numbers, base_path: str = "api/", path=None) -> str:
    return ("package de.app.course.web;\n\nimport de.app.course.service.CourseService;\n"
            "import org.springframework.http.ResponseEntity;\nimport org.springframework.web.bind.annotation.GetMapping;\n"
            "import org.springframework.web.bind.annotation.PathVariable;\n"
            "import org.springframework.web.bind.annotation.RequestMapping;\n"
            "import org.springframework.web.bind.annotation.RestController;\n\n"
            f'@RestController\n@RequestMapping("{base_path}")\npublic class {name} {{\n\n'
            "    private final CourseService courseService;\n\n"
            f"    public {name}(CourseService courseService) {{\n        this.courseService = courseService;\n    }}\n\n"
            + "\n".join(build_endpoint(i, path(i) if path else None) for i in numbers) + "}\n")


V2_FILES = {
    COURSE: build_controller("CourseResource", range(1, 13)),
    "src/main/java/de/app/course/service/CourseService.java":
        "package de.app.course.service;\n\n@Service\npublic class CourseService {\n\n"
        "    public String load(String what, Long id) {\n        return what + id;\n    }\n}\n",
    USERS: "package de.app.user.repository;\n\npublic class UserRepository {\n\n"
           "    public String findLogin(Long id) {\n        return \"u\" + id;\n    }\n}\n",
    A_SVC: "package de.app.a.service;\n\nimport de.app.user.repository.UserRepository;\n\n@Service\npublic class AService {\n\n"
           "    private final UserRepository users;\n\n    public AService(UserRepository users) {\n        this.users = users;\n    }\n\n"
           "    public String login(Long id) {\n        return users.findLogin(id);\n    }\n}\n",
    B_SVC: "package de.app.b.service;\n\nimport de.app.user.repository.UserRepository;\n\n@Service\npublic class BService {\n\n"
           "    private final UserRepository users;\n\n    public BService(UserRepository users) {\n        this.users = users;\n    }\n}\n",
}


@pytest.fixture(scope="module")
def v2(tmp_path_factory):
    d = tmp_path_factory.mktemp("v2") / "repo"
    d.mkdir(parents=True)
    for p, t in V2_FILES.items():
        (d / p).parent.mkdir(parents=True, exist_ok=True)
        (d / p).write_text(t)
    sha = D.write_fixture_repo.__globals__["run_git"]  # reuse the decoy module's git helper
    for args in (["init", "-q"], ["add", "-A"], ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "m"]):
        sha(d, *args, env=dict(__import__("os").environ, GIT_AUTHOR_DATE=D.FIXTURE_DATE, GIT_COMMITTER_DATE=D.FIXTURE_DATE))
    head = sha(d, "rev-parse", "HEAD").strip()
    snap = load_snapshot(str(d), head)
    snapshot_overlay.remember_model_configs(str(d), head)
    from repojudge.judge import manifest_rules
    from repojudge.judge.fix_proof_types import ProofBase
    man = manifest_rules.build_manifests(manifest_rules.read_manifest_texts(str(d), head))
    baseline = snapshot_overlay.detect_findings(snap, D.FIXTURE_BARS, man)
    prom = next(f for f in baseline if f["kind"] == "promiscuous_controller" and f["key"] == COURSE)
    cards = [dict(id=prom["id"], kind="promiscuous_controller", detectors=["promiscuous_controller"], files=[COURSE],
                  facts=prom["facts"], title=prom["title"], position=1,
                  what_if=dict(action="split CourseResource.java into 2 controllers by route group")),
             dict(id="unstable_interface:u", kind="unstable_interface", detectors=["unstable_interface"], files=[USERS],
                  facts=dict(co_changing_dependents=2, examples=[A_SVC, B_SVC], fan_in=2), title="UI", position=2,
                  what_if=dict(action="put a stable interface in front of UserRepository.java"))]
    judged = dict(hash="v2", b=dict(sha=head), thresholds=D.FIXTURE_BARS, findings=cards)
    return ProofBase(str(d), d, judged, snap, D.FIXTURE_BARS, man, baseline, head, "v2")


def make_patch(base, texts: dict) -> Patch:
    changes = {p: FileChange(p, base.snap.blobs.get(p), t.encode()) for p, t in texts.items()}
    return Patch(changes, patch_apply.build_unified_diff(changes))


def reanalyze(base, patch):
    return snapshot_overlay.build_after_state(base, patch.changed_blobs())


def split_patch(v2, moved, name="CourseExtraResource", base_path="api/", path=None):
    keep = [i for i in range(1, 13) if i not in moved]
    return make_patch(v2, {COURSE: build_controller("CourseResource", keep),
                           COURSE.replace("CourseResource", name): build_controller(name, moved, base_path, path)})


def test_g3_g6_g7_pass_for_a_split_controller_with_endpoints_moved_to_a_new_controller(v2):
    card = v2.judged["findings"][0]
    patch = split_patch(v2, range(7, 13), base_path="api/courses/", path=lambda i: f"{{id}}/a{i}")
    after = reanalyze(v2, patch)
    g3 = G.check_finding_gone(v2, card, after)
    assert g3.status == "passed", g3.summary
    assert G.check_scope(v2, card, patch).status == "passed"
    g6 = G.check_not_gamed(v2, card, patch, after)
    assert g6.status == "passed", g6.summary
    g7 = G.check_api_unchanged(v2, card, patch, after)
    assert g7.status == "passed" and g7.evidence["endpoints"] == 12 and g7.evidence["moved"] == 6, g7.summary


def test_g3_fails_when_the_split_creates_a_new_promiscuous_controller(v2):
    card = v2.judged["findings"][0]
    after = reanalyze(v2, split_patch(v2, range(2, 13)))
    gate = G.check_finding_gone(v2, card, after)
    assert gate.status == "failed" and "moved instead of going away" in gate.summary
    assert gate.evidence["new_same_kind"] == [COURSE.replace("CourseResource", "CourseExtraResource")]


def test_g7_fails_when_a_split_drops_an_endpoint(v2):
    card = v2.judged["findings"][0]
    patch = make_patch(v2, {COURSE: build_controller("CourseResource", range(1, 7)),
                            COURSE.replace("CourseResource", "CourseExtraResource"):
                                build_controller("CourseExtraResource", range(7, 12))})
    gate = G.check_api_unchanged(v2, card, patch, reanalyze(v2, patch))
    assert gate.status == "failed" and gate.evidence["difference"]["method"] == "getA12" and "removed" in gate.summary


def interface_patch(a_imports_both: bool = False) -> dict:
    lookup = "package de.app.user.repository;\n\npublic interface UserLookup {\n\n    String findLogin(Long id);\n}\n"
    a = V2_FILES[A_SVC].replace("import de.app.user.repository.UserRepository;",
                                "import de.app.user.repository.UserLookup;" +
                                ("\nimport de.app.user.repository.UserRepository;" if a_imports_both else ""))
    a = a.replace("private final UserRepository users", "private final UserLookup users") \
        .replace("AService(UserRepository users)", "AService(UserLookup users)")
    if a_imports_both:
        a = a.replace("    public String login", "    private UserRepository raw;\n\n    public String login")
    users = V2_FILES[USERS].replace("public class UserRepository {", "public class UserRepository implements UserLookup {")
    return {LOOKUP: lookup, A_SVC: a, USERS: users}


def test_g3_passes_when_touched_dependents_adopt_the_new_interface(v2):
    card = v2.judged["findings"][1]
    patch = make_patch(v2, interface_patch())
    after = reanalyze(v2, patch)
    gate = G.check_finding_gone(v2, card, after)
    assert gate.status == "passed", gate.summary
    assert gate.evidence["measured"] == dict(metric="dependents_on_interface", before=0, after=1, listed=2)
    assert "1 of 2 listed dependents" in gate.summary and "cannot be re-measured" in gate.summary
    assert G.check_scope(v2, card, patch).status == "passed"
    assert G.check_not_gamed(v2, card, patch, after).status == "passed"      # header gained `implements UserLookup`


def test_g3_fails_when_a_touched_dependent_still_imports_the_subject(v2):
    card = v2.judged["findings"][1]
    gate = G.check_finding_gone(v2, card, reanalyze(v2, make_patch(v2, interface_patch(a_imports_both=True))))
    assert gate.status == "failed" and "AService.java still imports UserRepository.java" in gate.summary


def test_g6_fails_on_a_header_change_beyond_a_new_interface(v2):
    card = v2.judged["findings"][1]
    texts = interface_patch()
    texts[USERS] = V2_FILES[USERS].replace("public class UserRepository {", "public final class UserRepository {")
    patch = make_patch(v2, texts)
    gate = G.check_not_gamed(v2, card, patch, reanalyze(v2, patch))
    assert gate.status == "failed" and "class header changed" in gate.summary
