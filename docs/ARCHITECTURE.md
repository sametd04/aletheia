# Code structure (rule for humans and agents)

Vault rule: DEC-004 (`03-Decisions/DEC-004 code-module-structure.md` on `main`).
Enforced by `backend/tests/test_architecture.py`; it fails when a file sits outside a module, a module imports one it
may not, `cli.py` imports anything but `commands`, or a UI file sits on the wrong side.

## Layers

```
repo root
├── backend/src/repojudge/      Python package (installed by `uv sync`)
├── backend/tests/              pytest: test_architecture.py (module boundaries)
├── frontend/                   UI bundle: template.html, style.css, js/, js/judge/, vendor/
└── docs/ scripts/ results/ orchestration/

  cli.py                        interface: argparse + dispatch
    │
    ▼
  commands/                     application: one use case per file
    │
    ▼
  report/  selftest/  judge/  analysis/      presentation and domain
    │
    ▼
  integrations/  llm/  core/                 outside world, LLM, reading one commit
```

Arrows point down only: a layer imports the layers below it, never above. Nothing imports `commands` except `cli.py`.
`report/render.py` reads the UI bundle from `frontend_dir()`: `$REPOJUDGE_FRONTEND_DIR` if set, else `<repo root>/frontend`.

## Modules (`backend/src/repojudge/`)

| Module | What lives here | May import | Main contact |
|---|---|---|---|
| `core/` | read one commit: files, parse, import resolution, module model, git history, team rules, git env | nothing | Samet |
| `llm/` | every LLM call: proxy client, per-finding judge, token/cost ledger, `prices.json` | nothing | Soner |
| `integrations/` | outside-world adapters: GitHub via `gh` (`github.py`), optional external analysis tools (`external_tools.py`), Java call graph on JDT (`callgraph.py`, extractor `scripts/callgraph/CallGraph.java`) | core | Soner |
| `analysis/` | single-commit findings, scores, drift over time | core, llm | Samet |
| `judge/` | Counterproof domain: snapshots, witnesses, gates, ranking, decisions, guardrails, antipatterns, DSM, Fix-first cards in results.json (`fix_first.py`) | core, llm, analysis, integrations | Soner |
| `selftest/` | judge the judge: plant defects + decoys (`mutate.py`) | core, judge | Soner |
| `report/` | presentation: `report.md` + `index.html` (`render.py`), `judge.md` / `judge.sarif` (`judge_report.py`), Judge tab payload (`judge_view.py`), Fix Proof payload + in-place re-embed into `index.html` (`fix_proof_view.py`) | core, analysis, judge | Samet (`render.py`), Soner (`judge_*.py`) |
| `commands/` | one use case per file: `analyze`, `drift`, `drift_judge`, `retro`, `robust`, `judge`, `selftest`, `serve` (Analyze live server), `fixproof` (`repojudge fix-proof`: AI patch per finding, checked by gates) | everything | owner of the command |
| `cli.py` | argument parsing + dispatch to `commands/` (+ printing the short summary) | commands | anyone (keep it thin) |
| `frontend/` (repo root) | `template.html`, `tokens.css` (design tokens, inlined before `style.css` with `fonts/` as a data URI; `js/tokens.js` is generated from it), `style.css`, `js/` (shell + views), `js/judge/` (Judge tab; `fix_proof.js` = Fix Proof block on the evidence card), `vendor/`, `tests/` (pytest smoke tests of the bundle) | (JS, concatenated by `report/render.py` `APP_FILES`) | Samet (`js/`), Soner (`js/judge/`) |

## Rules

1. **New code goes into the module that owns the concern.** No new `.py` directly in `backend/src/repojudge/` (only `cli.py`, `__init__.py`, `__main__.py`). Domain logic in its module; wiring and orchestration in `commands/`; files, HTML and SARIF output in `report/`; anything that talks to GitHub or runs an external tool in `integrations/`.
2. **New module = new folder** with an `__init__.py` whose docstring says what it does and what it may import; add it to `ALLOWED` in `backend/tests/test_architecture.py` and to the table above in the same commit.
3. **Absolute imports only:** `from repojudge.core.parse import parse_repo`, never `from ..parse import`.
4. **Import only public names across modules** (no leading `_`). Existing exceptions (`_gitdate`, `_rename_source`, ...) get a public name when someone touches them.
5. **One test:** `backend/tests/test_architecture.py` checks the module boundaries above.
6. **Frontend:** UI files (`.html`, `.css`, `.js`) live only in `frontend/`, Python only in `backend/` (plus `scripts/`). One JS file per view; Judge-only code in `frontend/js/judge/`. A new JS file must be added to `APP_FILES` in `report/render.py`. After editing `tokens.css`, regenerate `js/tokens.js` with `uv run python scripts/gen_tokens.py`.
7. **One function = one job** (see the global method-decomposition rule): the top-level function reads like pseudocode; helpers are named for everything they do.
8. **Move, don't rewrite:** when restructuring, move whole files with `git mv` in a commit of their own so open branches still merge. Split a big file only in its own commit.
9. **Done = `uv run pytest` passes** and the re-rendered report works in the browser.

## Merging a branch made before this layout

```bash
git -c merge.directoryRenames=true merge stable/main
```

Git follows the moved files and folders (`directoryRenames` also moves files your branch *added* in an old folder,
e.g. a new `src/repojudge/judge/x.py` lands in `backend/src/repojudge/judge/x.py`). Then check where each new file
belongs (rule 1), fix import lines with the table below, run `uv sync` once (the package now lives in `backend/src`),
and run `uv run pytest`.

| Old: flat layout (before DEC-004) | Old: DEC-004 layout | Now |
|---|---|---|
| `src/repojudge/{parse,resolve,model,history,rules}.py` | `src/repojudge/core/…` | `backend/src/repojudge/core/…` |
| `src/repojudge/__init__.py` `_pin_git_config()` | `src/repojudge/core/git_env.py` | `backend/src/repojudge/core/git_env.py` `pin_git_config()` |
| `src/repojudge/{analyze,drift}.py` | `src/repojudge/analysis/…` | `backend/src/repojudge/analysis/…` |
| `src/repojudge/llm.py` | `src/repojudge/llm/finding_judge.py` | `backend/src/repojudge/llm/finding_judge.py` (`from repojudge.llm import finding_judge as llm`) |
| `src/repojudge/judge/{llm_client,usage}.py`, `judge/prices.json` | `src/repojudge/llm/{client,usage}.py`, `llm/prices.json` | `backend/src/repojudge/llm/…` |
| `src/repojudge/report.py` | `src/repojudge/report/render.py` | `backend/src/repojudge/report/render.py` (`FRONTEND` constant -> `frontend_dir()`) |
| `src/repojudge/judge/report.py` | `src/repojudge/judge/report.py` | `backend/src/repojudge/report/judge_report.py` (`repojudge.report.judge_report`) |
| `src/repojudge/judge/view.py` | `src/repojudge/judge/view.py` | `backend/src/repojudge/report/judge_view.py` (`repojudge.report.judge_view`) |
| `src/repojudge/judge/run.py` | `src/repojudge/judge/run.py` + `src/repojudge/commands/judge.py` (`run_judge_command`) | `backend/src/repojudge/commands/judge.py`, both in one file (`from repojudge.commands import judge as run`) |
| `src/repojudge/judge/selftest.py` | `src/repojudge/selftest/run.py` | `backend/src/repojudge/commands/selftest.py` (`repojudge.commands.selftest`) |
| `src/repojudge/judge/mutate.py` | `src/repojudge/selftest/mutate.py` | `backend/src/repojudge/selftest/mutate.py` |
| `src/repojudge/judge/github.py` | `src/repojudge/judge/github.py` | `backend/src/repojudge/integrations/github.py` (`repojudge.integrations.github`) |
| `src/repojudge/judge/tools.py` | `src/repojudge/judge/tools.py` | `backend/src/repojudge/integrations/external_tools.py` (`from repojudge.integrations import external_tools as tools`) |
| `src/repojudge/judge/<other>.py` | `src/repojudge/judge/<other>.py` | `backend/src/repojudge/judge/<other>.py` |
| `src/repojudge/retro.py` | `src/repojudge/commands/retro.py` | `backend/src/repojudge/commands/retro.py` |
| `src/repojudge/__init__.py` `run()` / `_record()` | `src/repojudge/commands/analyze.py` | `backend/src/repojudge/commands/analyze.py` `run()` / `record_run_info()` |
| `src/repojudge/__init__.py` `main()` | `src/repojudge/cli.py` | `backend/src/repojudge/cli.py` (dispatch only) |
| `main()` inline `robust` branch | `cli.py` inline `robust` branch | `backend/src/repojudge/commands/robust.py` `run_robust()` |
| `main()` inline `drift` branch | `cli.py` inline `drift` branch | `backend/src/repojudge/commands/drift.py` `run_drift_and_record_seconds()` |
| `src/repojudge/static/{template.html,style.css}` | `src/repojudge/frontend/…` | `frontend/…` |
| `src/repojudge/static/<x>.js` (shell) | `src/repojudge/frontend/js/<x>.js` | `frontend/js/<x>.js` |
| `src/repojudge/static/{judge,guardrails,delta_dsm,rules_on_a,selftest}.js` | `src/repojudge/frontend/js/judge/…` | `frontend/js/judge/…` |
| `src/repojudge/static/cytoscape.min.js` | `src/repojudge/frontend/vendor/cytoscape.min.js` | `frontend/vendor/cytoscape.min.js` |
| `tests/test_<x>.py` | `tests/<module>/test_<x>.py` | `backend/tests/<module>/test_<x>.py` |
| `tests/test_judge_view.py` | `tests/judge/test_judge_view.py` | `backend/tests/report/test_judge_view.py` |
| `tests/test_selftest.py` | `tests/selftest/test_selftest.py` | `backend/tests/commands/test_selftest.py` |
| `tests/test_judge.py` `test_merge_per_file_*` | `tests/judge/test_judge.py` `test_merge_per_file_*` | `backend/tests/commands/test_judge_command.py` |
| `tests/test_architecture.py` | `tests/test_architecture.py` | `backend/tests/test_architecture.py` |
| `JUDGE.md` | `docs/JUDGE.md` | `docs/JUDGE.md` |
| cited `src/repojudge/<file>.py:<line>` (How-this-works page) | same | `backend/src/repojudge/<file>.py:<line>` |
