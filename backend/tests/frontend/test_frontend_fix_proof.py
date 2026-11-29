"""Fix Proof block on the evidence cards (frontend/js/judge/fix_proof.js), rendered in node with the fake DOM:
collapsed receipt, gate rows, diff rows, text-only LLM strings, no copy button on a rejected patch."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from repojudge.report.render import APP_FILES, frontend_dir, write_all
from tests.report.test_fix_proof_view import (B_SHA, load_fixture_proof, make_rejected_proof, use_frontend_with_live_stub,
                                              write_fix_proof_out)
from tests.report.test_judge_view import fake_judge
from tests.report.test_report import fake, payload_of

FRONTEND = Path(__file__).resolve().parents[3] / "frontend"   # backend/tests/frontend -> repo root; Python may not live in frontend/
HARNESS = FRONTEND / "tests" / "fake_dom_judge.js"
FIX_PROOF_JS = FRONTEND / "js" / "judge" / "fix_proof.js"
pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


def render_cards(tmp_path, monkeypatch, proofs, not_attempted=None) -> dict:
    use_frontend_with_live_stub(tmp_path, monkeypatch)
    out = tmp_path / "out"
    j = fake_judge()
    for p in proofs:
        p["judge_hash"] = j["hash"]
    write_fix_proof_out(out, proofs, judge_hash=j["hash"], b_sha=B_SHA, not_attempted=not_attempted)
    result, model, blobs = fake()
    write_all(out, "toy", result, model, {}, None, blobs=blobs, judge=j)
    payload = tmp_path / "payload.json"
    payload.write_text(json.dumps(payload_of((out / "index.html").read_text())))
    res = subprocess.run(["node", str(HARNESS), str(payload), "fixproof-ec", *[str(frontend_dir() / n) for n in APP_FILES]],
                         capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr[-1500:]
    return json.loads(res.stdout)


def test_verified_and_rejected_proofs_render_as_receipts(tmp_path, monkeypatch):
    out = render_cards(tmp_path, monkeypatch, [load_fixture_proof("f0"), make_rejected_proof("f1")],
                       not_attempted=[dict(id="f2", reason="no move target for this kind")])
    ok, bad, skip = out["proofs"][:3]
    assert ok and not ok["open"] and ok["cls"] == "ec-proof"                                      # collapsed: card keeps its fit
    assert ok["summary"] == "Fix Proof · VERIFIED · structural + source-level compile · 2 files +94 −83 · $0.19"
    assert "Tests not run." in ok["text"] and "WMC 57 → 42 predicted · 57 → 44 measured · bar 46.5" in ok["text"]
    assert [g[0] for g in ok["gates"]] == ["G1", "G2", "G3", "G4", "G6", "G7", "G5", "G8", "G9"]
    assert ok["gates"][0][1] == "fp-gate is-passed" and ok["gates"][7][1] == "fp-gate is-notrun"
    assert ok["levels"] == ["fp-level is-passed", "fp-level is-passed", "fp-level is-notrun", "fp-level is-notrun"]
    assert {"fp-fh", "ln hunk", "ln add", "ln del", "ln ctx"} <= set(ok["rows"])
    assert ok["copy"] == 1 and ok["download"] == 1 and ok["apply"] == "git apply patch.diff   # on d8fc451956"
    assert ok["atts"] == ["Attempt 1 · REJECTED at G5 · No new compile errors (JDT, source level) · Move the body of updateTeam into TeamService.updateTeam and delegate from the resource."]
    assert "Not checked: " in ok["text"] and "Spring wiring at runtime" in ok["text"] and "claude-sonnet-5-5 · 2 calls" in ok["text"]
    assert ok["live"] == ["f0"]
    assert bad["summary"] == "Fix Proof · REJECTED · at G5 · No new compile errors (JDT, source level) · 2 files +94 −83 · $0.09"
    assert ("G5", "fp-gate is-failed") in [tuple(g) for g in bad["gates"]] and bad["levels"][1] == "fp-level is-failed"
    assert "<img src=x onerror=alert(1)>" in bad["text"] and bad["imgs"] == 0                       # LLM text stays text
    assert bad["copy"] == 0 and bad["download"] == 0 and "rejected — do not apply" in bad["text"]
    assert skip["cls"] == "ec-proof is-muted" and skip["summary"] == "Fix Proof · not eligible"
    assert "Not eligible: no move target for this kind." in skip["text"] and "Patches are generated for: #" in skip["text"]
    assert out["detailClasses"][0][:2] == ["ec-more", "ec-proof"] and "fp-att" in out["detailClasses"][0]   # after the card's Witnesses block, nested gates + attempts
    assert out["proofParents"][:3] == ["ec-text"] * 3                                              # top-level block of the text column, not inside ec-more
    assert out["downloads"][0]["type"] == "text/x-diff" and out["downloads"][0]["head"].startswith("diff --git a/")


def test_card_without_proof_has_no_block(tmp_path, monkeypatch):
    out = render_cards(tmp_path, monkeypatch, [load_fixture_proof("f0")])
    assert out["proofs"][0] and not any(out["proofs"][1:])


def test_fix_proof_js_never_uses_inner_html():
    src = FIX_PROOF_JS.read_text()
    assert "innerHTML" not in src and "insertAdjacentHTML" not in src and "outerHTML" not in src
