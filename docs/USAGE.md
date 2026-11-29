# Aletheia: full manual

The technical reference behind the [README](../README.md). The CLI command is `repojudge`.

hackaTUM 2026, CHECK24 challenge "Visualise and judge a codebase".

Most tools list 500 warnings. **Counterproof shows a finding only after it survives an attack.**
- **3 witnesses:** the team's own rule (ArchUnit tests, docs, build manifests), a published design principle, and the change cost from history. A finding needs at least 2.
- **Falsification gates:** contract, lineage, counterfactual, cost, witnesses. Everything rejected goes to **Appeals**, with its reason.
- **Weight-free ranking:** Pareto tiers and SMAA, so certainty is honest ("top 5 in 66 of 100 weightings"), not a made-up 0–100 score.
- **Every cited `file:line` is verified at the analysed commit**, and the same input gives the same result hash.
- **We measure our own judge:** `repojudge selftest` plants known defects and harmless decoys and reports how many the judge catches.

## Code layout
Backend modules (in `backend/src/repojudge/`): `core`, `llm`, `integrations`, `analysis`, `judge`, `selftest`, `report`, `commands`, plus a thin `cli.py`. The UI bundle (HTML, CSS, JS) is in `frontend/`. Where new code goes and what each module may import: [docs/ARCHITECTURE.md](ARCHITECTURE.md). Judge details: [docs/JUDGE.md](JUDGE.md).

## Run it
Needs Python ≥ 3.12, [uv](https://docs.astral.sh/uv/) and git. The LLM is optional (see below).
```bash
uv sync
uv run pytest -q                                   # module-boundary check
git clone https://github.com/ls1intum/Artemis ~/hackatum-repos/artemis   # full history needed (no --depth)
uv run repojudge judge ~/hackatum-repos/artemis --a 2025-03-01 --b d8fc4519 --out out/artemis
open out/artemis/index.html                        # the report; the "Judge" tab opens first
```
- `--a` and `--b` take a SHA, a ref, or `YYYY-MM-DD` (the last commit before that date). A vs B is the bonus question: before vs after March 2025.
- Add `--no-gh` to skip GitHub (open PRs for "fix it while you're there").
  The open-PR list is frozen in `out/<repo>/github_cache.json` on the first run and reused (also with `--no-gh`), so
  re-runs into the same folder are identical. Delete that file to refresh it; a fresh folder with `--no-gh` ranks without PRs.

Each run writes these files to `out/<repo>/`:

| File | Contents |
|---|---|
| `index.html` | interactive report: map, Judge tab, drift |
| `judge.md` | written report: verdict, top 5, decisions, Appeals, token usage |
| `judge.json` | full result |
| `judge.sarif` | SARIF 2.1.0 for code-scanning tools |
| `llm_plan.json` | exact LLM prompts and their estimated cost |
| `llm_usage.json` | tokens and USD actually spent, one row per call |
| `fix_plan_plan.json` | exact AI-fix-plan prompts (top 5) and their estimated cost; written with or without a key |
| `guardrails/` | one ready-to-merge rule per top-ranked FIX finding, in the repo's own mechanism (ArchUnit test, pom.xml `<dependency>`, package.json / turbo boundaries), plus `guardrails.md` |

Other commands, all kept from repojudge:
- `analyze`: map and findings at one commit
- `robust`: two processes with different hash seeds, compared
- `drift`: snapshots over time
- `retro`: does the ranking predict later bug fixes?
- `selftest`: planted-defect benchmark of the judge

## External tools (optional, `--precision precise`)
```bash
scripts/install_tools.sh        # idempotent; installs into $REPOJUDGE_TOOLS_DIR (default ~/hackatum-tools), prints versions
uv run repojudge judge ~/hackatum-repos/artemis --a 2025-03-01 --b d8fc4519 --no-gh --precision precise --out out/artemis-precise
```
| Tool | Source (checksum) | Used for |
|---|---|---|
| DesigniteJava 1.1.2 | GitHub `tushartushar/DesigniteJava` @ `3321c56` + `scripts/patches/designitejava.patch` (JDT 3.40, TCC and foreign-data columns), built with Maven | design smells; exact Lanza–Marinescu God Class (WMC ≥ 47, TCC < 1/3, ATFD > 5) |
| RefactoringMiner 3.2.0 | GitHub release zip (sha256 published by GitHub, verified) | moved vs born: moves/renames behind "new" imports and renamed classes |
| ARCADE Core 1.2.0 | GitHub release `ARCADE_Core.jar` (no digest published; sha256 pinned) | ACDC components and dependency smells at A and B |
| archlint 0.17.1 | GitHub release binary for your OS (sha256 published, verified) | TS/JS architecture smells at B |

- Needs Java ≥ 17 (21 tested) and Maven (only to build DesigniteJava). Binaries are not committed.
- The user's repo is never checked out: trees are exported with `git archive` into `/tmp`; RefactoringMiner reads a `--shared --no-checkout` clone.
- Outputs are cached per (tool, commit) in `out/<repo>/tool_cache/`. Timeout per tool call: `REPOJUDGE_TOOL_TIMEOUT` (default 900 s). A missing or slow tool shows as "not installed" / "timed out" and the rest still runs.
- `judge.md` gets a table per tool (ran, findings, runtime, how many of the top 20 it agrees with); each finding lists the agreeing tools (`tool_agreement`, `tool_evidence`, the science witness' `agreeing_tools`).
- Fast mode (and `auto` on big repos) never runs them, so its result hash is unchanged. Precise mode may change the hash (tool agreement is evidence).

## LLM (optional: CHECK24 proxy or your own Anthropic key)
`cp .env.example .env` and set ONE key:
- `CHECK24_LLM_API_KEY`: the CHECK24 proxy (challenge budget). Default model `claude-haiku-5-5`.
- `ANTHROPIC_API_KEY`: your own key, straight to api.anthropic.com via the official `anthropic` SDK (provider `anthropic-direct`, billed to you). Default model `claude-opus-5-5`; `REPOJUDGE_LLM_MODEL=claude-sonnet-5-5` or `claude-haiku-5-5` is cheaper.
- Both set: the CHECK24 proxy wins (challenge budget). `REPOJUDGE_LLM_PROVIDER=anthropic-direct` forces your own key.

Quick setup with your own Anthropic key: create `.env` in the repo root (it is git-ignored, so the key is never committed; never paste a key into chats, issues or commits):
```bash
ANTHROPIC_API_KEY=<your key>
REPOJUDGE_LLM_MODEL=claude-opus-5-5     # optional: claude-sonnet-5-5 or claude-haiku-5-5
# REPOJUDGE_LLM_PROVIDER=anthropic-direct   # only needed if CHECK24_LLM_API_KEY is set too
```
Then run `judge` as usual; `llm_usage.json` and the Judge tab show the tokens and USD of that analysis.
Rough real cost per repo (top 5 findings × 3 samples, thinking included, cached so re-runs are free): about **$0.30 with claude-opus-5-5**, about **$0.01 with claude-haiku-5-5**. Use `--llm-dry-run` to see the exact prompts and estimate before spending anything.

How it works:
- The LLM writes one short paragraph per top-5 finding, and only for those (never the whole repo).
- It takes 3 samples per finding. A sample is kept only if every citation lies inside the evidence it was sent, and the model abstains if fewer than 2 samples are valid. Each sample is cached on disk by prompt hash, so a re-run makes no calls and gives the same report.
- Claude requests send no `temperature` (current Claude models reject it), `max_tokens=4096` (thinking tokens count toward it) and `effort: low`. A refusal (`stop_reason: refusal`) or a reply cut at `max_tokens` is an invalid sample, logged in `llm_usage.json` (e.g. `error: refused (cyber)`).
- anthropic-direct turns on server-side refusal fallbacks for `claude-opus-5-5` and `claude-sonnet-5-5` (beta `server-side-fallback-2026-07-01`, `fallbacks: "default"`: a declined request is retried on another model inside the same call). Haiku 5.5 has none. `REPOJUDGE_LLM_FALLBACKS=off` disables it.
- Prices: `prices.json` (CHECK24 list) or `prices_anthropic.json` (Anthropic first-party); the ledger records the provider and uses its prices.
- Without a key everything else runs, and `llm_plan.json` still shows the cost (plus the Anthropic-price estimate when anthropic-direct is active). On Artemis that is 15 calls, ≈ $0.005 with claude-haiku-5-5 or ≈ $0.09 with claude-sonnet-5-5 on the proxy, ≈ $0.18 with claude-opus-5-5 direct. Real cost is higher: thinking tokens are billed as output; `llm_usage.json` has the real numbers.
- A budget guard (`--llm-budget-usd`, default $2) stops calls once that amount is spent.

### AI fix plan (top 5, optional)
With a key, each Fix-first evidence card gets a collapsed **AI fix plan** box (also in `judge.md` and `judge.json`): the problem, 2-5 steps, affected files, risk/effort and the first safety test to write before refactoring. The plan itself has no code (patches come from `repojudge fix-proof`, below), and it never changes ranking, verdicts or the result hash.
- Input is a facts-only packet per finding (`judge/fix_plan.py`): measured facts, the tool's own what-if fix, the cited code lines, the file's methods and imports, and the PRs that caused it. Never the whole repo.
- Every answer is checked deterministically against that packet (`llm/fix_plan.py`): class/method/file names must appear in it (or be declared in `new_names` as a new class/file), numbers must come from the facts, citations must be lines that were shown, and at least one step must touch the finding's own file. A failing step is dropped with its reason; an ungrounded problem statement, an off-target plan or an out-of-range citation rejects the whole plan ("not shown").
- Replies are cached in `out/<repo>/.llm_cache/fix_plan/` (key: prompt + provider + model), so re-runs are free and identical. Calls go through the same ledger and budget as the LLM judge, after it.
- Without a key only `fix_plan_plan.json` is written (exact prompts + estimate). Measured on Artemis with the CHECK24 proxy and claude-haiku-5-5: 5 calls, **$0.0089** in total, all 5 plans pass the checks (2 of 5 at first: the checks were then tuned on this run, see the vault note); re-runs are served from the cache for $0.
- `--fix-plan-top N` changes how many top findings get a plan (default 5); `--no-fix-plan` turns it off.

### Fix Proof: an AI patch, checked by gates (optional)
`repojudge fix-proof <repo> --out DIR [--finding ID]... [--top 3] [--attempts 2] [--replay] [--selftest]` runs after `judge` (it reads `DIR/judge.json` and never writes it). For each chosen finding an LLM (default `claude-sonnet-5-5`, `--llm-model` to change; budget `--llm-budget-usd`, default $2) writes edits as JSON; the tool applies them to the judged commit in memory (never the repo's working tree) and checks the patch with gates:
- **L1 Structural:** G1 applies cleanly, G2 stays in scope, G3 the finding is gone on re-analysis, G4 nothing else got worse, G6 no tricks, G7 API and security unchanged (gate names as in `judge/fix_proof_types.py`).
- **L2 Source-level compile:** G5 no new compile errors (Eclipse JDT, before vs after). **L3 Project build:** G8 Gradle compile, only when a ready build environment exists. **L4 Tests:** G9 is never run; the report always says "Tests not run."
- A failed gate is fed back for one retry (`--attempts`). Verdicts: `VERIFIED · structural + source-level compile` (or `· structural` / `· structural + compiled`), `NOT VERIFIED · …`, `REJECTED at G<n> · …`, `NO ANSWER · …`.
- Output: `DIR/fix_proof.json` (index + hash over the proof hashes), `DIR/fix_proof/<id>/proof.json` (receipt), `patch.diff` (only for an accepted patch; apply with `git apply patch.diff` on the judged commit), `fix_proof_usage.json` (ledger), `fix_proof_plan.json` (prompts + estimate, written even without a key). Replies are cached in `DIR/.llm_cache/fix_patch/`.
- The report (`DIR/index.html`) is updated in place: each card with a proof gets a collapsed **Fix Proof** block (verdict chip, levels L1-L4, the gate receipt with evidence, predicted vs measured metric, the diff, copy/download for verified patches, rejected attempts, cost and "Not checked"). Opening it shows the diff beside the code. A proof made for another judge run is dropped from the report.
- `--replay` re-checks the stored edits with today's gates and makes no LLM call; `--selftest` also runs decoy patches that must be rejected by their named gate.
- Numbers (measured 2026-11-29, `claude-sonnet-5-5`, top 10 findings per repo, source `results/<repo>/fix_proof.json` and `fix_proof/<id>/proof.json`): Artemis 9 of 10 verified (8 with the Gradle build on JDK 25, 1 with `tsc`), Keycloak 8 of 10 (6 JDT compile, 2 rule-based `pom.xml` edits at $0), n8n 10 of 10 (`tsc`); 3 patches rejected (2 at G3, 1 at G4) and shown as rejected. Cost: $4.94 for the 30 findings (47 LLM calls, 1,293,136 tokens in, 235,745 out), 1,708 s in total. All 27 `patch.diff` files pass `git apply --check` on their judged commit. Self-test on Artemis: 6 of 6 decoy patches rejected by their named gate.

## Settings: Fix-first size and LLM model
- `repojudge judge <repo> --top N` (default 5): Fix first = the judge's greedy non-overlapping top N of its unchanged DEC-003 order (`--top 5` gives exactly the default run and result hash). `results.json` marks the cards `fix_first` 1..N, `report.md` `## Fix first` has N bullets, the report payload has `fix_n` = N; the Overview strip shows the first 5 rows plus "+N more" (opens Findings kept to Fix first).
- `--llm-model <id>` on `analyze` and `judge` overrides `REPOJUDGE_LLM_MODEL`; the provider stays from the environment.
- Optional `repojudge.toml` in the working directory (or `--config path`):
```toml
[judge]
top_n = 5
[llm]
model = "claude-haiku-5-5"
provider = "anthropic"      # anthropic | openai | anthropic-direct, as REPOJUDGE_LLM_PROVIDER
```
Precedence: CLI > environment (`.env` included; `REPOJUDGE_TOP_N`, `REPOJUDGE_LLM_MODEL`, `REPOJUDGE_LLM_PROVIDER`) > `repojudge.toml` > defaults (`backend/src/repojudge/core/config.py`).

## How each repo's intended architecture is found (no hand-written config)
| Repo | Declared modules | Team rules used as a witness |
|---|---|---|
| Artemis | `de.tum.cit.aet.artemis.<module>` + Angular app folders | ArchUnit module-access tests, docs (`rest-api.mdx`: controllers delegate to services) |
| Keycloak | Maven modules (`pom.xml`, deps inherited from parent poms) | declared module dependencies (`mvn dependency:analyze` semantics) |
| n8n | pnpm workspace packages | `turbo boundaries` (package.json) + the team's frozen `.boundaries-baseline.json` (known debt → Appeals) |

## AI-generated risk (bonus, lower bound)
`repojudge judge` also asks: are production source files touched by AI-marked commits after A worse off than comparable other files?
- **AI-marked:** commit trailers (`Co-authored-by` / `Assisted-by` / `Generated-by`) naming Claude, Copilot, Cursor, Codex, Gemini, Devin, …, lines starting with "Generated with <tool>" / 🤖, or AI author names. Copilot Autofix security commits are AI-marked and also reported apart. Bots (renovate, dependabot, `*[bot]`) are automation, not AI; unclear agents (n8n-cat-bot) are counted in neither group, even when they carry AI co-author trailers (that number is reported).
- **Measured:** monthly AI share of commits and of changed lines (lockfiles excluded), from the first day of A's month minus 12 months to B (baseline: that day up to A); the first commit adding AGENTS.md, CLAUDE.md, .cursorrules, .github/copilot-instructions.md or `.claude/`; and two outcomes per production source file (code the judge parses): judge findings born or worsened since A (once, on the finding's primary file), and fix commits within 90 days after the file's defining change (its first AI-marked change for AI-touched files, its first change otherwise; the defining commit itself never counts; files whose 90-day window does not fit before B are censored and counted).
- **Comparison:** AI-touched files vs other files of the same size decile, churn bucket and age (existed at A or new since A): adjusted lift with a seeded bootstrap 95% CI, events and n files per group. Bulk commits (> 60 files: renames, formatting, lint fixes) are left out of exposure, churn and rework for every class, and counted.
- **Thresholds:** fewer than 100 AI-marked commits after A, or fewer than 50 comparable AI-touched files → "too little signal", counts only. Fewer than 10 events in either group → no lift for that outcome.
- **Top findings:** for each top-5 card, whether AI-marked commits changed its primary file after A (file level, not line level).
- **Caveats:** lower bound (unmarked AI use is invisible); signal, not proof; AI may be used on newer or different features; a module about AI features is not code written by AI; autofix commits; the fix label is a keyword in the commit subject.
- **Where it shows:** `judge.json` key `ai_risk` (not part of the result hash), the `judge.md` section "Bonus: AI-generated risk (lower bound)", and the Judge tab. Git facts are cached gzip-compressed in `out/<repo>/ai_risk_cache.json.gz` (git-ignored). `selftest` skips it (`status: skipped`).
- **Fair comparison: same developer (twins)** (`judge/ai_twin.py`, key `ai_risk.twin`): each AI-marked commit after A vs an unmarked commit by the same developer, same area (nearest package folder + language), 0.5–2× the added source lines, within 90 days. Primary outcome: share of added lines reworked within 30 days (`git blame --reverse`); 95% CI resamples whole developers (2,000 resamples, seed 7). Verdict: *insufficient data* (< 100 pairs or smallest detectable gap > 10 pts), *difference* (CI excludes 0) or *no detectable difference* + upper bound. Pre-registered: the frozen script is in the vault (`06-Agents/runs/assets/ai-twin-prereg-2026-11-28-Soner/`), its Artemis out-of-sample output in `docs/reports/ai-twin-artemis-prereg.out`; `scripts/ai_twin_check_dev_run.py` re-runs the port with the frozen rules.
- **Heating up since A** (`judge/heating_files.py`, key `ai_risk.heating_files`): old production files whose changes per month at least doubled after A, and fast-changing new files; sampled 30-day rework, test co-change, AI-marked share, one action per row. Both blocks: 0 LLM tokens; rework cached in `out/<repo>/ai_twin_cache.json.gz` and `heating_files_cache.json.gz`.

- **Optional tools:** DesigniteJava, RefactoringMiner, ARCADE and archlint (`scripts/install_tools.sh`, then `--precision precise`).

Results per repo: see `results/`.
