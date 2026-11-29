"""`repojudge fix-proof` command (commands/fixproof.py) with the engine faked: it writes the index, one folder per
proof (patch.diff only for an accepted patch), the ledger, never judge.json, and the index hash is stable."""
import importlib
import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.report.test_fix_proof_view import B_SHA, JUDGE_HASH, load_fixture_proof, make_rejected_proof

ENGINE = ("repojudge.judge.fix_proof", "repojudge.judge.snapshot_overlay", "repojudge.llm.fix_patch",
          "repojudge.selftest.fix_proof_decoys")


def import_command_with_engine_stubs(monkeypatch):
    """Engine modules are built in parallel: a missing one is replaced by an empty stub (its functions are faked below)."""
    for name in ENGINE:
        try:
            importlib.import_module(name)
        except ImportError:
            monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
            monkeypatch.setattr(importlib.import_module(name.rsplit(".", 1)[0]), name.rsplit(".", 1)[1], sys.modules[name], raising=False)
    monkeypatch.delitem(sys.modules, "repojudge.commands.fixproof", raising=False)
    return importlib.import_module("repojudge.commands.fixproof")


@pytest.fixture
def cmd(monkeypatch, tmp_path):
    m = import_command_with_engine_stubs(monkeypatch)
    calls = dict(prove=[], plan=[], decoys=0)
    proofs = {"file:0dc58104": load_fixture_proof("file:0dc58104"), "file:d7384177": make_rejected_proof("file:d7384177")}
    for p in proofs.values():
        p["finding"]["position"] = 2 if p["finding"]["id"] == "file:0dc58104" else 5
    base = SimpleNamespace(repo=str(tmp_path / "artemis"), out=tmp_path, b_sha=B_SHA, judge_hash=JUDGE_HASH)
    findings = [dict(id=i, title=f"T {i}", position=proofs[i]["finding"]["position"]) for i in proofs]

    def prove_finding(base_, finding, usage, cache_dir, max_attempts=2, proposer=None, report=None, replay_edits=None):
        calls["prove"].append((finding["id"], max_attempts, replay_edits, cache_dir))
        return json.loads(json.dumps(proofs[finding["id"]]))

    def run_decoys(base_):
        calls["decoys"] += 1
        return [dict(name="dead-code split", expect_gate="G6", got_gate="G6", ok=True), dict(name="positive", ok=True)]

    monkeypatch.setattr(m.snapshot_overlay, "load_proof_base", lambda repo, out: base, raising=False)
    monkeypatch.setattr(m.fix_proof, "select_targets",
                        lambda b, ids, top: (findings[:top], [dict(id="file:cc224f59", title="T", position=7, reason="no move target")]), raising=False)
    monkeypatch.setattr(m.fix_proof, "build_patch_packet", lambda b, f: dict(finding=f["id"]), raising=False)
    monkeypatch.setattr(m.fix_proof, "prove_finding", prove_finding, raising=False)
    monkeypatch.setattr(m.fix_patch, "build_cost_plan", lambda packets, out, model: calls["plan"].append((packets, model)) or {}, raising=False)
    monkeypatch.setattr(m.fix_proof_decoys, "run_decoys", run_decoys, raising=False)
    monkeypatch.setenv("REPOJUDGE_LLM_MODEL", "claude-sonnet-5-5")   # run_fixproof writes the model here: restored after the test
    return SimpleNamespace(m=m, calls=calls, out=tmp_path)


def test_command_writes_index_proofs_and_ledger_but_never_judge_json(cmd):
    idx = cmd.m.run_fixproof("artemis", cmd.out, [], 2, attempts=2, model="claude-sonnet-5-5", selftest=True)
    out = cmd.out
    assert not (out / "judge.json").exists()
    assert json.loads((out / "fix_proof.json").read_text()) == idx
    assert (out / "fix_proof" / "file_0dc58104" / "proof.json").is_file()
    assert (out / "fix_proof" / "file_0dc58104" / "patch.diff").read_text().startswith("diff --git a/")
    assert (out / "fix_proof" / "file_d7384177" / "proof.json").is_file()
    assert not (out / "fix_proof" / "file_d7384177" / "patch.diff").exists()      # a rejected patch is never written as patch.diff
    assert "rows" in json.loads((out / "fix_proof_usage.json").read_text())
    assert idx["summary"] == dict(attempted=2, verified=1, rejected=1, unverified=0, no_answer=0, not_attempted=1,
                                  by_level={"1": 0, "2": 1, "3": 0})
    row = idx["proofs"][0]
    assert (row["id"], row["verdict"], row["level"], row["files"], row["added"], row["removed"], row["dir"]) == \
        ("file:0dc58104", "verified", 2, 2, 94, 83, "fix_proof/file_0dc58104")
    assert idx["selftest"] == dict(decoys=[dict(name="dead-code split", expect_gate="G6", got_gate="G6", ok=True)], positive_ok=True)
    assert idx["b_sha"] == B_SHA and idx["judge_hash"] == JUDGE_HASH and idx["not_attempted"][0]["reason"] == "no move target"
    assert [c[0] for c in cmd.calls["prove"]] == ["file:0dc58104", "file:d7384177"]
    assert cmd.calls["prove"][0][3] == out / ".llm_cache" / "fix_patch" and len(cmd.calls["plan"][0][0]) == 2


def test_index_hash_is_stable_for_the_same_inputs(cmd):
    h1 = cmd.m.run_fixproof("artemis", cmd.out, [], 2)["hash"]
    h2 = cmd.m.run_fixproof("artemis", cmd.out, [], 2)["hash"]
    assert h1 == h2 and len(h1) == 16
    assert cmd.m.run_fixproof("artemis", cmd.out, [], 1)["hash"] != h1                # other proofs, other hash


def test_replay_passes_stored_edits_and_skips_findings_without_them(cmd):
    cmd.m.run_fixproof("artemis", cmd.out, [], 1)                                     # stores file:0dc58104 only
    idx = cmd.m.run_fixproof("artemis", cmd.out, [], 2, replay=True)
    replayed = {c[0]: c[2] for c in cmd.calls["prove"][1:]}
    assert list(replayed) == ["file:0dc58104"] and replayed["file:0dc58104"]["n"] == 2  # the accepted attempt, whole
    assert replayed["file:0dc58104"]["edits"][0]["op"] == "replace_method" and len(replayed["file:0dc58104"]["edits"]) == 3
    assert "file:d7384177" in [x["id"] for x in idx["not_attempted"]]


def test_replay_hands_the_prover_an_attempt_it_can_replay(cmd):
    """Regression: a bare list of edits was read by the engine as a list of attempts -> "no stored edits"."""
    from repojudge.judge.fix_proof import build_replay_attempt
    cmd.m.run_fixproof("artemis", cmd.out, [], 1)                                     # stores file:0dc58104
    stored = json.loads((cmd.out / "fix_proof" / "file_0dc58104" / "proof.json").read_text())["attempts"][1]
    cmd.m.run_fixproof("artemis", cmd.out, [], 1, replay=True)
    attempt = build_replay_attempt(cmd.calls["prove"][-1][2], 1)                       # what the real prover does with it
    assert attempt.error is None and attempt.edits == stored["edits"] and len(attempt.edits) == 3
    assert attempt.summary == stored["summary"] and attempt.moved == stored["moved"]


def test_embeds_into_an_existing_report(cmd, monkeypatch):
    seen = []
    monkeypatch.setattr(cmd.m, "embed_fix_proof_in_report", lambda out: seen.append(Path(out)) or True)
    cmd.m.run_fixproof("artemis", cmd.out, [], 1)
    assert seen == [cmd.out]


def test_cli_parses_fix_proof_flags():
    from repojudge.cli import COMMANDS, build_parser
    a = build_parser().parse_args(["fix-proof", "r", "--out", "o", "--finding", "file:1", "--finding", "file:2", "--attempts", "3",
                                   "--replay", "--selftest"])
    assert "fix-proof" in COMMANDS and a.finding == ["file:1", "file:2"] and a.attempts == 3 and a.replay and a.selftest
    d = build_parser().parse_args(["fix-proof", "r"])
    assert d.finding is None and d.attempts == 3 and not d.replay and d.llm_budget_usd == 2.0


def test_finding_rerun_merges_into_the_existing_index_and_ledger(cmd):
    cmd.m.run_fixproof("artemis", cmd.out, [], 2)                                     # both proofs on disk
    rows_before = len(json.loads((cmd.out / "fix_proof_usage.json").read_text())["rows"])
    idx = cmd.m.run_fixproof("artemis", cmd.out, ["file:d7384177"], 1)                # re-run one card only
    assert [r["id"] for r in idx["proofs"]] == ["file:0dc58104", "file:d7384177"]    # the verified proof stays
    assert idx["summary"]["verified"] == 1 and idx["summary"]["attempted"] == 2
    ledger = json.loads((cmd.out / "fix_proof_usage.json").read_text())
    assert ledger["earlier_rows"] == rows_before
