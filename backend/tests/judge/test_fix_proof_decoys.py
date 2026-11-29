"""Judge the Fix Proof gates: every scripted decoy is rejected at the gate built for it, the correct move passes."""
from repojudge.selftest import fix_proof_decoys as D

EXPECTED = {"stub_instead_of_move": "G6", "import_removed_still_used": "G5", "fqn_instead_of_import": "G6",
            "edits_a_test_file": "G2", "moves_response_entity": "G4", "drops_request_body": "G7", "correct_move": None}


def test_every_decoy_fails_at_its_gate_and_the_correct_move_passes():
    rows = D.run_decoys()
    assert {r["name"]: r["expect_gate"] for r in rows} == EXPECTED
    assert all(r["ok"] for r in rows), [r for r in rows if not r["ok"]]
    assert {r["name"]: r["got_gate"] for r in rows} == EXPECTED
    correct = next(r for r in rows if r["name"] == "correct_move")
    assert correct["label"] == "NOT VERIFIED · structural checks passed, compile not checked"   # no JDT in tests
