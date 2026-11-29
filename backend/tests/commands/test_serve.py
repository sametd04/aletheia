"""Analyze live (commands/serve.py): strict input parsing (injection attempts never reach git), PR / sha resolution on
a tiny repo, and one job through the worker with a fake analyzer (stages, busy refusal, error without a stack trace)."""
import subprocess

import pytest

from repojudge.commands import serve
from repojudge.judge.pr_xray import XrayTargetError


@pytest.mark.parametrize("q,want", [("#14360", ("pr", "14360")), ("14360", ("pr", "14360")), (" # 42 ", ("pr", "42")),
                                    ("3efa91c112", ("commit", "3efa91c112")), ("ABCDEF1", ("commit", "abcdef1"))])
def test_parse_query_accepts_pr_numbers_and_shas(q, want):
    assert serve.parse_query(q) == want


@pytest.mark.parametrize("q", ["; rm -rf /", "$(id)", "`id`", "../etc/passwd", "#1; ls", "abc123", "HEAD~1", "--all",
                               "#99999999", "", None, 42, "a" * 41, "14360\n--exec=x"])
def test_parse_query_rejects_everything_else(q):
    with pytest.raises(XrayTargetError) as e:
        serve.parse_query(q)
    assert e.value.code == "bad_input" and "PR number" in e.value.hint


def _repo(tmp_path):
    d = tmp_path / "r"
    d.mkdir()
    g = lambda *a: subprocess.run(["git", "-C", str(d), "-c", "user.email=t@t", "-c", "user.name=t", *a], check=True,
                                  capture_output=True, text=True).stdout.strip()
    g("init", "-q")
    for i, msg in enumerate(["base", "Feature: x (#7)", "Fix: y (#77)"]):
        (d / "f.txt").write_text(str(i))
        g("add", "-A")
        g("commit", "-q", "-m", msg)
    return str(d), g("rev-parse", "HEAD"), g("rev-parse", "HEAD~1")


def test_resolve_finds_the_squash_commit_by_pr_number_and_a_sha(tmp_path):
    repo, head, pr7 = _repo(tmp_path)
    assert serve.resolve_target_to_commit(repo, head, "pr", "7") == pr7          # (#77) does not match #7
    assert serve.resolve_target_to_commit(repo, head, "commit", pr7[:8]) == pr7
    for kind, value in (("pr", "8"), ("commit", "deadbeef")):
        with pytest.raises(XrayTargetError) as e:
            serve.resolve_target_to_commit(repo, head, kind, value)
        assert e.value.code == "not_found"


def test_one_job_runs_with_stages_and_a_second_is_refused_while_busy():
    def fake(job):
        for key in ("resolve", "diff", "parse_after", "parse_before", "calls", "cycles", "endpoints", "pmd", "semgrep"):
            job.report(key, dict(text=key))
        return dict(kind="change", ok=True)
    jobs = serve.LiveJobs(fake)
    job = jobs.submit("#1")
    assert jobs.submit("#1") is job                                               # same query: the same job
    with pytest.raises(XrayTargetError) as e:
        jobs.submit("#2")
    assert e.value.code == "busy"
    assert jobs.run_next_job() and not jobs.run_next_job()
    d = job.as_dict()
    assert d["state"] == "done" and d["result"] == dict(kind="change", ok=True)
    assert [s["state"] for s in d["stages"]] == ["done"] * len(serve.STAGES)
    assert "cycles" in d["stages"][4]["text"]                                     # merged into "Calls & cycles"


def test_a_crash_becomes_a_plain_error_message():
    jobs = serve.LiveJobs(lambda job: 1 / 0)
    job = jobs.submit("#3")
    jobs.run_next_job()
    d = job.as_dict()
    assert d["state"] == "error" and d["error"]["code"] == "internal" and "Traceback" not in str(d)


def test_static_files_stay_inside_the_out_dir(tmp_path):
    (tmp_path / "index.html").write_text("x")
    (tmp_path / "tool_cache").mkdir()
    (tmp_path / "tool_cache" / "a.json").write_text("{}")
    assert serve.resolve_static_path(tmp_path, "/") == (tmp_path / "index.html").resolve()
    for p in ("/../../etc/passwd", "/tool_cache/a.json", "/.env"):
        assert serve.resolve_static_path(tmp_path, p) is None


# ---------------------------------------------------------------- Fix Proof live (POST /api/fix-proof)

import http.client
import json
import socket
import threading
from pathlib import Path
from types import SimpleNamespace

from repojudge.judge.fix_proof_types import STAGES as FP_STAGES
from repojudge.llm.usage import Usage

FID, NOT_ELIGIBLE = "file:0dc58104", "cycle:12345678"


def _base():
    findings = [dict(id=FID, title="TeamResource", position=2, files=["src/a/TeamResource.java"]),
                dict(id=NOT_ELIGIBLE, title="cycle", position=4)]
    return SimpleNamespace(judged=dict(findings=findings), b_sha="d8fc451956", judge_hash="fcf9b103a05205f1", repo="/r")


def _select(base, ids, top):
    ids = ids or [f["id"] for f in base.judged["findings"]][:top]
    return [f for f in base.judged["findings"] if f["id"] in ids and f["id"] == FID], \
           [dict(id=i, reason="a package cycle has no single-file fix") for i in ids if i != FID]


def _prove(base, finding, usage, cache_dir, max_attempts=2, report=None):
    """the engine's report calls (judge/fix_proof.py: each stage is reported when it starts): attempt 1 fails G5,
    attempt 2 passes, no Gradle env."""
    report("packet", dict(finding=finding["id"], bytes=41000))
    for n in (1, 2):
        report("llm", dict(finding=finding["id"], attempt=n, retry=n == 2))
        report("apply", dict(attempt=n, edits=3))
        report("reanalyze", dict(attempt=n, files=2))
        report("jdt", dict(attempt=n))
    return dict(finding=dict(id=finding["id"], position=2), verdict=dict(status="verified", label="VERIFIED · structural", failed_gate=None),
                attempts=[dict(n=2, diff="diff --git a/x b/x\n")], accepted_attempt=2)


def _fix_proof(tmp_path, usage=None, prove=_prove):
    fp = serve.FixProofLive("/r", tmp_path, usage or Usage(cfg=None, budget_usd=2.0, read_env=False), prove_fn=prove,
                            load_base_fn=lambda repo, out: _base(), select_fn=_select)
    return fp


def test_fix_proof_job_has_its_own_stages_and_reruns_them_on_a_second_attempt():
    job = serve.Job(FID, "fix_proof")
    assert [s["key"] for s in job.stages] == [k for k, _ in FP_STAGES]
    job.start()
    seen = []
    def spy(key, detail):
        job.report(key, detail)
        seen.append([s["state"] for s in job.as_dict()["stages"]])
    _prove(None, dict(id=FID), None, None, report=spy)
    assert seen[0] == ["running", "pending", "pending", "pending", "pending", "pending"]
    assert seen[4] == ["done", "done", "done", "done", "running", "pending"]          # attempt 1 at JDT
    assert seen[5] == ["done", "running", "pending", "pending", "pending", "pending"]  # attempt 2: from the LLM again
    d = job.as_dict()
    assert d["kind"] == "fix_proof" and d["attempt"] == 2 and d["detail"] == "attempt 2"
    assert d["stages"][1]["text"] == "attempt 2 · retry with the failed gate's evidence"
    job.mark_fix_proof_outcome(dict(verdict=dict(status="verified")))
    job.finish(dict(ok=True), None)
    assert [s["state"] for s in job.as_dict()["stages"]] == ["done"] * 5 + ["skipped"]


def test_fix_proof_failed_gate_marks_its_stage_failed():
    job = serve.Job(FID, "fix_proof")
    job.start()
    for key in ("packet", "llm", "apply", "reanalyze", "jdt"):
        job.report(key, dict(attempt=1))
    job.mark_fix_proof_outcome(dict(verdict=dict(status="rejected", failed_gate="G3", label="REJECTED at G3 · Finding gone on re-analysis")))
    job.finish(dict(ok=True), None)
    d = job.as_dict()
    assert [s["state"] for s in d["stages"]] == ["done", "done", "done", "failed", "done", "skipped"]
    assert d["detail"].startswith("REJECTED at G3")


def test_fix_proof_without_an_answer_fails_the_llm_stage():
    job = serve.Job(FID, "fix_proof")
    job.start()
    job.report("packet", {})
    job.report("llm", dict(attempt=1))
    job.mark_fix_proof_outcome(dict(verdict=dict(status="no_answer", label="NO ANSWER · LLM off (no key)")))
    job.finish(dict(ok=True), None)
    assert [s["state"] for s in job.as_dict()["stages"]] == ["done", "failed"] + ["skipped"] * 4


def test_check_finding_rejects_bad_unknown_not_eligible_and_over_budget(tmp_path):
    fp = _fix_proof(tmp_path)
    for bad in ("file:0dc5810", "x; rm -rf /", "FILE:0dc58104", None, 7, "file:0dc58104\n"):
        with pytest.raises(XrayTargetError) as e:
            fp.check_finding_can_be_proved(bad)
        assert e.value.code == "bad_input"
    with pytest.raises(XrayTargetError) as e:
        fp.check_finding_can_be_proved("file:00000000")
    assert e.value.code == "not_found"
    with pytest.raises(XrayTargetError) as e:
        fp.check_finding_can_be_proved(NOT_ELIGIBLE)
    assert e.value.code == "not_eligible" and "package cycle has no single-file fix" in e.value.message
    assert fp.check_finding_can_be_proved(FID)["id"] == FID
    broke = Usage(cfg=None, budget_usd=2.0, read_env=False)
    broke.spent_usd = lambda: 2.5
    with pytest.raises(XrayTargetError) as e:
        _fix_proof(tmp_path, usage=broke).check_finding_can_be_proved(FID)
    assert e.value.code == "budget" and "$2.00" in e.value.message


def test_health_tells_the_page_whether_to_show_the_button(tmp_path):
    off = serve.read_fix_proof_health(None)
    assert off["enabled"] is False and off["build_env"] == "not prepared"
    on = serve.read_fix_proof_health(_fix_proof(tmp_path))
    assert set(on) == {"enabled", "model", "budget_usd", "spent_usd", "build_env", "eligible", "not_eligible", "eligible_targets"}
    assert on["enabled"] is True and on["budget_usd"] == 2.0 and on["spent_usd"] == 0.0
    assert on["build_env"] in ("ready", "not prepared")
    assert on["eligible"] == [] and on["not_eligible"] == {}                       # not computed yet: the button stays on


def test_health_names_the_eligible_and_not_eligible_top_cards_computed_once(tmp_path):
    fp = _fix_proof(tmp_path)
    calls = []
    fp.select_fn = lambda base, ids, top: calls.append((ids, top)) or _select(base, ids, top)
    fp.read_proof_base_and_eligibility_or_log()
    fp.read_eligibility_or_log(fp.base)
    h = fp.health_json()
    assert calls == [([], serve.FP_ELIGIBILITY_TOP)]
    assert h["eligible"] == [FID] and h["not_eligible"] == {NOT_ELIGIBLE: "a package cycle has no single-file fix"}
    assert h["eligible_targets"] == [dict(id=FID, position=2, file="src/a/TeamResource.java")]


def test_a_fix_proof_job_runs_on_the_worker_and_returns_the_slim_proof(tmp_path, monkeypatch):
    written = []
    monkeypatch.setattr(serve, "write_live_proof_files", lambda out, base, proof, usage, seconds: written.append(proof))
    fp = _fix_proof(tmp_path)
    jobs = serve.LiveJobs(lambda job: None, fp.prove)
    job = jobs.submit_fix_proof(FID)
    assert jobs.submit_fix_proof(FID) is job
    with pytest.raises(XrayTargetError) as e:
        jobs.submit("#2")                                                         # one job at a time, any kind
    assert e.value.code == "busy" and "Fix Proof" in e.value.message
    assert jobs.run_next_job()
    d = job.as_dict()
    assert d["state"] == "done" and d["result"]["verdict"]["status"] == "verified"
    assert d["result"]["diff"].startswith("diff --git") and written and written[0]["finding"]["id"] == FID


def test_an_engine_crash_becomes_a_plain_fix_proof_error(tmp_path, monkeypatch):
    monkeypatch.setattr(serve, "write_live_proof_files", lambda *a: None)
    fp = _fix_proof(tmp_path, prove=lambda *a, **k: 1 / 0)
    jobs = serve.LiveJobs(lambda job: None, fp.prove)
    job = jobs.submit_fix_proof(FID)
    jobs.run_next_job()
    d = job.as_dict()
    assert d["state"] == "error" and d["error"]["code"] == "internal" and "Traceback" not in json.dumps(d)
    assert d["stages"][0]["state"] == "failed"


# ---------------------------------------------------------------- HTTP routes, a real server on a free port

def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def live(tmp_path, monkeypatch):
    monkeypatch.setattr(serve, "write_live_proof_files", lambda *a: None)
    fp = _fix_proof(tmp_path)
    app = SimpleNamespace(out=tmp_path, fix_proof=fp, health=lambda: dict(ok=True, fix_proof=serve.read_fix_proof_health(fp)))
    jobs = serve.LiveJobs(lambda job: None, lambda job: app.fix_proof.prove(job))
    port = _free_port()
    server = serve.build_http_server(app, jobs, port)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield SimpleNamespace(port=port, app=app, jobs=jobs)
    server.shutdown()
    server.server_close()


def _call(live, method, path, body=None, headers=None, raw=None):
    c = http.client.HTTPConnection("127.0.0.1", live.port, timeout=5)
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    h = {"Host": f"127.0.0.1:{live.port}", "Content-Type": "application/json", **(headers or {})}
    c.request(method, path, body=data, headers=h)
    r = c.getresponse()
    out = r.status, json.loads(r.read() or b"{}")
    c.close()
    return out


def test_http_fix_proof_route_validates_and_starts_a_job(live):
    origin = {"Origin": f"http://127.0.0.1:{live.port}"}
    assert _call(live, "POST", "/api/fix-proof", dict(finding="../../etc"), origin)[0] == 400
    assert _call(live, "POST", "/api/fix-proof", dict(finding="file:00000000"), origin)[0] == 404
    status, r = _call(live, "POST", "/api/fix-proof", dict(finding=NOT_ELIGIBLE), origin)
    assert status == 400 and r["error"]["code"] == "not_eligible" and "package cycle" in r["error"]["message"]
    status, r = _call(live, "POST", "/api/fix-proof", dict(finding=FID), origin)
    assert status == 202
    status, j = _call(live, "GET", f"/api/jobs/{r['job']}")
    assert status == 200 and j["kind"] == "fix_proof" and [s["key"] for s in j["stages"]] == [k for k, _ in FP_STAGES]
    status, r2 = _call(live, "POST", "/api/analyze", dict(query="#1"))
    assert status == 409 and r2["error"]["code"] == "busy"                       # the fix proof job is still queued


def test_http_refuses_other_origins_big_or_non_json_bodies_and_a_disabled_server(live):
    assert _call(live, "POST", "/api/fix-proof", dict(finding=FID), {"Origin": "http://evil.example"})[0] == 403
    assert _call(live, "POST", "/api/fix-proof", dict(finding=FID), {"Origin": "null"})[0] == 403
    assert _call(live, "POST", "/api/fix-proof", dict(finding=FID), {"Host": "evil.example:80"})[0] == 404
    assert _call(live, "POST", "/api/fix-proof", raw=b"{" + b" " * 5000 + b"}")[0] == 400
    assert _call(live, "POST", "/api/fix-proof", dict(finding=FID), {"Content-Type": "text/plain"})[0] == 400
    live.app.fix_proof = None
    status, r = _call(live, "POST", "/api/fix-proof", dict(finding=FID))
    assert status == 403 and r["error"]["code"] == "disabled"


def test_http_health_carries_the_fix_proof_fields(live):
    status, h = _call(live, "GET", "/api/health")
    assert status == 200 and h["fix_proof"]["enabled"] is True and h["fix_proof"]["budget_usd"] == 2.0


def test_live_proof_files_keep_other_proofs_of_the_same_judge_run(tmp_path, monkeypatch):
    if not serve.is_fix_proof_engine_installed():
        pytest.skip("Fix Proof engine (judge/fix_proof.py, llm/fix_patch.py, commands/fixproof.py) not built yet")
    from repojudge.commands import fixproof
    base = _base()
    old = dict(finding=dict(id="file:d7384177", position=5), repo=dict(b_sha=base.b_sha), judge_hash=base.judge_hash,
               verdict=dict(status="rejected"), attempts=[], proof_hash="a")
    stale = dict(finding=dict(id="file:cc224f59", position=7), repo=dict(b_sha="other"), judge_hash="x", attempts=[])
    fixproof.write_proof_files(tmp_path, [old, stale])
    (tmp_path / "fix_proof.json").write_text(json.dumps(dict(b_sha=base.b_sha, judge_hash=base.judge_hash, selftest=dict(positive_ok=True),
                                                             not_attempted=[dict(id=FID, reason="x"), dict(id="y:00000000", reason="z")])))
    monkeypatch.setattr(serve, "embed_proofs_in_report_or_log", lambda out: None)
    new = dict(finding=dict(id=FID, position=2), repo=dict(b_sha=base.b_sha), judge_hash=base.judge_hash,
               verdict=dict(status="verified", level=1), attempts=[dict(n=1, diff="d")], accepted_attempt=1, proof_hash="b")
    serve.write_live_proof_files(tmp_path, base, new, Usage(cfg=None, read_env=False), 1.0)
    index = json.loads((tmp_path / "fix_proof.json").read_text())
    assert [p["id"] for p in index["proofs"]] == [FID, "file:d7384177"]
    assert [n["id"] for n in index["not_attempted"]] == ["y:00000000"] and index["selftest"] == dict(positive_ok=True)
    assert (tmp_path / "fix_proof" / "file_0dc58104" / "patch.diff").read_text() == "d"
    assert (tmp_path / "fix_proof_usage.json").exists()
