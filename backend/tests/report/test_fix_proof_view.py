"""Fix Proof report payload (report/fix_proof_view.py): stale proofs are dropped, heavy evidence is slimmed, and
embedding into index.html changes only payload["fix_proof"]."""
import json
import shutil
from pathlib import Path

from repojudge.report import fix_proof_view as fpv
from repojudge.report.render import APP_FILES, frontend_dir, write_all
from tests.report.test_report import fake, payload_of

FIXTURE = Path(__file__).parent / "fixtures" / "fix_proof_teamresource.json"
B_SHA, JUDGE_HASH = "d8fc4519563de28366e80edd77d2020a2c7a5157", "fcf9b103a05205f1"


def load_fixture_proof(fid: str | None = None) -> dict:
    proof = json.loads(FIXTURE.read_text())
    if fid:
        proof["finding"]["id"] = fid
    return proof


def make_rejected_proof(fid: str) -> dict:
    """The fixture's first attempt alone: rejected at G5, no accepted patch."""
    proof = load_fixture_proof(fid)
    proof["attempts"] = proof["attempts"][:1]
    proof["accepted_attempt"], proof["patch"] = None, None
    proof["verdict"] = dict(status="rejected", label="REJECTED at G5 · No new compile errors (JDT, source level)", level=1, failed_gate="G5",
                            levels=[dict(level=1, name="Structural", status="passed", reason=""),
                                    dict(level=2, name="Source-level compile", status="failed", reason="2 new compile errors"),
                                    dict(level=3, name="Project build", status="not_run", reason=""),
                                    dict(level=4, name="Tests", status="not_run", reason="")])
    proof["cost"] = dict(proof["cost"], calls=1, usd=0.0894)
    proof["proof_hash"] = "9a" * 8
    return proof


def write_fix_proof_out(out: Path, proofs: list[dict], judge_hash=JUDGE_HASH, b_sha=B_SHA, index_hash=None,
                        not_attempted=None) -> None:
    """judge.json stamp + fix_proof.json + fix_proof/<id>/proof.json, as `repojudge fix-proof` writes them."""
    out.mkdir(parents=True, exist_ok=True)
    (out / "judge.json").write_text(json.dumps({"hash": judge_hash, "b": {"sha": b_sha}, "findings": []}))
    rows = []
    for p in proofs:
        d = out / "fix_proof" / fpv.proof_dir_name(p["finding"]["id"])
        d.mkdir(parents=True, exist_ok=True)
        (d / "proof.json").write_text(json.dumps(p))
        rows.append(dict(id=p["finding"]["id"], position=p["finding"]["position"], verdict=p["verdict"]["status"],
                         label=p["verdict"]["label"], dir=f"fix_proof/{fpv.proof_dir_name(p['finding']['id'])}"))
    index = dict(version="fix-proof 1", repo="artemis", b_sha=b_sha, judge_hash=index_hash or judge_hash, model="claude-sonnet-5-5",
                 summary=dict(attempted=len(proofs), verified=sum(p["verdict"]["status"] == "verified" for p in proofs)),
                 proofs=rows, not_attempted=not_attempted or [], selftest=None, hash="ab" * 8)
    (out / "fix_proof.json").write_text(json.dumps(index))


def use_frontend_with_live_stub(tmp_path: Path, monkeypatch) -> Path:
    """js/judge/fix_proof_live.js is written by another work package; until it lands, render with a copy of
    frontend/ that has an empty stub so APP_FILES can be read."""
    real = frontend_dir()
    if all((real / n).is_file() for n in APP_FILES):
        return real
    copy_dir = tmp_path / "frontend_copy"
    shutil.copytree(real, copy_dir, ignore=shutil.ignore_patterns("tests", "__pycache__"))
    for n in APP_FILES:
        if not (copy_dir / n).is_file():
            (copy_dir / n).write_text("/* stub for tests */\n")
    monkeypatch.setenv("REPOJUDGE_FRONTEND_DIR", str(copy_dir))
    return copy_dir


def test_stale_proof_is_dropped_and_fresh_one_kept(tmp_path):
    fresh, stale = load_fixture_proof("file:aaaa0001"), load_fixture_proof("file:bbbb0002")
    stale["judge_hash"] = "0000000000000000"
    other_commit = load_fixture_proof("file:cccc0003")
    other_commit["repo"]["b_sha"] = "f" * 40
    write_fix_proof_out(tmp_path, [fresh, stale, other_commit], not_attempted=[dict(id="file:dddd0004", reason="no move target")])
    v = fpv.load_fix_proof_view(tmp_path)
    assert list(v["by_finding"]) == ["file:aaaa0001"]
    assert v["not_attempted"] == {"file:dddd0004": "no move target"}
    assert v["b_sha"] == B_SHA and v["judge_hash"] == JUDGE_HASH


def test_stale_index_drops_everything(tmp_path):
    write_fix_proof_out(tmp_path, [load_fixture_proof()], index_hash="1111111111111111")
    assert fpv.load_fix_proof_view(tmp_path) is None
    assert fpv.load_fix_proof_view(tmp_path / "missing") is None


def test_slim_caps_evidence_lists_strings_and_diff(tmp_path):
    proof = load_fixture_proof()
    big = proof["attempts"][1]
    big["gates"][0]["evidence"] = dict(items=list(range(50)), text="x" * 5000, nested=dict(errors=[{"file": "a", "line": i} for i in range(30)]))
    big["diff"] = "".join(f"+line {i}\n" for i in range(30_000))     # ~300 KB
    write_fix_proof_out(tmp_path, [proof])
    p = fpv.load_fix_proof_view(tmp_path)["by_finding"]["file:0dc58104"]
    ev = p["attempts"][1]["gates"][0]["evidence"]
    assert len(ev["items"]) == 21 and ev["items"][-1] == "… 30 more"
    assert len(ev["text"]) <= fpv.STRING_CAP and len(ev["nested"]["errors"]) == 21
    assert len(p["diff"]) <= fpv.DIFF_CAP and p["diff_truncated"] is True and p["diff"].endswith("\n")
    assert p["shown_attempt"] == 2 and all("edits" not in a for a in p["attempts"]) and p["attempts"][0]["edits_n"] == 1
    assert len(p["attempts"][0]["diff"]) <= fpv.OTHER_DIFF_CAP


def test_view_diff_is_the_accepted_attempt_else_the_last(tmp_path):
    write_fix_proof_out(tmp_path, [load_fixture_proof("file:aaaa0001"), make_rejected_proof("file:bbbb0002")])
    v = fpv.load_fix_proof_view(tmp_path)["by_finding"]
    assert v["file:aaaa0001"]["shown_attempt"] == 2 and v["file:aaaa0001"]["diff"].startswith("diff --git a/")
    assert v["file:bbbb0002"]["shown_attempt"] == 1 and v["file:bbbb0002"]["diff_truncated"] is False


def test_embed_changes_only_the_fix_proof_key(tmp_path, monkeypatch):
    use_frontend_with_live_stub(tmp_path, monkeypatch)
    out = tmp_path / "out"
    result, model, blobs = fake()
    write_all(out, "toy", result, model, {}, None, blobs=blobs)
    before = payload_of((out / "index.html").read_text())
    assert "fix_proof" not in before
    write_fix_proof_out(out, [load_fixture_proof()])
    assert fpv.embed_fix_proof_in_report(out) is True
    after = payload_of((out / "index.html").read_text())
    assert after.pop("fix_proof")["by_finding"]["file:0dc58104"]["verdict"]["status"] == "verified"
    assert after == before
    (out / "judge.json").write_text(json.dumps({"hash": "other", "b": {"sha": B_SHA}}))   # judge re-run: proof stale
    fpv.embed_fix_proof_in_report(out)
    assert payload_of((out / "index.html").read_text()) == before


def test_write_all_picks_up_a_fresh_proof(tmp_path, monkeypatch):
    use_frontend_with_live_stub(tmp_path, monkeypatch)
    write_fix_proof_out(tmp_path, [load_fixture_proof()])
    result, model, blobs = fake()
    write_all(tmp_path, "toy", result, model, {}, None, blobs=blobs)
    assert "file:0dc58104" in payload_of((tmp_path / "index.html").read_text())["fix_proof"]["by_finding"]


def test_embed_without_report_is_a_no_op(tmp_path):
    write_fix_proof_out(tmp_path, [load_fixture_proof()])
    assert fpv.embed_fix_proof_in_report(tmp_path) is False and not (tmp_path / "index.html").exists()


def test_markdown_escapes_llm_text(tmp_path):
    proof = load_fixture_proof()
    proof["attempts"][1]["summary"] = "move it [click](http://evil) <script>x</script>"
    write_fix_proof_out(tmp_path, [proof], not_attempted=[dict(id="file:dddd0004", reason="no *target*")])
    md = "\n".join(fpv.render_fix_proof_md(fpv.load_fix_proof_view(tmp_path)))
    assert "## Fix Proof" in md and "Tests not run." in md and "VERIFIED · structural + source-level compile" in md
    assert "2 files +94 −83" in md and "$0.1879" in md
    assert "\\[click\\](http://evil) \\<script\\>" in md and "no \\*target\\*" in md
    assert fpv.render_fix_proof_md(None) == []
