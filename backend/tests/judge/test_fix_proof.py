"""Fix Proof orchestration: target selection with reasons, the LLM packet, prove_finding with a fake proposer (retry
after a G3 rejection), the Tier 0 Maven fix, the verdict label table and the deterministic proof hash."""
import copy
import os
import subprocess

import pytest

from repojudge.judge import fix_proof as FP
from repojudge.judge import fix_proof_gates as G
from repojudge.judge import manifest_rules, snapshot_overlay, whatif
from repojudge.judge.fix_proof_types import Attempt, FileChange, Gate, Patch, ProofBase
from repojudge.judge.snapshots import load_snapshot
from repojudge.selftest import fix_proof_decoys as D

JDT_OK = dict(status="ok", units_checked=2, errors_before=0, errors_after=0, new_errors=[], excused=[], seconds=1.5)


@pytest.fixture(scope="module")
def base(tmp_path_factory):
    return D.build_fixture_base(tmp_path_factory.mktemp("fixture") / "repo")


@pytest.fixture(scope="module")
def card(base):
    return base.judged["findings"][0]


@pytest.fixture
def jdt_ok(monkeypatch):
    monkeypatch.setattr(G, "run_compile_check", lambda base, patch, compile_check=None: dict(JDT_OK))


class FakeProposer:
    """Attempt 1: copies the logic into the service but leaves it in the controller (G3 fails); attempt 2: the move."""

    def __init__(self, replies):
        self.replies, self.feedback = list(replies), []

    def __call__(self, packet, feedback, usage, cache_dir):
        self.feedback.append(feedback)
        reply = self.replies.pop(0)
        return reply, dict(prompt_sha=f"sha{len(self.feedback)}", cache_hit=False, error=None, model="fake-model",
                           usage=dict(input_tokens=1000, output_tokens=200, usd=0.01))


def copy_only_reply():
    return dict(summary="copy", edits=[e for e in D.build_correct_move() if e["file"] == D.SERVICE], moved=[])


def correct_reply():
    return dict(summary="move updateTeam logic into TeamService", edits=D.build_correct_move(),
                moved=[{"from": "TeamResource.updateTeam", "to": "TeamService.updateTeam"}])


# ------------------------------------------------------------------ select_targets

def test_select_targets_attempts_every_kind_with_a_structural_form_and_explains_the_rest(base, card):
    big = copy.deepcopy(card)
    big.update(id="file:big", position=2, facts=dict(card["facts"], bar=1))
    promiscuous = dict(id="file:prom", kind="promiscuous_controller", position=3, title="P", files=[D.RESOURCE],
                       facts={"promiscuous_controller": dict(routes=14, services=4)},
                       what_if=dict(action="split TeamResource.java into 2 controllers by route group"))
    history = dict(id="modularity_violation:1", kind="modularity_violation", position=4, title="H", files=[D.RESOURCE])
    crossing = dict(id="crossing:1", kind="crossing", position=5, title="C", files=[D.SERVICE], facts=dict(fan_in=1))
    missing = dict(id="god_class:1", kind="god_class", position=6, title="G", files=["src/main/java/Gone.java"])
    resource = dict(id="crossing:2", kind="crossing", position=7, title="R", files=["src/main/resources/a.yml"])
    judged = dict(base.judged, findings=[card, big, promiscuous, history, crossing, missing, resource])
    b = ProofBase(base.repo, base.out, judged, base.snap, base.bars, base.manifests, base.baseline, base.b_sha, base.judge_hash)
    eligible, skipped = FP.select_targets(b, [], 10)
    assert [f["id"] for f in eligible] == [card["id"], "file:big", "file:prom", "crossing:1"]
    reasons = {s["id"]: s["reason"] for s in skipped}
    assert "no structural form" in reasons["modularity_violation:1"] and "co-change" in reasons["modularity_violation:1"]
    assert "missing at B" in reasons["god_class:1"] and "not Java or TypeScript" in reasons["crossing:2"]
    eligible, skipped = FP.select_targets(b, ["file:prom", "nope"], 10)
    assert [f["id"] for f in eligible] == ["file:prom"] and {s["id"] for s in skipped} == {"nope"}


def test_split_controller_packet_names_the_strategy_and_the_bars(base):
    promiscuous = dict(id="file:prom", kind="promiscuous_controller", position=3, title="P", files=[D.RESOURCE],
                       facts={"promiscuous_controller": dict(routes=14, services=4)},
                       what_if=dict(action="split TeamResource.java into 2 controllers by route group"))
    p = FP.build_patch_packet(base, promiscuous)
    assert p["strategy"]["name"] == "split_controller" and "into 2 controllers" in p["strategy"]["text"]
    assert p["success"]["must_reach"] == dict(routes=10, services=3) and p["language"] == "java"
    assert p["allowed_new_files"]["count"] == 4 and D.SERVICE in p["allowed_files"]
    assert [r["file"] for r in p["related"]] == [D.SERVICE] and "fix" not in p


def test_packet_holds_only_the_subject_the_service_and_the_rules(base, card):
    p = FP.build_patch_packet(base, card)
    assert p["subject_file"] == D.RESOURCE and p["target_service_file"] == D.SERVICE and p["target_service"] == "TeamService"
    assert [m["name"] for m in p["methods_to_move"]] == ["updateTeam"] and p["methods_to_move"][0]["cc"] == 13
    assert p["allowed_files"] == sorted([D.RESOURCE, D.SERVICE]) and p["allowed_new_dir"].endswith("team/service")
    assert "\n38|     public ResponseEntity<Team> updateTeam(" in p["subject_source"] and p["wmc_must_reach"] == 20 and not FP.is_packet_too_large(p)


def test_numbered_source_of_a_long_file_keeps_header_constructor_and_methods(base):
    long_lines = [f"line {i}" for i in range(1, 1001)]
    text = FP.render_numbered_lines(long_lines, FP.merge_ranges([(1, 5), (4, 9), (500, 510), (1000, 1000)]))
    assert "lines 10-499 omitted" in text and " 505| line 505" in text and "1000| line 1000" in text


# ------------------------------------------------------------------ prove_finding

def test_prove_finding_retries_after_g3_and_verifies_the_second_attempt(base, card, tmp_path, jdt_ok):
    proposer = FakeProposer([copy_only_reply(), correct_reply()])
    stages = []
    proof = FP.prove_finding(base, card, None, tmp_path, proposer=proposer, report=lambda s, d: stages.append(s))
    assert [a["failed_gate"] for a in proof["attempts"]] == ["G3", None]
    assert proposer.feedback[0] is None and proposer.feedback[1]["gate_id"] == "G3"
    assert proof["verdict"]["label"] == "VERIFIED · structural + source-level compile" and proof["verdict"]["level"] == 2
    assert proof["accepted_attempt"] == 2 and proof["measured"]["after"] == 10 and proof["predicted"]["after"] == 9
    assert proof["cost"] == dict(model="fake-model", calls=2, cache_hits=0, tokens_in=2000, tokens_out=400, usd=0.02)
    assert proof["patch"]["files"] and proof["patch"]["apply"].startswith("git apply patch.diff")
    assert stages[:2] == ["packet", "llm"] and {"apply", "reanalyze", "jdt", "gradle"} <= set(stages)
    assert len(proof["proof_hash"]) == 16


def test_without_jdt_a_passing_patch_is_not_verified(base, card, tmp_path):
    proof = FP.prove_finding(base, card, None, tmp_path, proposer=FakeProposer([correct_reply()]))
    assert proof["verdict"]["status"] == "unverified"
    assert proof["verdict"]["label"] == "NOT VERIFIED · structural checks passed, compile not checked"


def test_no_answer_when_the_proposer_has_no_key(base, card, tmp_path):
    proof = FP.prove_finding(base, card, None, tmp_path,
                             proposer=lambda p, f, u, c: (None, dict(error="no LLM key configured", usage={})))
    assert proof["verdict"]["label"] == "NO ANSWER · no LLM key configured" and len(proof["attempts"]) == 1


def test_proof_hash_is_deterministic_and_ignores_cost_and_timing(base, card, tmp_path, jdt_ok):
    one = FP.prove_finding(base, card, None, tmp_path, replay_edits=correct_reply())
    two = FP.prove_finding(base, card, None, tmp_path, replay_edits=correct_reply())
    assert one["proof_hash"] == two["proof_hash"]
    changed = dict(one, cost=dict(one["cost"], usd=9.99), timing=dict(seconds=123.0))
    assert FP.hash_proof(changed) == one["proof_hash"]
    other = FP.prove_finding(base, card, None, tmp_path, replay_edits=copy_only_reply())
    assert other["proof_hash"] != one["proof_hash"]


# ------------------------------------------------------------------ label table

def make_attempt(statuses: dict, edits=True) -> Attempt:
    gates = [Gate.make(g, statuses.get(g, "passed"), "s") for g, _, _ in FP.GATES]
    return Attempt(1, "llm", [dict(op="x")] if edits else [], gates=gates, error=None if edits else "budget reached")


def test_label_table():
    nr = "not_run"
    assert FP.label_verdict(make_attempt({"G4": "failed", "G5": nr}), True)["label"] == "REJECTED at G4 · Nothing else got worse"
    assert FP.label_verdict(make_attempt({}, edits=False), True)["label"] == "NO ANSWER · budget reached"
    assert FP.label_verdict(make_attempt({"G5": nr, "G8": nr, "G9": nr}), True)["label"] == \
        "NOT VERIFIED · structural checks passed, compile not checked"
    assert FP.label_verdict(make_attempt({"G5": "not_applicable", "G8": nr, "G9": nr}), False)["label"] == "VERIFIED · structural"
    assert FP.label_verdict(make_attempt({"G8": nr, "G9": nr}), True)["label"] == "VERIFIED · structural + source-level compile"
    assert FP.label_verdict(make_attempt({"G8": nr, "G9": nr}), False, True)["label"] == "VERIFIED · structural + type-check (tsc)"
    assert FP.label_verdict(make_attempt({"G5": nr, "G8": nr, "G9": nr}), False, True)["status"] == "unverified"
    v = FP.label_verdict(make_attempt({"G9": nr}), True)
    assert v["label"] == "VERIFIED · structural + compiled (Gradle, JDK 25)" and v["level"] == 3
    assert [lv["status"] for lv in v["levels"]] == ["passed", "passed", "passed", "not_run"]


# ------------------------------------------------------------------ Tier 0: Maven manifest fix

POMS = {
    "pom.xml": "<project><modelVersion>4.0.0</modelVersion><groupId>org.x</groupId><artifactId>parent</artifactId>"
               "<version>1.0</version><packaging>pom</packaging><modules><module>a</module><module>b</module></modules></project>\n",
    "a/pom.xml": """<?xml version="1.0"?>
<project>
    <parent>
        <groupId>org.x</groupId>
        <artifactId>parent</artifactId>
        <version>1.0</version>
    </parent>
    <artifactId>mod-a</artifactId>

    <dependencies>
        <dependency>
            <groupId>junit</groupId>
            <artifactId>junit</artifactId>
        </dependency>
    </dependencies>
</project>
""",
    "b/pom.xml": "<project><parent><groupId>org.x</groupId><artifactId>parent</artifactId><version>1.0</version></parent>"
                 "<artifactId>mod-b</artifactId></project>\n",
    "a/src/main/java/org/x/a/A.java": "package org.x.a;\n\nimport org.x.b.B;\n\npublic class A {\n    private B b;\n}\n",
    "b/src/main/java/org/x/b/B.java": "package org.x.b;\n\npublic class B {\n}\n",
}


def build_maven_base(d) -> ProofBase:
    for p, t in POMS.items():
        (d / p).parent.mkdir(parents=True, exist_ok=True)
        (d / p).write_text(t)
    env = dict(os.environ, GIT_AUTHOR_DATE=D.FIXTURE_DATE, GIT_COMMITTER_DATE=D.FIXTURE_DATE)
    for args in (["init", "-q"], ["add", "-A"], ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "m"]):
        subprocess.run(["git", "-C", str(d), *args], check=True, capture_output=True, env=env)
    sha = subprocess.run(["git", "-C", str(d), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    snap = load_snapshot(str(d), sha)
    snapshot_overlay.remember_model_configs(str(d), sha)
    man = manifest_rules.build_manifests(manifest_rules.read_manifest_texts(str(d), sha))
    baseline = snapshot_overlay.detect_findings(snap, D.FIXTURE_BARS, man)
    raw = next(f for f in baseline if f["kind"] == "rule_divergence")
    action, effect, _ = whatif.what_if_rule_divergence(raw, snap, D.FIXTURE_BARS)
    card = dict(id=raw["id"], kind="rule_divergence", detectors=["rule_divergence"], files=raw["files"], facts=raw["facts"],
                title=raw["title"], position=1, what_if=dict(action=action, effect=effect))
    judged = dict(hash="h", b=dict(sha=sha), thresholds=D.FIXTURE_BARS, findings=[card])
    return ProofBase(str(d), d, judged, snap, D.FIXTURE_BARS, man, baseline, sha, "h")


def test_tier0_declares_the_maven_dependency_and_is_verified_structural(tmp_path):
    mb = build_maven_base(tmp_path)
    eligible, skipped = FP.select_targets(mb, [], 5)
    assert len(eligible) == 1 and skipped == []
    proof = FP.prove_finding(mb, eligible[0], None, tmp_path / "cache")
    attempt = proof["attempts"][0]
    assert attempt["source"] == "deterministic" and attempt["edits"][0]["artifact_id"] == "mod-b"
    assert attempt["edits"][0]["group_id"] == "org.x" and attempt["edits"][0]["version"] is None
    assert "+            <artifactId>mod-b</artifactId>" in attempt["diff"]
    gates = {g["id"]: g["status"] for g in attempt["gates"]}
    assert gates["G2"] == gates["G3"] == gates["G4"] == "passed" and gates["G5"] == "not_applicable"
    assert proof["verdict"]["label"] == "VERIFIED · structural" and proof["tier"] == 0
    assert proof["measured"]["before"] == 1 and proof["measured"]["after"] == 0


# ------------------------------------------------------------------ TypeScript: interface extraction packet + proof

TS_FILES = {
    "packages/x/src/schema.ts": "import { z } from 'zod';\n\nexport const userSchema = z.object({ id: z.string() });\n"
                                "export type User = z.infer<typeof userSchema>;\n\nexport function isUser(x: unknown) {\n"
                                "  return userSchema.safeParse(x).success;\n}\n",
    "packages/x/src/a.ts": "import { helper } from './helper';\nimport type { User } from './schema';\n\n"
                           "export function nameOf(u: User): string {\n  return helper(u.id);\n}\n",
    "packages/x/src/b.ts": "import { isUser } from './schema';\n\nexport function check(x: unknown) {\n  return isUser(x);\n}\n",
    "packages/x/src/helper.ts": "export function helper(s: string): string {\n  return s.trim();\n}\n",
}
TS_SUBJECT, TS_A = "packages/x/src/schema.ts", "packages/x/src/a.ts"


@pytest.fixture(scope="module")
def ts_base(tmp_path_factory):
    d = tmp_path_factory.mktemp("ts") / "repo"
    for p, t in TS_FILES.items():
        (d / p).parent.mkdir(parents=True, exist_ok=True)
        (d / p).write_text(t)
    env = dict(os.environ, GIT_AUTHOR_DATE=D.FIXTURE_DATE, GIT_COMMITTER_DATE=D.FIXTURE_DATE)
    for args in (["init", "-q"], ["add", "-A"], ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "m"]):
        subprocess.run(["git", "-C", str(d), *args], check=True, capture_output=True, env=env)
    sha = subprocess.run(["git", "-C", str(d), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    snap = load_snapshot(str(d), sha)
    snapshot_overlay.remember_model_configs(str(d), sha)
    man = manifest_rules.build_manifests(manifest_rules.read_manifest_texts(str(d), sha))
    baseline = snapshot_overlay.detect_findings(snap, D.FIXTURE_BARS, man)
    card = dict(id="unstable_interface:ts", kind="unstable_interface", detectors=["unstable_interface"], files=[TS_SUBJECT],
                facts=dict(co_changing_dependents=2, examples=[TS_A, "packages/x/src/b.ts"], fan_in=2), title="UI ts",
                position=1, what_if=dict(action="put a stable interface in front of schema.ts"))
    judged = dict(hash="ts", b=dict(sha=sha), thresholds=D.FIXTURE_BARS, findings=[card])
    return ProofBase(str(d), d, judged, snap, D.FIXTURE_BARS, man, baseline, sha, "ts")


def test_typescript_packet_lists_dependents_reduced_to_their_use_of_the_subject(ts_base):
    card = ts_base.judged["findings"][0]
    eligible, skipped = FP.select_targets(ts_base, [], 5)
    assert [f["id"] for f in eligible] == [card["id"]] and skipped == []
    p = FP.build_patch_packet(ts_base, card)
    assert p["strategy"]["name"] == "extract_interface" and p["language"] == "typescript"
    assert [r["file"] for r in p["related"]] == [TS_A, "packages/x/src/b.ts"] and {r["role"] for r in p["related"]} == {"dependent"}
    a = p["related"][0]["source"]
    assert "2| import type { User } from './schema';" in a and "4| export function nameOf(u: User)" in a
    assert "5|   return helper" in a           # the whole function that uses the subject (editable with replace_method)
    assert p["success"]["listed"] == [TS_A, "packages/x/src/b.ts"] and sorted(p["allowed_files"]) == sorted([TS_SUBJECT, TS_A, "packages/x/src/b.ts"])


def test_typescript_interface_patch_is_verified_with_tsc(ts_base, tmp_path, monkeypatch):
    card = ts_base.judged["findings"][0]
    monkeypatch.setattr(G, "run_ts_check", lambda base, patch, ts_check=None: dict(JDT_OK))
    types = "export interface User {\n  id: string;\n}\n"
    a = TS_FILES[TS_A].replace("import type { User } from './schema';", "import type { User } from './user.types';")
    edits = [dict(op="create_file", file="packages/x/src/user.types.ts", source=types)]
    changes = {"packages/x/src/user.types.ts": FileChange("packages/x/src/user.types.ts", None, types.encode()),
               TS_A: FileChange(TS_A, TS_FILES[TS_A].encode(), a.encode())}
    from repojudge.judge import patch_apply
    patch = Patch(changes, patch_apply.build_unified_diff(changes))
    monkeypatch.setattr(FP, "apply_attempt_edits", lambda base, finding, attempt: (patch, None))
    proof = FP.prove_finding(ts_base, card, None, tmp_path, replay_edits=dict(edits=edits, summary="types"))
    gates = {g["id"]: g["status"] for g in proof["attempts"][0]["gates"]}
    assert gates["G3"] == "passed" and gates["G5"] == "passed" and gates["G8"] == "not_run", proof["attempts"][0]["gates"]
    assert proof["verdict"]["label"] == "VERIFIED · structural + type-check (tsc)" and proof["fix"] == "extract_interface"
    assert any("cannot be re-measured" in n for n in proof["not_checked"])


def test_empty_answer_is_retried_with_its_problem_and_the_retry_can_verify(base, card, tmp_path, jdt_ok):
    proposer = FakeProposer([dict(summary="no edits: unsure", edits=[]), correct_reply()])
    proof = FP.prove_finding(base, card, None, tmp_path, proposer=proposer)
    assert len(proof["attempts"]) == 2 and proposer.feedback[1]["kind"] == "no_answer"
    assert proposer.feedback[1]["problem"] == "no_edits" and proof["verdict"]["status"] == "verified"


def test_model_that_declares_the_fix_impossible_gets_a_no_patch_label(base, card, tmp_path):
    proposer = FakeProposer([dict(summary="impossible: the bodies are generated code", edits=[])])
    proof = FP.prove_finding(base, card, None, tmp_path, proposer=proposer)
    assert len(proof["attempts"]) == 1
    assert proof["verdict"]["label"] == "NO PATCH · model: the bodies are generated code"
