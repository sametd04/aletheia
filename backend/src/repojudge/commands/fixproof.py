"""`repojudge fix-proof <repo> --out DIR [--finding ID]... [--top N] [--attempts 3] [--replay] [--selftest]`:
an LLM writes a code patch for a top design finding, deterministic gates check it (judge/fix_proof.py), the report
shows the receipt. Reads DIR/judge.json (never writes it). Writes DIR/fix_proof.json (index),
DIR/fix_proof/<id>/proof.json + patch.diff, DIR/fix_proof_usage.json (ledger), DIR/fix_proof_plan.json (prompts +
estimate, also without a key) and re-embeds the Fix Proof payload into DIR/index.html (report/fix_proof_view.py)."""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

from repojudge.commands.analyze import apply_run_settings
from repojudge.core import config
from repojudge.judge import fix_proof, snapshot_overlay
from repojudge.judge.fix_proof_types import VERSION, no_report
from repojudge.llm import fix_patch
from repojudge.llm.usage import Usage
from repojudge.report.fix_proof_view import embed_fix_proof_in_report, proof_dir_name
from repojudge.selftest import fix_proof_decoys

DEFAULT_MODEL = "claude-sonnet-5-5"   # patches need a stronger model than the one-paragraph judge
DEFAULT_TOP = 3                       # without --finding: the judge's top 3 eligible findings
DEFAULT_BUDGET_USD = 2.0
INDEX_FILE, USAGE_FILE, PROOF_DIR = "fix_proof.json", "fix_proof_usage.json", "fix_proof"


def run_fixproof_command(a) -> dict:
    """a: parsed CLI args. --llm-model beats the default model (claude-sonnet-5-5); the provider and key come from the
    environment / .env as for `judge`."""
    model = apply_fixproof_settings(a)
    index = run_fixproof(a.repo, a.out, a.finding or [], a.top if a.top is not None else DEFAULT_TOP, a.attempts, model,
                         a.replay, a.selftest, a.llm_budget_usd, report=print_stage)
    print_summary_table(index)
    return index


def apply_fixproof_settings(a) -> str:
    """The run settings of `judge` (CLI > env > repojudge.toml), except that the model defaults to DEFAULT_MODEL."""
    a.llm_model = a.llm_model or DEFAULT_MODEL
    return apply_run_settings(a)["llm_model"]


def run_fixproof(repo: str, out, finding_ids: list[str], top: int, attempts: int = fix_proof.MAX_ATTEMPTS, model: str = DEFAULT_MODEL,
                 replay: bool = False, selftest: bool = False, budget_usd: float | None = DEFAULT_BUDGET_USD,
                 report=no_report) -> dict:
    out = Path(out)
    t0 = time.time()
    usage = build_usage(model, budget_usd)
    base = snapshot_overlay.load_proof_base(str(Path(repo).resolve()), out)
    eligible, not_attempted = fix_proof.select_targets(base, list(finding_ids), top)
    write_cost_plan(base, eligible, out, usage.model or model)
    stored = read_stored_attempts(out, eligible) if replay else {}
    eligible, not_attempted = drop_findings_without_stored_edits(eligible, not_attempted, stored, replay)
    proofs = [prove_one_finding(base, f, usage, out, attempts, stored.get(f["id"]), report) for f in eligible]
    decoys = fix_proof_decoys.run_decoys(base) if selftest else None
    previous = read_previous_index(out, base) if finding_ids else {}
    write_proof_files(out, proofs)
    if finding_ids:
        proofs, not_attempted = merge_with_existing_proofs(out, base, proofs, not_attempted, previous)
    index = build_index(base, usage.model or model, proofs, not_attempted, decoys, usage, round(time.time() - t0, 1))
    if finding_ids and decoys is None:
        index["selftest"] = previous.get("selftest")
    write_index_and_ledger(out, index, usage, keep_earlier_rows=bool(finding_ids))
    embed_fix_proof_in_report(out)
    return index


def merge_with_existing_proofs(out: Path, base, proofs: list[dict], not_attempted: list[dict],
                               previous: dict) -> tuple[list[dict], list[dict]]:
    """A --finding re-run keeps every other proof of the same B + judge hash (like the live server): this run's proofs
    replace earlier ones of the same finding; earlier not-attempted rows stay unless the finding now has a proof."""
    fresh = {p["finding"]["id"] for p in proofs}
    merged = [p for p in read_existing_proofs(out, base) if p["finding"]["id"] not in fresh] + list(proofs)
    merged.sort(key=lambda p: p["finding"].get("position") or 999)
    done = {p["finding"]["id"] for p in merged}
    rows = {n.get("id"): n for n in list(previous.get("not_attempted") or []) + list(not_attempted)}
    return merged, [n for i, n in rows.items() if i not in done]


def read_existing_proofs(out: Path, base) -> list[dict]:
    """Every <out>/fix_proof/*/proof.json made on the same B + judge hash."""
    proofs = []
    for p in sorted((out / PROOF_DIR).glob("*/proof.json")):
        d = read_json(p)
        if d and (d.get("repo") or {}).get("b_sha") == base.b_sha and d.get("judge_hash") == base.judge_hash:
            proofs.append(d)
    return proofs


def read_previous_index(out: Path, base) -> dict:
    """fix_proof.json of an earlier run on the same B + judge hash, else {}."""
    index = read_json(out / INDEX_FILE)
    same = isinstance(index, dict) and index.get("b_sha") == base.b_sha and index.get("judge_hash") == base.judge_hash
    return index if same else {}


def build_usage(model: str, budget_usd: float | None) -> Usage:
    """A ledger of its own (not the judge's llm_usage.json); the model goes into the environment the client reads."""
    config.apply_llm_env(dict(llm_model=model))
    return Usage(budget_usd=budget_usd)


def write_cost_plan(base, eligible: list[dict], out: Path, model: str) -> dict:
    """fix_proof_plan.json: the exact first-attempt prompts + cost estimate, written even without a key."""
    packets = [fix_proof.build_patch_packet(base, f) for f in eligible]
    return fix_patch.build_cost_plan(packets, out, model)


def read_stored_attempts(out: Path, eligible: list[dict]) -> dict[str, dict]:
    """--replay: finding id -> its accepted attempt (else its last attempt) from an earlier proof.json, only when that
    attempt has edits. The whole attempt dict {edits, summary, moved, source, ...} is what
    fix_proof.build_replay_attempt expects (a bare list of edits would be read as a list of attempts)."""
    stored = {}
    for f in eligible:
        proof = read_json(out / PROOF_DIR / proof_dir_name(f["id"]) / "proof.json")
        attempt = pick_replay_attempt(proof)
        if attempt and attempt.get("edits"):
            stored[f["id"]] = attempt
    return stored


def pick_replay_attempt(proof: dict | None) -> dict | None:
    attempts = (proof or {}).get("attempts") or []
    accepted = (proof or {}).get("accepted_attempt")
    return next((x for x in attempts if x.get("n") == accepted), attempts[-1] if attempts else None)


def drop_findings_without_stored_edits(eligible, not_attempted, stored, replay) -> tuple[list[dict], list[dict]]:
    """--replay never asks the LLM: a finding without stored edits moves to not_attempted."""
    if not replay:
        return eligible, not_attempted
    missing = [f for f in eligible if f["id"] not in stored]
    rows = [dict(id=f["id"], title=f.get("title"), position=f.get("position"), reason="--replay: no stored proof.json edits")
            for f in missing]
    return [f for f in eligible if f["id"] in stored], list(not_attempted) + rows


def prove_one_finding(base, finding: dict, usage: Usage, out: Path, attempts: int, replay_edits, report) -> dict:
    return fix_proof.prove_finding(base, finding, usage, out / ".llm_cache" / "fix_patch", max_attempts=attempts,
                                   report=report, replay_edits=replay_edits)


def build_index(base, model: str, proofs: list[dict], not_attempted: list[dict], decoys, usage: Usage,
                seconds: float) -> dict:
    """fix_proof.json; `hash` covers only the proofs' own hashes (sorted), so the same inputs give the same hash."""
    rows = [build_index_row(p) for p in proofs]
    return dict(version=VERSION, repo=Path(base.repo).name, b_sha=base.b_sha, judge_hash=base.judge_hash, model=model,
                created=time.strftime("%Y-%m-%dT%H:%M:%S%z"), seconds=seconds,
                summary=summarize_verdicts(rows, not_attempted), proofs=rows, not_attempted=list(not_attempted),
                selftest=summarize_decoys(decoys), usage=summarize_usage(usage), hash=hash_index(proofs))


def build_index_row(proof: dict) -> dict:
    v, files = proof.get("verdict") or {}, ((proof.get("patch") or {}).get("files") or [])
    f = proof.get("finding") or {}
    return dict(id=f.get("id"), position=f.get("position"), title=f.get("title"), file=f.get("file"),
                verdict=v.get("status"), label=v.get("label"), level=v.get("level"), files=len(files),
                added=sum(int(x.get("added") or 0) for x in files), removed=sum(int(x.get("removed") or 0) for x in files),
                usd=(proof.get("cost") or {}).get("usd"), dir=f"{PROOF_DIR}/{proof_dir_name(f.get('id') or '')}")


def summarize_verdicts(rows: list[dict], not_attempted: list[dict]) -> dict:
    count = lambda s: sum(1 for r in rows if r["verdict"] == s)
    by_level = {str(n): sum(1 for r in rows if r["verdict"] == "verified" and r["level"] == n) for n in (1, 2, 3)}
    return dict(attempted=len(rows), verified=count("verified"), rejected=count("rejected"), unverified=count("unverified"),
                no_answer=count("no_answer"), not_attempted=len(not_attempted), by_level=by_level)


def summarize_decoys(decoys: list[dict] | None) -> dict | None:
    """Decoys must be rejected by their named gate; a row without expect_gate is the positive control (must verify)."""
    if decoys is None:
        return None
    planted = [d for d in decoys if d.get("expect_gate")]
    positives = [d for d in decoys if not d.get("expect_gate")]
    return dict(decoys=[{k: d.get(k) for k in ("name", "expect_gate", "got_gate", "ok")} for d in planted],
                positive_ok=all(bool(p.get("ok")) for p in positives) if positives else None)


def summarize_usage(usage: Usage) -> dict:
    return dict(calls=usage.calls, cache_hits=usage.cache_hits, tokens_in=usage.tokens_in, tokens_out=usage.tokens_out,
                usd=round(usage.spent_usd(), 6) if usage.cfg else 0.0)


def hash_index(proofs: list[dict]) -> str:
    joined = "\n".join(sorted(str(p.get("proof_hash") or "") for p in proofs))
    return hashlib.sha256(joined.encode()).hexdigest()[:16]


def write_proof_files(out: Path, proofs: list[dict]) -> None:
    """<out>/fix_proof/<id>/proof.json, plus patch.diff only for an accepted attempt (never a rejected patch)."""
    for proof in proofs:
        d = out / PROOF_DIR / proof_dir_name(proof["finding"]["id"])
        d.mkdir(parents=True, exist_ok=True)
        (d / "proof.json").write_text(json.dumps(proof, indent=1, ensure_ascii=False, sort_keys=True))
        diff = accepted_diff(proof)
        if diff is not None:
            (d / "patch.diff").write_text(diff)
        elif (d / "patch.diff").exists():
            (d / "patch.diff").unlink()              # an older accepted patch must not outlive a new rejection


def accepted_diff(proof: dict) -> str | None:
    n = proof.get("accepted_attempt")
    if n is None:
        return None
    return next((a.get("diff") for a in proof.get("attempts") or [] if a.get("n") == n and a.get("diff")), None)


def write_index_and_ledger(out: Path, index: dict, usage: Usage, keep_earlier_rows: bool = False) -> None:
    """The index and the ledger; keep_earlier_rows (a --finding re-run) keeps the earlier runs' ledger rows before this
    run's (the totals are this run's)."""
    out.mkdir(parents=True, exist_ok=True)
    (out / INDEX_FILE).write_text(json.dumps(index, indent=1, ensure_ascii=False, sort_keys=True))
    ledger = usage.ledger_json()
    if keep_earlier_rows:
        earlier = (read_json(out / USAGE_FILE) or {}).get("rows") or []
        ledger = dict(ledger, rows=list(earlier) + list(ledger.get("rows") or []), earlier_rows=len(earlier))
    (out / USAGE_FILE).write_text(json.dumps(ledger, indent=1, sort_keys=True))


def read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def print_stage(stage: str, detail: dict) -> None:
    """Progress on the terminal: one short line per stage (no prompt text, no key)."""
    what = detail.get("finding") or detail.get("summary") or detail.get("status") or ""
    print(f"  · {stage:<10} {what}", flush=True)


def print_summary_table(index: dict) -> None:
    s = index["summary"]
    print(f"Fix Proof {index['repo']} @ {str(index['b_sha'])[:10]} ({index['model']}): {s['attempted']} attempted, "
          f"{s['verified']} verified, {s['rejected']} rejected, {s['not_attempted']} not attempted · "
          f"${index['usage']['usd']:.4f} · hash {index['hash']}")
    for r in index["proofs"]:
        usd = f"${r['usd']:.4f}" if r.get("usd") is not None else "–"
        name = str(r.get("file") or r.get("title") or r["id"]).rsplit("/", 1)[-1]
        print(f"  #{r.get('position') or '?':<3} {name:<42} {r.get('label') or r.get('verdict')}  {usd}")
    for r in index["not_attempted"]:
        print(f"  #{r.get('position') or '?':<3} {str(r.get('title') or r['id'])[:42]:<42} not attempted: {r.get('reason')}")
    print("Tests not run. Details: fix_proof.json, fix_proof/<id>/proof.json")
