"""Command line interface: parses arguments and dispatches each command to its use case in commands/.

usage: repojudge analyze <repo> [--rev REV] [--since DATE] [--out DIR] [--depth N] [--llm-top K] [--llm-model ID]
       repojudge robust  <repo> [--against HEAD~20] [--fix-first-only]  # 2 separate processes (different hash seeds):
                         # compares the top-10, and the Fix-first top 5 when DIR/judge.json judged the same commit
       repojudge retro   <repo> --at 2025-03-01 --horizon 6 [--out DIR]  # DIR/retro.json + retro.md
       repojudge drift   <repo> [--from 2023-03-01] [--to HEAD] [--snapshots 9] [--out DIR] [--depth N]  # DIR/drift.json
                         # (or --dates 2024-03-01,2025-03-01,HEAD); from/to = sha, ref or YYYY-MM-DD
       repojudge judge   <repo> --a 2025-03-01 --b HEAD [--precision fast|precise|auto] [--no-gh] [--out DIR]
                         [--llm-top 5] [--llm-dry-run] [--llm-budget-usd 2.0] [--appeals appeals.json]
                         [--show-authors] [--origin-top 20] [--no-osv] [--top 5] [--llm-model ID] [--fix-plan-top 5] [--no-fix-plan]
                         # Counterproof: 3 witnesses + gates + weight-free ranking + decisions; DIR/judge.{json,md,sarif}
       analyze / judge also read an optional repojudge.toml (working dir, or --config PATH): [judge] top_n, [llm] model,
                         provider; precedence CLI > environment > toml > defaults (core/config.py)
       repojudge drift-judge <repo> [--out DIR]  # one validated LLM judgment "better or worse after AI" on facts from
                         # DIR/judge.json + DIR/drift.json -> judge.json['drift_judgment'] (no judge re-run)
       repojudge bisect  <repo> --good A --bad B --test "<shell cmd>" [--step-timeout 600] [--szz DIR/szz.json]
                         # first bad commit by running the test (git bisect run) in a throwaway clone under /tmp
       repojudge fix-audit <repo> [--a 2025-03-01] [--b HEAD] [--out DIR]
                         # which commit removed each finding of A gone at B: real fix or cosmetic; DIR/<repo>/fix_audit.{json,md}
       repojudge fix-proof <repo> --out DIR [--finding ID]... [--top N] [--attempts 2] [--replay] [--selftest]
                         # an LLM patch per top finding, checked by gates (L1 structural, L2 JDT compile, L3 Gradle);
                         # [--llm-model ID] (default claude-sonnet-5-5) [--llm-budget-usd 2.0]; DIR/fix_proof.json +
                         # DIR/fix_proof/<id>/{proof.json,patch.diff}, receipt in DIR/index.html; never writes judge.json
       repojudge serve   <repo> --out DIR [--port 8780] [--warm 14360,14810] [--fix-proof] [--llm-budget-usd 2.0]
                         # Analyze live: local server (127.0.0.1) behind DIR/index.html; PR / commit X-ray on demand
       repojudge hub [--port 8781] [--workdir ~/.repojudge/hub] | hub --add-user NAME   # prototype (docs/HUB.md):
                         # log in, add git repos by URL, full pipeline per repo in the background, switch reports
       repojudge selftest <repo> --b HEAD [--seed 7] [--instances 1] [--out DIR]
                         # judge the judge: planted defects + decoys in a throwaway clone; DIR/selftest.{json,md}
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path


def main() -> None:
    ap = build_parser()
    a = ap.parse_args()
    if a.repo is None and a.cmd != "hub":
        ap.error(f"{a.cmd} needs <repo>")
    COMMANDS[a.cmd](a)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="repojudge")
    ap.add_argument("cmd", choices=list(COMMANDS))
    ap.add_argument("repo", nargs="?")
    ap.add_argument("--rev", default="HEAD")
    ap.add_argument("--since")
    ap.add_argument("--out", default="out")
    ap.add_argument("--depth", type=int)
    ap.add_argument("--llm-top", type=int, default=10)
    ap.add_argument("--top", type=int, default=None,
                    help="judge: Fix-first size = the judge's greedy non-overlapping top N (default 5; repojudge.toml [judge] top_n); "
                         "fix-proof: how many top findings get a patch when no --finding is given (default 3)")
    ap.add_argument("--llm-model", default=None,
                    help="analyze / judge / fix-proof: LLM model id (overrides REPOJUDGE_LLM_MODEL and repojudge.toml [llm] model; provider stays from env)")
    ap.add_argument("--config", default=None, help="analyze / judge: settings file (default: ./repojudge.toml if present)")
    ap.add_argument("--window-months", type=int, default=None,
                    help="analyze/drift: trailing git-history window in months (default 6, drift.WINDOW_MONTHS)")
    ap.add_argument("--against", help="robust only: also compare top-10 with this rev (e.g. HEAD~20)")
    ap.add_argument("--fix-first-only", action="store_true",
                    help="robust only: just run `judge` twice for <out>/judge.json's commit (Fix-first top 5 + hash)")
    ap.add_argument("--dates", help="drift only: comma list of YYYY-MM-DD and/or HEAD (instead of --from/--to/--snapshots)")
    ap.add_argument("--from", dest="frm", help="drift only: first snapshot (sha, ref or YYYY-MM-DD; default 2023-03-01)")
    ap.add_argument("--to", help="drift only: last snapshot (sha, ref or YYYY-MM-DD; default HEAD)")
    ap.add_argument("--snapshots", type=int, help="drift only: snapshots evenly spaced from..to (default 9, incl. 2025-03-01)")
    ap.add_argument("--at", help="retro only: snapshot = last commit before this date (YYYY-MM-DD)")
    ap.add_argument("--horizon", type=int, default=6, help="retro only: months of future bug fixes to predict")
    ap.add_argument("--worktree", help="retro only: path for the detached snapshot worktree")
    ap.add_argument("--a", default="2025-03-01", help="judge only: old commit (sha, ref or YYYY-MM-DD = last commit before)")
    ap.add_argument("--b", default="HEAD", help="judge / selftest: new commit (selftest plants on top of it)")
    ap.add_argument("--seed", type=int, default=7, help="selftest only: seed that picks the plant locations")
    ap.add_argument("--instances", type=int, default=1, help="selftest only: plants per operator")
    ap.add_argument("--precision", default="auto", choices=["fast", "precise", "auto"],
                    help="judge only: fast = built-in detectors; precise = + installed external tools; auto = precise if impact zone <= 500 files")
    ap.add_argument("--no-gh", action="store_true", help="judge only: no GitHub calls (open PRs, PR rationale)")
    ap.add_argument("--llm-dry-run", action="store_true",
                    help="judge only: build the exact LLM prompts + cost estimate (llm_plan.json), make no calls")
    ap.add_argument("--llm-budget-usd", type=float, default=2.0, help="judge / fix-proof: stop LLM calls once this much is spent")
    ap.add_argument("--show-authors", action="store_true",
                    help="judge only: add the commit author next to each 'caused by' PR (off by default: findings name changes, not people)")
    ap.add_argument("--origin-top", type=int, default=20, help="judge only: how many ranked findings get a 'caused by PR' line")
    ap.add_argument("--fix-plan-top", type=int, default=5, help="judge only: how many top findings get an AI fix plan (needs an LLM key)")
    ap.add_argument("--no-fix-plan", action="store_true", help="judge only: no AI fix plans (also no fix_plan_plan.json)")
    ap.add_argument("--no-osv", action="store_true",
                    help="judge only: no OSV.dev lookup (known vulnerabilities); cached answers in <out>/osv_cache.json are still used")
    ap.add_argument("--appeals", help="judge only: appeals.json of user appeals (default: <out>/appeals.json if it exists)")
    ap.add_argument("--finding", action="append", default=None,
                    help="fix-proof only: finding id from judge.json (e.g. file:0dc58104); repeat for several")
    ap.add_argument("--attempts", type=int, default=3, help="fix-proof only: LLM attempts per finding (a retry gets the failed gate or the reply problem)")
    ap.add_argument("--replay", action="store_true",
                    help="fix-proof only: no LLM; re-check the edits stored in DIR/fix_proof/<id>/proof.json against today's gates")
    ap.add_argument("--selftest", action="store_true",
                    help="fix-proof only: also run the decoy patches (each must be rejected by its named gate)")
    ap.add_argument("--port", type=int, default=None, help="serve / hub: port on 127.0.0.1 (serve 8780, hub 8781)")
    ap.add_argument("--workdir", default="~/.repojudge/hub", help="hub only: registry, clones, reports, accounts")
    ap.add_argument("--add-user", help="hub only: store an account (asks the password in the terminal), then exit")
    ap.add_argument("--warm", help="serve only: comma list of PRs / shas to analyze at start (e.g. 14360,14810)")
    ap.add_argument("--fix-proof", action="store_true", help="serve only: Generate patch button (Fix Proof: LLM patch + gates; budget --llm-budget-usd)")
    ap.add_argument("--good", help="bisect only: a commit where the test passes")
    ap.add_argument("--bad", help="bisect only: a commit where the test fails")
    ap.add_argument("--test", help="bisect only: shell command; exit 0 = good, 125 = skip, other = bad")
    ap.add_argument("--step-timeout", type=float, default=600, help="bisect only: seconds per test run (timeout = skip)")
    ap.add_argument("--szz", help="bisect only: szz.json from a judge run, to check whether SZZ suspected the commit")
    return ap


def run_analyze_and_print_top10(a: argparse.Namespace) -> None:
    from repojudge.commands.analyze import apply_run_settings, run
    apply_run_settings(a)
    r = run(a.repo, a.rev, a.since, a.out, a.depth, a.llm_top, window_months=a.window_months)
    for i, f in enumerate(r["findings"][:10], 1):
        e = f["evidence"][0]
        print(f"{i:>2}. [{f['score']:.3f}] {f['title']}  ->  {e['file']}:{e['start']}-{e['end']}")


def run_robust_and_print_json(a: argparse.Namespace) -> None:
    from repojudge.commands.robust import run_robust
    print(json.dumps(run_robust(a.repo, a.rev, a.against, a.out, a.since, a.depth, a.window_months,
                                fix_first_only=a.fix_first_only)))


def run_drift_and_print_changes(a: argparse.Namespace) -> None:
    from repojudge.commands.drift import parse_dates, run_drift_and_record_seconds
    d = run_drift_and_record_seconds(a.repo, parse_dates(a.dates), a.out, a.depth, a.window_months, a.frm, a.to,
                                     a.snapshots)
    for c in d["changes"]:
        print(f"{c['from']} -> {c['to']} [{c['kind']}]: {c['summary']}")


def run_retro_and_print_report(a: argparse.Namespace) -> None:
    from repojudge.commands.retro import run_retro
    run_retro(a.repo, a.at or "2025-03-01", a.horizon, a.out, a.worktree)
    print(Path(a.out, "retro.md").read_text())


def run_judge_and_print_top(a: argparse.Namespace) -> None:
    from repojudge.commands.judge import run_judge_command
    run_judge_command(a)


def run_selftest_and_print_report(a: argparse.Namespace) -> None:
    from repojudge.commands.selftest import run_selftest
    run_selftest(a.repo, a.b, a.seed, a.out, a.instances)
    print(Path(a.out, "selftest.md").read_text())


def run_fix_audit_and_print_summary(a: argparse.Namespace) -> None:
    from repojudge.commands.fix_audit import run_fix_audit_and_print_summary as run
    run(a)


def run_fixproof_and_print_receipts(a: argparse.Namespace) -> None:
    from repojudge.commands.fixproof import run_fixproof_command
    run_fixproof_command(a)


def run_serve_until_stopped(a: argparse.Namespace) -> None:
    from repojudge.commands.serve import run_serve_command
    a.port = a.port or 8780
    run_serve_command(a)


def run_hub_until_stopped(a: argparse.Namespace) -> None:
    from repojudge.commands.hub import run_hub
    run_hub(a)


def run_drift_judge_and_print(a: argparse.Namespace) -> None:
    from repojudge.commands.drift_judge import run_drift_judge
    r = run_drift_judge(a.out)
    print(f"drift judgment [{r['status']}]: {r.get('text') or r.get('reason')}")


def run_bisect_and_print_first_bad(a: argparse.Namespace) -> None:
    from repojudge.commands.bisect import run_bisect_and_print
    if not (a.good and a.bad and a.test):
        build_parser().error("bisect needs --good, --bad and --test")
    run_bisect_and_print(a.repo, a.good, a.bad, a.test, a.step_timeout, a.szz)


COMMANDS = {  # order = order in `repojudge --help`
    "analyze": run_analyze_and_print_top10,
    "robust": run_robust_and_print_json,
    "drift": run_drift_and_print_changes,
    "retro": run_retro_and_print_report,
    "judge": run_judge_and_print_top,
    "drift-judge": run_drift_judge_and_print,
    "selftest": run_selftest_and_print_report,
    "bisect": run_bisect_and_print_first_bad,
    "fix-audit": run_fix_audit_and_print_summary,
    "fix-proof": run_fixproof_and_print_receipts,
    "serve": run_serve_until_stopped,
    "hub": run_hub_until_stopped,
}
