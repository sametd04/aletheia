<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/aletheia-dark.png">
  <img alt="Aletheia: what your PRs didn't say" src="docs/assets/aletheia-light.png" width="640">
</picture>

### Your codebase changed by 3,202 commits. Did it get better?

**Aletheia turns any large codebase into a clickable map and a ranked list of what to fix first.<br>
Every finding is backed by evidence and exact code lines. The AI explains the facts; it never invents them.**

[Quick start](#-quick-start) · [See it](#-see-it) · [How it works](#-how-it-works) · [Full manual](docs/USAGE.md)

<br>

<img src="docs/assets/ui-overview.png" alt="Aletheia on Artemis: the Fix-first list, the module map with rule breaks, and nine snapshots of history" width="900">

</div>

---

## 🔍 One promise, one line

Artemis pull request **#13739**, merged and reviewed, says it plainly:

> *"…the `programming` module cannot depend on `jenkins`…"*

Line 4 of the very file it edited imports `jenkins`. At the merge, and still 793 commits later.

Nobody noticed. **Aletheia did, in one run.**

<p align="center"><img src="docs/assets/02-crossed.png" alt="PR #13739 states a boundary; line 4 of the file it edited still crosses it" width="860"></p>

---

## ⚡ Why now

AI writes the code now. Nobody checks its story.

- **41.5 %** of all lines changed in n8n since March 2025 came with an AI co-author. The year before: 0.
- Every PR gets reviewed on its own. **Nobody checks whether the decisions they add up to still hold.**
- A linter hands you 1,456 warnings. Nobody reads 1,456 warnings.

<p align="center"><img src="docs/assets/01-problem.png" alt="41.5% of changed lines in n8n carry an AI co-author since March 2025" width="860"></p>

---

## 🎯 Two points in history, three answers

Give it a repository and two points in its history (a date, a commit or a branch). Each answer can be clicked down to the code.

| | Artemis, March 2025 → November 2026 (1.9 M lines) |
|---|---|
| **How did it change?** | **201 → 1** imports breaking the team's own module rules. But the largest tangle grew from 6 to 11 modules, so the verdict is an honest **mixed**. |
| **What deserves attention?** | **1,456 → 5.** Raw signals ranked down to 5 Fix-first cards. Each of the 338 rejected ones keeps its reason. |
| **Where is the proof?** | **3,551 / 3,551** cited lines re-checked at today's commit. Nothing is guessed. |

<p align="center"><img src="docs/assets/04-answer.png" alt="Aletheia's three answers on Artemis" width="860"></p>

---

## 👀 See it

The report is **one HTML file**. Open it, click any card, and you land on the exact lines.

### Fix first: the evidence behind one card

Facts from static analysis, one LLM judgment whose every citation is checked, and the code next to it. **Witnesses**, **Caused by** and **Security** fold open in place.

<p align="center"><img src="docs/assets/ui-evidence.png" alt="Evidence card: five facts, the checked LLM judgment, the three witnesses opened, and the cited constructor lines" width="900"></p>

### Every finding, filterable

All findings under one count. Filter by kind, level and witnesses, read the code on the right, and press `m` to see it on the map.

<p align="center"><img src="docs/assets/ui-findings.png" alt="Findings tab: the ranked list with FIX and DECISION NEEDED labels, and the code of the selected finding" width="900"></p>

### Before and after AI

The module network in March 2025 next to today's. New links, links that grew 2× and rule breaks are drawn. **All measurements** opens the full table.

<p align="center"><img src="docs/assets/ui-before-after.png" alt="Before/after AI tab: the Artemis module network in March 2025 and today, with new and grown links highlighted" width="900"></p>

### Three real repositories

Tried on three busy open-source projects since March 2025:

| Repo | Lines | Verdict | Signals → Fix first | Cheaper than pasting the whole repo |
|---|---|---|---|---|
| **Artemis** (TUM's learning platform) | 1.9 M | **mixed**: rule breaks 201 → 1, but one tangle grew from 6 to 11 modules | 1,456 → 5 | ≈ 590× |
| **Keycloak** (identity server) | 1.5 M | **worse**: undeclared library imports 615 → 1,117 | 783 → 5 | ≈ 701× |
| **n8n** (workflow automation) | 5.8 M | **mixed**: 5 decisions for the team, 0 easy fixes | 3,968 → 5 | ≈ 2,489× |

<p align="center"><img src="docs/assets/ui-n8n.png" alt="Aletheia on n8n: the TypeScript monorepo as a module map with layer rule breaks" width="900"></p>

---

## ✨ What's inside

| Feature | What it does for you |
|---|---|
| 🥇 **Fix first** | 5 problems, not 500. Each card says *fix it* or *the team must decide*, and gives the effort. |
| 🧾 **3 witnesses** | A finding needs at least 2 of 3: the team's own rule (ArchUnit tests, docs, build files), a published design principle, and the change cost from git history. |
| 🗣️ **Said vs. Did** | Reads the PR descriptions, finds the promises about the architecture, and lets **git**, not an AI, decide if the code kept them. |
| 🔗 **Caused by PR** | Every finding names the pull request that made it worse, one click to GitHub. |
| 🛠️ **AI fix plan, fact-checked** | A step-by-step plan for each top problem. Every class, number and line in it is checked against the code, and anything it can't back up is thrown out. |
| 🧪 **Fix Proof: AI patches with a receipt** | The AI writes the actual patch; our checks decide if you see it as a fix: it applies cleanly, the problem is really gone on re-analysis, nothing else got worse, it still compiles, the API and security annotations are unchanged. 27 of 30 top findings verified on Artemis, Keycloak and n8n for $4.94; the 3 failed patches are shown as rejected. Every patch says "Tests not run." |
| 🔐 **Security** | Known-vulnerable libraries then and now (Artemis: 213 → 52), where they are used, which PR brought them in, and whether they are exploited in the wild (CISA KEV, EPSS). |
| ⚖️ **Fair AI check** | Compares each AI-assisted commit with a similar commit by the **same developer**. Says "not enough data" when that is the truth. |
| 🗺️ **Module map** | The largest modules, the import lines between them, and every rule break, with nine snapshots of history and a replay. |
| 🏠 **Hub** | A local, password-protected page: sign in, paste any git URL, and the full analysis runs with live progress. |

---

## 💸 AI only where code can't decide

- The rule engine does the heavy lifting. The AI only sees the **top 5** findings and their cited lines, never your whole repo.
- Judging all of Artemis cost **\$0.032** in AI tokens, measured.
- That is about **590× cheaper** than pasting the whole repo into the same model.
- You see the price **before** any call, and a budget cap stops spending.
- **Run twice, same result** (Jaccard 1.0). Every number can be re-checked.

---

## 🚀 Quick start

Needs Python 3.12+, [uv](https://docs.astral.sh/uv/) and git. The command is still called `repojudge`.

```bash
uv sync
uv run repojudge judge /path/to/your/repo --a 2025-03-01 --b HEAD --out out/myrepo
open out/myrepo/index.html
```

- `--a` and `--b` are the two points in history: a date, a commit or a branch.
- **AI is optional.** Put one key in a `.env` file (`ANTHROPIC_API_KEY=...` or `CHECK24_LLM_API_KEY=...`). Without a key everything else still runs, and the report shows what the AI *would* cost.
- **Analyze live.** `uv run repojudge serve /path/to/your/repo --out out/myrepo` serves the report; type any PR number or commit in it and get its X-ray (call graph, PMD, Semgrep team rules) with live progress.

Reproduce the Artemis run from the pitch:

```bash
git clone https://github.com/ls1intum/Artemis ~/hackatum-repos/artemis
uv run repojudge judge ~/hackatum-repos/artemis --a 2025-03-01 --b d8fc4519 --out out/artemis
```

### Hub: analyze any repository from the browser

<p align="center"><img src="docs/assets/ui-hub-login.png" alt="The hub's sign-in page" width="640"></p>

```bash
uv run repojudge hub --add-user NAME   # once: asks for the password in the terminal
uv run repojudge hub                   # then open http://127.0.0.1:8781/ and sign in
```

Add a repository by HTTPS or SSH URL. The hub runs `analyze`, `drift`, `judge` and `drift-judge` in the background with live progress, and the app name in the header switches between finished reports. It binds to `127.0.0.1` only and uses your normal git / ssh setup. Details: [docs/HUB.md](docs/HUB.md).

---

## 🧭 How it works

1. **Parse.** tree-sitter reads Java, TypeScript and more into a module graph, with TypeScript imports resolved like the compiler resolves them (workspaces, `tsconfig` paths, barrels).
2. **Measure.** networkx finds cycles and tangles, lizard measures complexity, and git history adds co-change and churn. Optional precise tools: DesigniteJava, RefactoringMiner, ARCADE, archlint (`scripts/install_tools.sh`).
3. **Witness.** Each signal is checked against the team's own rules, a published principle and the history. Fewer than 2 witnesses means rejected, with the reason kept.
4. **Rank.** Findings are ranked down to 5 non-overlapping Fix-first cards.
5. **Explain.** Only those 5 go to the LLM, and every line, class and number it cites is checked before it is shown.
6. **Report.** One self-contained HTML file plus `judge.json`, `judge.md` and SARIF.

Where each part of the code lives and what it may import: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). Every command, option and output file: [docs/USAGE.md](docs/USAGE.md). Judge details: [docs/JUDGE.md](docs/JUDGE.md).

### Develop

```bash
uv run pytest -q                                      # module-boundary check (backend/tests/test_architecture.py)
uv run python scripts/rehtml.py artemis keycloak n8n  # re-render the reports in out/ after a frontend change
uv run python scripts/gen_tokens.py                   # after editing frontend/tokens.css
```

---

<div align="center">

<img src="docs/assets/aletheia-mark.svg" alt="Aletheia logo" width="56">

**Aletheia** · ἀλήθεια · Greek for *truth*, literally "no longer hidden"

Built at **hackaTUM 2026** for the CHECK24 challenge *"Visualise and judge a codebase"*<br>
by **Fazli Soner Kiraz, Ziya Sadigli, and Samet Degirmenci** · [MIT License](LICENSE)

</div>
