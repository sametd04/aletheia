"""`repojudge serve <repo> --out DIR`: Analyze live. A local server (127.0.0.1 only) behind the report in DIR: the
page posts a PR number or a commit sha, the server runs the PR X-ray static analysis on that one change
(judge/pr_xray.py analyze_one_change: Eclipse JDT call graph + PMD + Semgrep team rules) and the page polls progress.

Routes: GET / and static files of DIR, GET /api/health, POST /api/analyze {query}, POST /api/fix-proof {finding}
(only with --fix-proof: an LLM writes a patch for one design finding and the Fix Proof gates check it),
GET /api/jobs/<id>. One job at a time (analysis or Fix Proof); a second request while one runs is refused.
X-ray results are cached in memory and in DIR/tool_cache per (commit sha, B sha, tool versions): a repeat click
answers at once. Input is validated with strict regexes and only ever reaches git as one argument of an argument list
(no shell). POSTs must come from the server's own origin
(Origin header, when present) and Fix Proof spends at most --llm-budget-usd per server process.
"""
from __future__ import annotations

import hashlib
import importlib.util
import inspect
import json
import re
import secrets
import subprocess
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from repojudge.integrations.callgraph import CallGraph, build_call_graph
from repojudge.integrations.external_tools import ToolCache, read_tool_version
from repojudge.integrations.sarif_tools import read_installed_versions
from repojudge.judge.pr_xray import (VERSION, BlastRadius, ModuleContext, XrayTargetError, analyze_one_change,
                                     count_changed_files_by_extension, read_commit_meta)
from repojudge.judge.snapshots import load_snapshot, resolve_rev
from repojudge.report.judge_view import slim_pr_xray_item

PR_RE = re.compile(r"^#?\s*(\d{1,6})$")
SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
MAX_BODY = 4096
STAGES = [("resolve", "Resolve"), ("diff", "Diff"), ("parse_before", "Parse before"), ("parse_after", "Parse after"),
          ("calls", "Calls & cycles"), ("endpoints", "Endpoints"), ("pmd", "PMD"), ("semgrep", "Semgrep")]
MERGED_INTO = {"cycles": "calls"}           # progress keys shown inside another step
PARALLEL = {"parse_before": "parse_after"}  # both sides parse at once
HINT = "Type a PR number (#14360) or a commit sha (7 to 40 hex characters)."
FINDING_RE = re.compile(r"^(file|[a-z_]+):[0-9a-f]{8}$")
FP_HINT = "Open the report from `repojudge serve` and click Generate patch on an eligible card."
FP_ELIGIBILITY_TOP = 20   # /api/health tells the page which of the top N cards (by position) can get a patch
FP_ENGINE = ("repojudge.judge.fix_proof", "repojudge.judge.snapshot_overlay", "repojudge.llm.fix_patch",
             "repojudge.commands.fixproof")
FP_GATE_STAGE = {"G1": "apply", "G2": "apply", "G3": "reanalyze", "G4": "reanalyze", "G6": "reanalyze",
                 "G7": "reanalyze", "G5": "jdt", "G8": "gradle"}   # stage that runs each gate (fix_proof.verify_edits)
FP_DEFAULT_BUDGET_USD = 2.0
ERROR_STATUS = {"busy": 409, "budget": 409, "disabled": 403, "forbidden": 403, "not_found": 404}


# ---------------------------------------------------------------- entry point

def run_serve_command(a) -> None:
    app = load_live_app_and_log(a.repo, a.out, a.b)
    app.fix_proof = build_fix_proof_live_and_log(a, app) if getattr(a, "fix_proof", False) else None
    jobs = LiveJobs(app.analyze, app.prove)
    app.warm = [jobs.submit_or_queue_warm(q) for q in parse_warm_list(a.warm)]
    jobs.start_worker()
    server = build_http_server(app, jobs, a.port)
    log(f"Analyze live: http://127.0.0.1:{a.port}/  (Ctrl+C stops)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def parse_warm_list(text: str | None) -> list[str]:
    return [q.strip() for q in (text or "").split(",") if q.strip()]


def log(msg: str) -> None:
    print(f"[serve {time.strftime('%H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------- input: PR number or commit sha (pure + git)

def parse_query(query) -> tuple[str, str]:
    """('pr', '14360') or ('commit', 'abc1234'); XrayTargetError(bad_input) for anything else."""
    q = query.strip() if isinstance(query, str) else ""
    if 0 < len(q) <= 64:
        if m := PR_RE.match(q):
            return "pr", str(int(m.group(1)))
        if SHA_RE.match(q):
            return "commit", q.lower()
    raise XrayTargetError("bad_input", "That is not a PR number or a commit sha.", HINT)


def resolve_target_to_commit(repo: str, b_sha: str, kind: str, value: str) -> str:
    """Full sha of the PR's squash commit on B's first-parent history, or of the commit; XrayTargetError(not_found)."""
    if kind == "pr":
        out = git_out(repo, "log", "--first-parent", "--format=%H%x1f%s", f"--grep=(#{value})$", b_sha)
        for line in out.splitlines():
            sha, _, subject = line.partition("\x1f")
            if subject.rstrip().endswith(f"(#{value})"):
                return sha
        raise XrayTargetError("not_found", f"PR #{value} not found in this repo's history.",
                              "Only merged PRs on the main line up to B are known; try one of the examples.")
    sha = git_out(repo, "rev-parse", "--verify", "--quiet", f"{value}^{{commit}}").strip()
    if not sha:
        raise XrayTargetError("not_found", f"Commit {value} not found in this repository.", HINT)
    return sha


def git_out(repo: str, *args: str) -> str:
    r = subprocess.run(["git", "-C", repo, *args], capture_output=True, encoding="utf-8", errors="replace")
    return r.stdout if r.returncode == 0 else ""


# ---------------------------------------------------------------- the loaded repo at B

class LiveApp:
    """Snapshot + full call graph at B (loaded once), shared module context and blast radius, result cache."""

    def __init__(self, repo: str, out: Path, sb, graph_b: CallGraph, cache: ToolCache, versions: dict[str, str]):
        self.repo, self.out, self.sb, self.graph_b, self.cache = repo, out, sb, graph_b, cache
        self.ctx, self.blast = ModuleContext(repo, sb, cache), BlastRadius(graph_b, sb)
        self.versions = dict(versions, callgraph=read_tool_version("callgraph"), xray=VERSION)
        self.results: dict[str, dict] = {}
        self.warm: list = []
        self.fix_proof: FixProofLive | None = None

    def health(self) -> dict:
        return dict(ok=self.graph_b.is_ran(), repo=Path(self.repo).name, b_sha=self.sb.sha, b_date=self.sb.date,
                    graph=dict(methods=len(self.graph_b.methods), edges=len(self.graph_b.edges), status=self.graph_b.status),
                    tools=self.versions, warm=[dict(query=j.query, state=j.state, job=j.id) for j in self.warm],
                    fix_proof=read_fix_proof_health(self.fix_proof))

    def prove(self, job: "Job") -> dict:
        if self.fix_proof is None:
            raise fix_proof_disabled_error()
        return self.fix_proof.prove(job)

    def analyze(self, job: "Job") -> dict:
        kind, value = parse_query(job.query)
        sha = resolve_target_to_commit(self.repo, self.sb.sha, kind, value)
        job.report("resolve", dict(text=f"{'PR #' + value if kind == 'pr' else 'commit'} = {sha[:10]}"))
        key = self.result_key(sha)
        hit = self.results.get(key) or self.load_cached_result(key)
        if hit:
            job.mark_all_stages_cached()
            return dict(hit, from_cache=True)
        t0 = time.time()
        item = analyze_one_change(self.repo, self.sb, self.graph_b, sha, self.cache, job.report,
                                  meta=read_commit_meta(self.repo, sha), ctx=self.ctx, blast=self.blast)
        result = self.build_change_result_or_raise(item, sha, round(time.time() - t0, 1))
        self.save_result(key, result)
        return dict(result, from_cache=False)

    def build_change_result_or_raise(self, item: dict, sha: str, seconds: float) -> dict:
        name = f"PR #{item['pr']}" if item.get("pr") else f"Commit {sha[:10]}"
        if item["status"] == "no Java change":
            exts = count_changed_files_by_extension(self.repo, item["parent"], sha)
            what = ", ".join(f"{n} {e}" for e, n in list(exts.items())[:4]) or "no files"
            raise XrayTargetError("no_java_change", f"{name} changed no Java file, so there is no call graph to compare.",
                                  f"It changed {sum(exts.values())} files ({what}). Try a PR that touches the server.")
        if item["status"] != "ran" and not item["status"].startswith("no changed Java file exists at B"):
            raise XrayTargetError("parse_failed", f"{name} could not be parsed: {item['status']}.")
        return dict(kind="change", sha=sha, parent=item.get("parent"), pr=item.get("pr"), subject=item.get("subject"),
                    date=item.get("date"), seconds=seconds, item=slim_pr_xray_item(item), b_sha=self.sb.sha)

    def result_key(self, sha: str) -> str:
        return hashlib.sha1(json.dumps([sha, self.sb.sha, self.versions], sort_keys=True).encode()).hexdigest()[:16]

    def load_cached_result(self, key: str) -> dict | None:
        p = self.out / "tool_cache" / f"live-xray-{key}.json"
        if not p.exists():
            return None
        self.results[key] = json.loads(p.read_text())
        return self.results[key]

    def save_result(self, key: str, result: dict) -> None:
        self.results[key] = result
        (self.out / "tool_cache").mkdir(parents=True, exist_ok=True)
        (self.out / "tool_cache" / f"live-xray-{key}.json").write_text(json.dumps(result, sort_keys=True))


def load_live_app_and_log(repo: str, out: str, b_spec: str) -> LiveApp:
    outp = Path(out).resolve()
    b = read_b_sha_from_judge_json(outp) or resolve_rev(repo, b_spec)
    t0 = time.time()
    sb = load_snapshot(repo, b)
    log(f"snapshot at B {sb.sha[:10]}: {len(sb.files)} files in {time.time() - t0:.1f} s")
    cache = ToolCache(outp / "tool_cache")
    t0 = time.time()
    graph_b = build_call_graph(repo, sb.sha, cache, sb.declared)
    log(f"call graph at B: {graph_b.status}, {len(graph_b.methods)} methods, {len(graph_b.edges)} edges in {time.time() - t0:.1f} s")
    return LiveApp(repo, outp, sb, graph_b, cache, read_installed_versions())


def read_b_sha_from_judge_json(outp: Path) -> str | None:
    p = outp / "judge.json"
    try:
        return json.loads(p.read_text())["b"]["sha"] if p.exists() else None
    except (ValueError, KeyError, TypeError):
        return None


# ---------------------------------------------------------------- Fix Proof live: one finding, LLM patch + gates

class FixProofLive:
    """Fix Proof behind the "Generate patch" button. Holds a process-wide LLM ledger (own budget, written to
    DIR/fix_proof_usage.json) and the ProofBase (judge.json + snapshot at B), built once and reused by every job.
    `prove_fn` / `load_base_fn` default to the engine (judge/fix_proof.py, judge/snapshot_overlay.py); tests pass fakes."""

    def __init__(self, repo: str, out: Path, usage, snap_b=None, prove_fn=None, load_base_fn=None, select_fn=None):
        self.repo, self.out, self.usage, self.snap_b = repo, out, usage, snap_b
        self.prove_fn, self.load_base_fn, self.select_fn = prove_fn, load_base_fn, select_fn
        self.base = None
        self.base_lock = threading.Lock()
        self.eligibility = None                                  # {eligible, not_eligible, eligible_targets}, once

    # -- health
    def health_json(self) -> dict:
        el = self.eligibility or dict(eligible=[], not_eligible={}, eligible_targets=[])
        return dict(enabled=True, model=self.usage.model, budget_usd=self.usage.budget_usd,
                    spent_usd=round(self.usage.spent_usd(), 4), build_env=read_build_env_status(self.repo, self.out), **el)

    # -- the ProofBase and the eligibility of the top cards, once at start
    def start_loading_proof_base(self) -> None:
        threading.Thread(target=self.read_proof_base_and_eligibility_or_log, name="fix-proof-base", daemon=True).start()

    def read_proof_base_and_eligibility_or_log(self) -> None:
        base = self.read_proof_base_or_log()
        if base is not None:
            self.read_eligibility_or_log(base)

    def read_eligibility_or_log(self, base) -> dict | None:
        try:
            if self.eligibility is None:
                self.eligibility = build_eligibility(base, self.select_fn or engine_select_targets())
                log(f"fix proof: {len(self.eligibility['eligible'])} of the top {FP_ELIGIBILITY_TOP} cards can get a patch")
            return self.eligibility
        except Exception:                                        # the button then stays on; the click reports the reason
            log(f"fix proof: eligibility not computed:\n{traceback.format_exc()}")
            return None

    def read_proof_base_or_log(self):
        try:
            return self.read_proof_base()
        except Exception:                                        # the first click reports it cleanly
            log(f"fix proof: base not loaded:\n{traceback.format_exc()}")
            return None

    def read_proof_base(self):
        with self.base_lock:
            if self.base is None:
                t0 = time.time()
                self.base = build_proof_base(self.repo, self.out, self.snap_b, self.load_base_fn)
                log(f"fix proof: base at B {str(self.base.b_sha)[:10]} ready in {time.time() - t0:.1f} s")
            return self.base

    # -- validation (before a job exists, so the page gets a 400 with the reason)
    def check_finding_can_be_proved(self, finding_id) -> dict:
        """The eligible finding dict, or XrayTargetError: bad_input | not_found | not_eligible | budget."""
        fid = check_finding_id_format(finding_id)
        base = self.read_proof_base_or_raise()
        if not any(f.get("id") == fid for f in base.judged.get("findings") or []):
            raise XrayTargetError("not_found", f"Finding {fid} is not in this report's judge.json.", FP_HINT)
        eligible, not_attempted = (self.select_fn or engine_select_targets())(base, [fid], 1)
        hit = next((f for f in eligible if f.get("id") == fid), None)
        if hit is None:
            why = next((n.get("reason") for n in not_attempted if n.get("id") == fid), None) or "not eligible for Fix Proof"
            raise XrayTargetError("not_eligible", f"No patch for this finding: {str(why).rstrip('.')}.",
                                  "Fix Proof handles design findings with a clear fix (e.g. a brain controller).")
        if not self.usage.can_spend():
            raise XrayTargetError("budget", f"The Fix Proof budget of ${self.usage.budget_usd:.2f} for this server is used up.",
                                  "Restart `repojudge serve` (optionally with a higher --llm-budget-usd).")
        return hit

    def read_proof_base_or_raise(self):
        try:
            return self.read_proof_base()
        except Exception:
            log(f"fix proof: base not loaded:\n{traceback.format_exc()}")
            raise XrayTargetError("internal", "Fix Proof could not load this report's judge.json and snapshot.",
                                  "Run `repojudge judge` for this repo into the same --out DIR first.") from None

    # -- one job
    def prove(self, job: "Job") -> dict:
        finding = self.check_finding_can_be_proved(job.query)
        base = self.read_proof_base()
        t0 = time.time()
        proof = self.run_prove_finding_or_raise(base, finding, job)
        job.mark_fix_proof_outcome(proof)
        write_live_proof_files(self.out, base, proof, self.usage, round(time.time() - t0, 1))
        return build_slim_proof(proof)

    def run_prove_finding_or_raise(self, base, finding: dict, job: "Job") -> dict:
        prove_fn = self.prove_fn or engine_prove_finding()
        try:
            return prove_fn(base, finding, self.usage, self.out / ".llm_cache" / "fix_patch", max_attempts=2,
                            report=job.report)
        except XrayTargetError:
            raise
        except Exception as e:                                   # LLM errors carry no key (llm/client.LLMError)
            log(f"fix proof {finding['id']} failed:\n{traceback.format_exc()}")
            raise XrayTargetError("internal", f"Fix Proof failed on the server ({type(e).__name__}).",
                                  "The server log has the details; try again or another finding.") from None


def build_eligibility(base, select_fn) -> dict:
    """Which of the top FP_ELIGIBILITY_TOP findings (by position) Fix Proof can attempt: ids, {id: reason} for the rest,
    and {id, position, file} of the eligible ones (the page names them on a card that cannot get a patch)."""
    eligible, skipped = select_fn(base, [], FP_ELIGIBILITY_TOP)
    return dict(eligible=[f["id"] for f in eligible],
                not_eligible={n["id"]: str(n.get("reason") or "not eligible for Fix Proof") for n in skipped if n.get("id")},
                eligible_targets=[dict(id=f["id"], position=f.get("position"), file=(f.get("files") or [None])[0])
                                  for f in eligible])


def build_fix_proof_live_and_log(a, app: LiveApp) -> "FixProofLive | None":
    if not is_fix_proof_engine_installed():
        log("fix proof: engine not installed (judge/fix_proof.py); the Generate patch button stays off")
        return None
    from repojudge.commands.fixproof import DEFAULT_MODEL, build_usage
    budget = getattr(a, "llm_budget_usd", None) or FP_DEFAULT_BUDGET_USD
    fp = FixProofLive(app.repo, app.out, build_usage(getattr(a, "llm_model", None) or DEFAULT_MODEL, budget), snap_b=app.sb)
    log(f"fix proof: on, model {fp.usage.model or 'none (no LLM key: cached answers only)'}, budget ${budget:.2f}")
    fp.start_loading_proof_base()
    return fp


def is_fix_proof_engine_installed() -> bool:
    try:
        return all(importlib.util.find_spec(m) is not None for m in FP_ENGINE)
    except (ImportError, ValueError):
        return False


def engine_select_targets():
    from repojudge.judge.fix_proof import select_targets
    return select_targets


def engine_prove_finding():
    from repojudge.judge.fix_proof import prove_finding
    return prove_finding


def build_proof_base(repo: str, out: Path, snap_b, load_base_fn=None):
    """judge/snapshot_overlay.load_proof_base; hands over the snapshot already loaded at B when it is judge.json's B
    and the loader takes one (`snap=`), so the server does not parse the repo twice."""
    if load_base_fn is None:
        from repojudge.judge.snapshot_overlay import load_proof_base as load_base_fn
    repo = str(Path(repo).resolve())
    if snap_b is not None and snap_b.sha == read_b_sha_from_judge_json(out) and accepts_keyword(load_base_fn, "snap"):
        return load_base_fn(repo, out, snap=snap_b)
    return load_base_fn(repo, out)


def accepts_keyword(fn, name: str) -> bool:
    try:
        return name in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def check_finding_id_format(finding_id) -> str:
    fid = finding_id if isinstance(finding_id, str) else ""
    if len(fid) > 64 or not FINDING_RE.fullmatch(fid):          # fullmatch: no trailing newline sneaks through `$`
        raise XrayTargetError("bad_input", "That is not a finding id (like file:0dc58104).", FP_HINT)
    return fid


def fix_proof_disabled_error() -> XrayTargetError:
    return XrayTargetError("disabled", "Fix Proof is off on this server.",
                           "Restart with `repojudge serve <repo> --out <dir> --fix-proof`.")


def read_fix_proof_health(fp: "FixProofLive | None") -> dict:
    if fp is None:
        return dict(enabled=False, model=None, budget_usd=None, spent_usd=0.0, build_env="not prepared",
                    reason="start with --fix-proof" if is_fix_proof_engine_installed() else "Fix Proof engine not installed")
    return fp.health_json()


def read_build_env_status(repo: str, out: Path) -> str:
    """"ready" when integrations/build_check finds a prepared Gradle env for B (READY.json, baseline passed)."""
    try:
        from repojudge.integrations.build_check import find_ready_build_env
        return "ready" if find_ready_build_env(Path(repo).name, read_b_sha_from_judge_json(out) or "") else "not prepared"
    except Exception:                                            # missing module or unreadable READY.json
        return "not prepared"


def write_live_proof_files(out: Path, base, proof: dict, usage, seconds: float) -> None:
    """The same files as `repojudge fix-proof` (commands/fixproof.py): this finding's proof.json (+ patch.diff when
    accepted), then fix_proof.json rebuilt from every proof of the same B + judge hash (this one replaces an earlier
    proof of the same finding; the selftest summary of a batch run is kept), the ledger fix_proof_usage.json, and the
    Fix Proof payload re-embedded into DIR/index.html so a reload shows it."""
    from repojudge.commands import fixproof
    fid = proof["finding"]["id"]
    fixproof.write_proof_files(out, [proof])
    proofs = [p for p in read_existing_proofs(out, base) if p["finding"]["id"] != fid] + [proof]
    proofs.sort(key=lambda p: p["finding"].get("position") or 999)
    previous = read_previous_index(out, base)
    done = {p["finding"]["id"] for p in proofs}
    not_attempted = [n for n in previous.get("not_attempted") or [] if n.get("id") not in done]
    index = fixproof.build_index(base, usage.model or fixproof.DEFAULT_MODEL, proofs, not_attempted, None, usage, seconds)
    index["selftest"] = previous.get("selftest")
    fixproof.write_index_and_ledger(out, index, usage)
    embed_proofs_in_report_or_log(out)


def read_existing_proofs(out: Path, base) -> list[dict]:
    proofs = []
    for p in sorted((out / "fix_proof").glob("*/proof.json")):
        try:
            d = json.loads(p.read_text())
        except ValueError:
            continue
        if (d.get("repo") or {}).get("b_sha") == base.b_sha and d.get("judge_hash") == base.judge_hash:
            proofs.append(d)
    return proofs


def read_previous_index(out: Path, base) -> dict:
    """fix_proof.json of an earlier run on the same B + judge hash, else {}."""
    try:
        index = json.loads((out / "fix_proof.json").read_text())
    except (OSError, ValueError):
        return {}
    same = isinstance(index, dict) and index.get("b_sha") == base.b_sha and index.get("judge_hash") == base.judge_hash
    return index if same else {}


def embed_proofs_in_report_or_log(out: Path) -> None:
    try:
        from repojudge.report.fix_proof_view import embed_fix_proof_in_report
        embed_fix_proof_in_report(out)
    except Exception as e:                                       # the page has the proof from the job result anyway
        log(f"fix proof: index.html not updated ({type(e).__name__}: {e})")


def build_slim_proof(proof: dict) -> dict:
    """The page's shape of a proof, D.fix_proof.by_finding[id] (report/fix_proof_view.slim_proof)."""
    from repojudge.report.fix_proof_view import slim_proof
    return slim_proof(proof)


# ---------------------------------------------------------------- jobs: one at a time

class Job:
    """kind "analyze" (STAGES, PR X-ray) or "fix_proof" (judge/fix_proof_types.STAGES; query = the finding id)."""

    def __init__(self, query: str, kind: str = "analyze"):
        self.id, self.query, self.kind, self.state = secrets.token_hex(6), query, kind, "queued"
        self.stages = [dict(key=k, label=lbl, state="pending", ms=None, text="") for k, lbl in read_stages_of(kind)]
        self.result = self.error = None
        self.created, self.started, self.finished = time.time(), None, None
        self.last_event = None
        self.detail, self.attempt = "", None
        self.lock = threading.Lock()

    def start(self) -> None:
        with self.lock:
            self.state, self.started = "running", time.time()
            self.last_event = self.started
            self.mark_next_stages_running()

    def report(self, key: str, detail: dict | None = None) -> None:
        """progress callback. analyze: stage `key` is done (ms from detail or since the last event). fix_proof: stage
        `key` starts (judge/fix_proof.py reports each stage before it runs; a second attempt starts at "llm" again)."""
        detail, now = detail or {}, time.time()
        with self.lock:
            if self.kind == "fix_proof":
                self.record_fix_proof_stage_start(key, detail, now)
            else:
                self.record_analyze_progress(key, detail, now)

    def record_analyze_progress(self, key: str, detail: dict, now: float) -> None:
        target = MERGED_INTO.get(key, key)
        stage = next((s for s in self.stages if s["key"] == target), None)
        if stage is None:
            return
        if target != key:
            stage["text"] = (stage["text"] + " · " if stage["text"] else "") + detail.get("text", "")
            return
        stage["state"], stage["text"] = "done", detail.get("text", "")
        stage["ms"] = detail.get("ms", int((now - self.last_event) * 1000))
        self.last_event = now
        self.mark_next_stages_running()

    def record_fix_proof_stage_start(self, key: str, detail: dict, now: float) -> None:
        idx = next((i for i, s in enumerate(self.stages) if s["key"] == key), None)
        if idx is None:
            return
        self.attempt = detail.get("attempt", self.attempt)
        text = build_fix_proof_stage_text(key, detail)
        if self.stages[idx]["state"] == "running":               # "packet" runs from the job's start: keep its clock
            self.stages[idx]["text"], self.detail = text, text
            return
        self.close_running_stages(now)
        self.reset_stages_after(idx)
        for s in self.stages[:idx]:                              # not reached on this attempt (e.g. G1 failed)
            if s["state"] == "pending":
                s["state"] = "skipped"
        self.stages[idx].update(state="running", ms=None, text=text)
        self.detail, self.last_event = text, now

    def close_running_stages(self, now: float) -> None:
        for s in self.stages:
            if s["state"] == "running":
                s["state"], s["ms"] = "done", int((now - self.last_event) * 1000)

    def reset_stages_after(self, idx: int) -> None:
        """a stage started again (attempt 2): the later stages run again too."""
        for s in self.stages[idx + 1:]:
            s.update(state="pending", ms=None, text="")

    def mark_fix_proof_outcome(self, proof: dict) -> None:
        """At the end: the running stage is done; the stage of the failed gate (or "llm" without an answer) failed."""
        with self.lock:
            self.close_running_stages(time.time())
            verdict = proof.get("verdict") or {}
            gate = verdict.get("failed_gate")
            key = FP_GATE_STAGE.get(gate) or ("llm" if verdict.get("status") == "no_answer" else None)
            stage = next((s for s in self.stages if s["key"] == key), None)
            if stage is not None:
                stage.update(state="failed", text=verdict.get("label") or str(gate or ""))
                self.detail = stage["text"]

    def mark_next_stages_running(self) -> None:
        nxt = next((s for s in self.stages if s["state"] in ("pending", "running")), None)
        if nxt:
            nxt["state"] = "running"
            other = next((s for s in self.stages if s["key"] == PARALLEL.get(nxt["key"])), None)
            if other and other["state"] == "pending":
                other["state"] = "running"

    def mark_all_stages_cached(self) -> None:
        with self.lock:
            for s in self.stages:
                if s["state"] != "done":
                    s["state"], s["ms"], s["text"] = "done", 0, "cached"

    def finish(self, result: dict | None, error: dict | None) -> None:
        with self.lock:
            self.result, self.error, self.finished = result, error, time.time()
            self.state = "error" if error else "done"
            for s in self.stages:
                if s["state"] in ("pending", "running"):         # failed / skipped stages keep their state
                    s["state"] = "skipped" if not error else ("failed" if s["state"] == "running" else "skipped")

    def as_dict(self) -> dict:
        with self.lock:
            end = self.finished or time.time()
            return dict(id=self.id, query=self.query, kind=self.kind, state=self.state,
                        stages=[dict(s) for s in self.stages], detail=self.detail, attempt=self.attempt,
                        result=self.result, error=self.error, elapsed=round(end - (self.started or self.created), 2))


def build_fix_proof_stage_text(key: str, detail: dict) -> str:
    """One short line for the page from the engine's progress detail (no prompt text, no key)."""
    n = detail.get("attempt")
    parts = [f"attempt {n}"] if n else []
    if key == "packet" and detail.get("bytes"):
        parts.append(f"{int(detail['bytes']) // 1000} KB of code and facts")
    if key == "llm" and detail.get("retry"):
        parts.append("retry with the failed gate's evidence")
    if key == "apply" and detail.get("edits") is not None:
        parts.append(f"{detail['edits']} edit{'s' if detail['edits'] != 1 else ''}")
    if key == "reanalyze" and detail.get("files") is not None:
        parts.append(f"{detail['files']} changed file{'s' if detail['files'] != 1 else ''}")
    return " · ".join(parts)


def read_stages_of(kind: str):
    if kind == "fix_proof":
        from repojudge.judge.fix_proof_types import STAGES as FIX_PROOF_STAGES
        return FIX_PROOF_STAGES
    return STAGES


class LiveJobs:
    """One worker thread, one job at a time. submit() refuses while a job is queued or running (busy), except the
    same query, which returns the job already under way. Warm queries queue up behind each other at start.
    Fix Proof jobs (submit_fix_proof) share the one worker and the busy rule."""

    def __init__(self, analyze, prove=None):
        self.analyze, self.prove, self.jobs, self.pending = analyze, prove, {}, []
        self.lock, self.wake = threading.Lock(), threading.Event()

    def submit(self, query: str) -> "Job":
        parse_query(query)                                       # bad input fails before a job exists
        return self.enqueue_unless_busy(query, "analyze")

    def submit_fix_proof(self, finding_id: str) -> "Job":
        """finding_id was checked (FixProofLive.check_finding_can_be_proved) before this call."""
        return self.enqueue_unless_busy(finding_id, "fix_proof")

    def enqueue_unless_busy(self, query: str, kind: str) -> "Job":
        with self.lock:
            busy = [j for j in self.jobs.values() if j.state in ("queued", "running")]
            same = next((j for j in busy if j.kind == kind and j.query.strip() == query.strip()), None)
            if same:
                return same
            if busy:
                what = "A Fix Proof" if busy[0].kind == "fix_proof" else "Another analysis"
                again = "click Generate patch again" if kind == "fix_proof" else "click Analyze again"
                raise XrayTargetError("busy", f"{what} is running.", f"Wait a few seconds and {again}.")
            return self.enqueue(query, kind)

    def submit_or_queue_warm(self, query: str) -> "Job":
        with self.lock:
            return self.enqueue(query)

    def enqueue(self, query: str, kind: str = "analyze") -> "Job":
        job = Job(query, kind)
        self.jobs[job.id] = job
        self.pending.append(job)
        self.drop_old_jobs()
        self.wake.set()
        return job

    def drop_old_jobs(self) -> None:
        done = [j for j in self.jobs.values() if j.state in ("done", "error")]
        for j in sorted(done, key=lambda j: j.created)[:-50]:
            self.jobs.pop(j.id, None)

    def get(self, job_id: str) -> "Job | None":
        return self.jobs.get(job_id)

    def start_worker(self) -> None:
        threading.Thread(target=self.run_forever, name="analyze-live", daemon=True).start()

    def run_forever(self) -> None:
        while True:
            if not self.run_next_job():
                self.wake.wait(1.0)
                self.wake.clear()

    def run_next_job(self) -> bool:
        with self.lock:
            job = self.pending.pop(0) if self.pending else None
        if job is None:
            return False
        job.start()
        run = self.prove if job.kind == "fix_proof" else self.analyze
        try:
            if run is None:
                raise fix_proof_disabled_error()
            job.finish(run(job), None)
            log(f"job {job.id} {job.kind} {job.query!r}: done in {job.as_dict()['elapsed']} s")
        except XrayTargetError as e:
            job.finish(None, e.as_dict())
            log(f"job {job.id} {job.kind} {job.query!r}: {e.code}: {e.message}")
        except Exception:                                        # never a stack trace to the page
            log(f"job {job.id} {job.kind} {job.query!r} failed:\n{traceback.format_exc()}")
            job.finish(None, internal_error_of(job.kind))
        return True


def internal_error_of(kind: str) -> dict:
    if kind == "fix_proof":
        return dict(code="internal", message="Fix Proof failed on the server.",
                    hint="The server log has the details; try again or another finding.", choices=[])
    return dict(code="internal", message="The analysis failed on the server.",
                hint="The server log has the details; try another PR.", choices=[])


# ---------------------------------------------------------------- HTTP

def build_http_server(app: LiveApp, jobs: LiveJobs, port: int) -> ThreadingHTTPServer:
    handler = type("LiveHandler", (LiveHandler,), dict(app=app, jobs=jobs, port=port))
    return ThreadingHTTPServer(("127.0.0.1", port), handler)


class LiveHandler(BaseHTTPRequestHandler):
    app: LiveApp
    jobs: LiveJobs
    port: int
    server_version = "repojudge-live"

    def log_message(self, fmt: str, *args) -> None:
        if not self.path.startswith("/api/jobs/"):
            log(f"{self.command} {self.path.split('?')[0]} {args[1] if len(args) > 1 else ''}")

    def is_local_host(self) -> bool:
        """DNS-rebinding guard: only 127.0.0.1 / localhost on our port."""
        host = self.headers.get("Host", "")
        return host in (f"127.0.0.1:{self.port}", f"localhost:{self.port}")

    def do_GET(self) -> None:
        if not self.is_local_host():
            return self.send_json(403, dict(error=dict(code="forbidden", message="Local requests only.")))
        path = urlsplit(self.path).path
        if path == "/api/health":
            return self.send_json(200, self.app.health())
        if m := re.fullmatch(r"/api/jobs/([0-9a-f]{12})", path):
            job = self.jobs.get(m.group(1))
            return self.send_json(200, job.as_dict()) if job else self.send_json(404, dict(error=dict(code="not_found", message="No such job.")))
        return self.send_static_file(path)

    def is_same_origin(self) -> bool:
        """CSRF guard for POSTs: a browser's Origin header, when sent, must be this server's own origin."""
        origin = self.headers.get("Origin")
        return origin is None or origin == f"http://{self.headers.get('Host', '')}"

    def do_POST(self) -> None:
        path = urlsplit(self.path).path
        if not self.is_local_host() or path not in ("/api/analyze", "/api/fix-proof"):
            return self.send_json(404, dict(error=dict(code="not_found", message="Unknown route.")))
        if not self.is_same_origin():
            return self.send_json(403, dict(error=dict(code="forbidden", message="Requests from other pages are refused.")))
        try:
            job = self.submit_analyze_job() if path == "/api/analyze" else self.submit_fix_proof_job()
        except XrayTargetError as e:
            return self.send_json(ERROR_STATUS.get(e.code, 400), dict(error=e.as_dict()))
        return self.send_json(202, dict(job=job.id))

    def submit_analyze_job(self) -> "Job":
        return self.jobs.submit(self.read_field_from_json_body("query", HINT))

    def submit_fix_proof_job(self) -> "Job":
        fp = getattr(self.app, "fix_proof", None)
        if fp is None:
            raise fix_proof_disabled_error()
        finding = fp.check_finding_can_be_proved(self.read_field_from_json_body("finding", FP_HINT))
        return self.jobs.submit_fix_proof(finding["id"])

    def read_field_from_json_body(self, name: str, hint: str):
        n = int(self.headers.get("Content-Length") or 0) if (self.headers.get("Content-Length") or "0").isdigit() else 0
        if not 0 < n <= MAX_BODY or "application/json" not in self.headers.get("Content-Type", ""):
            raise XrayTargetError("bad_input", f"Send a small JSON body {{\"{name}\": ...}}.", hint)
        try:
            body = json.loads(self.rfile.read(n))
        except ValueError:
            raise XrayTargetError("bad_input", "The request body is not JSON.", hint) from None
        return body.get(name) if isinstance(body, dict) else None

    def send_json(self, code: int, data: dict) -> None:
        raw = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def send_static_file(self, path: str) -> None:
        f = resolve_static_path(self.app.out, path)
        if f is None:
            return self.send_json(404, dict(error=dict(code="not_found", message="Not found.")))
        raw = f.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", CONTENT_TYPES.get(f.suffix, "application/octet-stream"))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


CONTENT_TYPES = {".html": "text/html; charset=utf-8", ".css": "text/css", ".js": "text/javascript", ".json": "application/json",
                 ".md": "text/markdown; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png", ".woff2": "font/woff2",
                 ".diff": "text/x-diff; charset=utf-8"}


def resolve_static_path(out: Path, path: str) -> Path | None:
    """A file inside `out` (index.html for /), never outside it, never a hidden file, never the tool cache."""
    rel = path.lstrip("/") or "index.html"
    if any(part.startswith(".") or part == "tool_cache" for part in Path(rel).parts):
        return None
    f = (out / rel).resolve()
    return f if f.is_file() and f.is_relative_to(out.resolve()) and f.suffix in CONTENT_TYPES else None
