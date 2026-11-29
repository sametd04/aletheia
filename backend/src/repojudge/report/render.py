"""Stage 4 + 7 - Visualize and explain: results.json, report.md, self-contained index.html.

index.html = frontend/template.html + frontend/js/app.js + vendored cytoscape + one JSON payload.
Everything shown is derived deterministically from `result` (+ optional drift.json);
layout positions are computed here, so the same commit gives the same picture.
"""
from __future__ import annotations

import base64
import gzip
import json
import os
import posixpath
import re
from collections import Counter, defaultdict
from html import escape as _esc
from pathlib import Path
from urllib.parse import quote

from repojudge.analysis.analyze import ROLE_WEIGHT
from repojudge.report.fix_proof_view import load_fix_proof_view
from repojudge.report.judge_fix_audit_view import load_fix_audit_view
from repojudge.report.metro import CANVAS_H, CANVAS_W, grid_shape, max_label_chars, metro_layout, wrap_label

PKG_DIR = Path(__file__).resolve().parents[1]   # backend/src/repojudge
PKG_REL = "backend/src/repojudge"               # PKG_DIR relative to the repo root, as cited on the How-this-works page
FRONTEND_ENV = "REPOJUDGE_FRONTEND_DIR"
APP_FILES = ("js/tokens.js", "js/app.js", "js/graph.js", "js/detail.js", "js/drift.js",
             "js/judge/guardrails.js", "js/judge/whatif.js", "js/judge/appeals.js", "js/judge/module_passport.js", "js/judge/judge.js", "js/judge/demo_hero.js", "js/judge/delta_dsm.js", "js/judge/rules_on_a.js", "js/judge/selftest.js",
             "js/judge/ai_risk.js", "js/judge/origin.js",
             "js/judge/security.js", "js/judge/said_vs_did.js", "js/judge/fix_plan.js", "js/judge/fix_proof.js", "js/judge/fix_proof_live.js", "js/judge/arch_flow.js", "js/judge/fix_audit.js", "js/judge/pr_xray.js", "js/judge/xray_live.js",
             "js/metro.js", "js/metro_motion.js", "js/findings.js", "js/shell.js", "js/history.js")  # plain JS, concatenated in order (no build step)
SNIPPET_MAX = 40              # a whole-file citation is shown as its first SNIPPET_MAX lines (and the HTML panel's cap)
CODE_CONTEXT = 3              # lines shown around cited lines in the HTML code panel
CODE_BUDGET = 900_000         # bytes of embedded source in index.html (rank order until full)
EVIDENCE_CAP = 8              # evidence items per finding embedded in the HTML (top FULL_TOP findings)
FULL_TOP = 200                # beyond this rank: 2 evidence items; the rest stays in results.json

LAYERS = [  # order = drawing order top -> bottom
    ("web", "Webapp", "#3b6fd4"),
    ("mobile", "Mobile", "#7b5cc9"),
    ("shared", "Shared", "#c98a14"),
    ("backend", "Server", "#2f8a5f"),
    ("tooling", "Tooling & docs", "#8a8f98"),
    ("test", "Test", "#9a7f6b"),
]
TEST_PARTS = {"test", "tests", "__tests__", "e2e", "spec", "specs", "cypress", "playwright", "testing", "testserver"}
# test code under another name: test-framework, backend-test-utils, testsuite, integration-tests, foo_test
TEST_PART_RE = re.compile(r"^(tests?|testing)[-_.]|[-_.](tests?|testing)$|test[-_]?(utils?|suite|framework|kit|helpers?)")
TOOL_PARTS = {".github", ".circleci", ".gitlab", "docs", "doc", "documentation", "scripts", "supporting_scripts",
              "tools", "tooling", "gradle", "build", "ci", "bin", "examples", "example", "benchmarks", "benchmark",
              "skills", "config", "resources", "(root)", "assets", "static", "docker", "devcontainer"}
# lint, format and test-runner set-ups shipped as packages (eslint-config, stylelint-config, vitest-config, ...)
TOOL_PART_RE = re.compile(r"^(eslint|stylelint|oxlint|prettier|vitest|jest|biome|tsconfig)([-_.]|$)")
WEB_PARTS = {"webapp", "frontend", "web", "client", "ui", "www", "javascript"}
MOBILE_PARTS = {"android", "ios", "mobile"}
SHARED_PARTS = {"shared", "shared-ui", "common", "commons", "util", "utils", "lib", "libs"}
WEB_LANGS = {"typescript", "tsx", "javascript"}
LANG_TAG = {"java": "java", "python": "py", "typescript": "web", "tsx": "web", "javascript": "web"}


class Snippets(dict):
    """dict of 'file:start:end' (snippet_key) -> numbered text (LLM packets) that also keeps the blobs for the HTML
    code panel."""
    blobs: dict | None = None


def snippets_for(findings: list[dict], blobs: dict[str, bytes]) -> dict:
    """Numbered code per cited range. The WHOLE cited range is sent (an 86-line method is 86 lines, not the first 40),
    so the LLM can cite any line of the evidence and finding_judge.cited_ok accepts it; only a whole-file citation
    (line 1 to the last line, e.g. large_file) stands for the file and is cut to its first SNIPPET_MAX lines."""
    out = Snippets()
    out.blobs = blobs
    for f in findings:
        for e in f["evidence"]:
            key = snippet_key(e)
            if key in out or e["file"] not in blobs:
                continue
            lines = split_source_lines(blobs[e["file"]])
            first, last = snippet_window(e, len(lines))
            out[key] = "\n".join(f"{i:>5}  {lines[i - 1]}" for i in range(first, last + 1))
    return out


def snippet_key(e: dict) -> str:
    """'file:start:end'. llm/finding_judge.packet looks snippets up by the same key (it may not import report).
    file:start alone collides: an import line and a method, or two ranges of different length, share a start."""
    return f'{e["file"]}:{e["start"]}:{e["end"]}'


def snippet_window(e: dict, n_lines: int) -> tuple[int, int]:
    """First and last line of the snippet: the cited range itself (clipped to the file); a whole-file citation is cut
    to its first SNIPPET_MAX lines."""
    start, end = max(1, int(e["start"])), min(n_lines, int(e["end"]))
    if start == 1 and end >= n_lines:
        return 1, min(n_lines, SNIPPET_MAX)
    return start, end


def split_source_lines(blob: bytes) -> list[str]:
    """Split on '\\n' only, like the parser, git, GitHub and judge/evidence.py (str.splitlines also breaks on form
    feed, \\x85 and \\u2028, which shifts every later line number against the citation). A trailing newline ends the
    last line; it does not start a phantom empty one (same count as core.parse's loc)."""
    text = blob.decode("utf-8", "replace")
    lines = text.split("\n")
    return lines[:-1] if text.endswith("\n") else lines


def github_base(remote: str | None, sha: str) -> str | None:
    if not remote:
        return None
    m = re.match(r"(?:https://github\.com/|git@github\.com:)([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$", remote.strip())
    return f"https://github.com/{m.group(1)}/blob/{sha}" if m and re.fullmatch(r"[0-9a-f]{7,40}", sha or "") else None


def link(base: str | None, e: dict) -> str | None:
    """https permalink, or None when there is no GitHub remote (never a raw repo path as href)."""
    if not base:
        return None
    return f'{base}/{quote(e["file"], safe="/")}#L{int(e["start"])}-L{int(e["end"])}'


# ---------------------------------------------------------------- layers & labels

def classify(module: str, langs: Counter | None = None, test_share: float = 0.0) -> str:
    parts = [p.lower() for p in module.split("/")]
    langs = langs or Counter()
    if any(p in TEST_PARTS or TEST_PART_RE.search(p) for p in parts):
        return "test"
    if (parts[0] in TOOL_PARTS or parts[0].startswith(".") or parts[-1] in {"resources", "docs", "scripts"}
            or TOOL_PART_RE.match(parts[-1]) or module == "(root)"):   # a dot-folder at the root is tooling (.husky, .claude)
        return "tooling"
    if test_share > 0.5:
        return "test"
    if any(p in MOBILE_PARTS for p in parts):
        return "mobile"
    if any(p in SHARED_PARTS for p in parts[1:]) or parts[0] in SHARED_PARTS:
        return "shared"
    web = sum(v for k, v in langs.items() if k in WEB_LANGS)
    # TypeScript alone is not "web" (n8n's server is TS): need a web path part, or TSX/JSX for most TS/JS files
    if any(p in WEB_PARTS for p in parts) or any(p.endswith(("-ui", "_ui", "-web", "-frontend")) for p in parts) or (
            web and langs.get("tsx", 0) * 2 > web and web * 2 > sum(langs.values())):
        return "web"
    return "backend"


def short_labels(modules: list[str], tag_of: dict[str, str]) -> dict[str, str]:
    """'tag:last-segment', extended with more trailing segments until unique."""
    k = {m: 1 for m in modules}

    def lab(m):
        segs = [s for s in m.split("/") if s] or [m]
        return f"{tag_of[m]}:{'/'.join(segs[-k[m]:])}"
    for _ in range(12):
        c = Counter(lab(m) for m in modules)
        dup = [m for m in modules if c[lab(m)] > 1 and k[m] < len(m.split("/"))]
        if not dup:
            break
        for m in dup:
            k[m] += 1
    return {m: lab(m) for m in modules}


def _tag(layer: str, langs: Counter) -> str:
    lang = langs.most_common(1)[0][0] if langs else ""
    if layer == "test":
        return "test-web" if lang in WEB_LANGS else "test"
    if layer == "tooling":
        return "tool"
    if layer == "shared":
        return "shared"
    return LANG_TAG.get(lang, layer)


# ---------------------------------------------------------------- deterministic layered layout
# Bands per layer (Web on top ... Test at the bottom). Inside a band: Eades-Lin-Smyth order
# (importers before what they import), longest-path ranks on the remaining DAG, ranks squeezed
# into <= MAX_ROWS rows, rows wrapped at ROW_W nodes, barycenter sweeps to cut crossings.
# Edges that point "up" against the order are returned as back edges = the ones closing cycles.

ROW_W, MAX_ROWS, DX, DY, BAND_GAP = 4, 6, 128, 92, 90


def _eades(nodes: list[str], edges: dict) -> list[str]:
    out_w, in_w = defaultdict(dict), defaultdict(dict)
    for (a, b), w in edges.items():
        out_w[a][b] = w
        in_w[b][a] = w
    rem, head, tail = set(nodes), [], []
    while rem:
        changed = True
        while changed:
            changed = False
            for n in sorted(rem):
                if not any(x in rem for x in out_w[n]):  # sink
                    tail.insert(0, n)
                    rem.discard(n)
                    changed = True
            for n in sorted(rem):
                if not any(x in rem for x in in_w[n]):  # source
                    head.append(n)
                    rem.discard(n)
                    changed = True
        if rem:
            n = max(sorted(rem), key=lambda v: sum(w for x, w in out_w[v].items() if x in rem)
                    - sum(w for x, w in in_w[v].items() if x in rem))
            head.append(n)
            rem.discard(n)
    return head + tail


def layered_positions(nodes: list[str], edges: dict, layer: dict, order: list[str]) -> tuple[dict, set]:
    """Bands laid out as columns: Web | Shared | Backend | Mobile on the first row, Tooling | Test below."""
    pos, back = {}, set()
    local, boxes = {}, {}
    for L in order:
        band = sorted(n for n in nodes if layer.get(n) == L)
        if band:  # noqa: SIM102
            p, b = _band(band, edges)
            back |= b
            xs, ys = [v[0] for v in p.values()], [v[1] for v in p.values()]
            local[L], boxes[L] = p, (min(xs), max(xs), min(ys), max(ys))
    rows = [[L for L in ("web", "shared", "backend", "mobile") if L in local],
            [L for L in local if L not in ("web", "shared", "backend", "mobile")]]
    y = 0.0
    for row in rows:
        if not row:
            continue
        x = 0.0
        h = max(boxes[L][3] - boxes[L][2] for L in row)
        for L in row:
            x0, x1, y0, _ = boxes[L]
            for n, (px, py) in local[L].items():
                pos[n] = [round(x + px - x0, 1), round(y + py - y0, 1)]
            x += (x1 - x0) + BAND_GAP * 1.6
        y += h + BAND_GAP * 1.6
    for n in nodes:  # unknown layer
        pos.setdefault(n, [0.0, y])
    return pos, back


def _band(band: list[str], edges: dict) -> tuple[dict, set]:
    pos, back, y0 = {}, set(), 0.0
    for _ in (0,):
        bs = set(band)
        inner = {(a, b): w for (a, b), w in edges.items() if a in bs and b in bs and a != b}
        seq = _eades(band, inner)
        idx = {n: i for i, n in enumerate(seq)}
        rank = {n: 0 for n in band}
        for n in seq:
            for (a, b) in inner:
                if a == n and idx[b] > idx[a]:
                    rank[b] = max(rank[b], rank[a] + 1)
        back |= {(a, b) for (a, b) in inner if idx[a] > idx[b]}
        top = max(rank.values()) + 1
        rows = defaultdict(list)
        for n in seq:
            rows[rank[n] * MAX_ROWS // top if top > MAX_ROWS else rank[n]].append(n)
        lines = []  # wrapped rows
        for r in sorted(rows):
            grp = rows[r]
            for i in range(0, len(grp), ROW_W):
                lines.append(grp[i:i + ROW_W])
        x = {}
        for row in lines:
            for i, n in enumerate(row):
                x[n] = (i - (len(row) - 1) / 2) * DX
        nbr = defaultdict(list)
        for (a, b) in inner:
            nbr[a].append(b)
            nbr[b].append(a)
        for _ in range(4):  # barycenter sweeps; deterministic ties by name
            for row in lines:
                bc = {n: (sum(x[m] for m in nbr[n]) / len(nbr[n]) if nbr[n] else x[n]) for n in row}
                row.sort(key=lambda n: (bc[n], n))
                for i, n in enumerate(row):
                    x[n] = (i - (len(row) - 1) / 2) * DX
        for j, row in enumerate(lines):
            for n in row:
                pos[n] = [round(x[n], 1), round(y0 + j * DY + (DY * 0.28 if (row.index(n) % 2) else 0), 1)]
        y0 += len(lines) * DY + BAND_GAP
    return pos, back


# ---------------------------------------------------------------- code for the HTML code panel

def _code_entries(findings: list[dict], blobs: dict | None, snippets: dict, first: list[int] = ()) -> dict:
    """'file:start:end' -> {s: first line no, t: text, a: cited start, b: cited end}. Byte budget, filled in rank
    order after the `first` findings (Fix first: its items must show code even when they rank low)."""
    out, used, lines_cache = {}, 0, {}
    head = [i for i in first if 0 <= i < len(findings)]
    seen = set(head)
    order = head + [i for i in range(len(findings)) if i not in seen]
    for i in order:
        f = findings[i]
        for e in f["evidence"][:EVIDENCE_CAP if i < FULL_TOP else 2]:
            key = snippet_key(e)
            if key in out:
                continue
            a, b = int(e["start"]), int(e["end"])
            if blobs is not None and e["file"] in blobs:
                if e["file"] not in lines_cache:
                    lines_cache[e["file"]] = split_source_lines(blobs[e["file"]])
                lines = lines_cache[e["file"]]
                s = max(1, a - CODE_CONTEXT)
                t_end = min(len(lines), min(b, a + SNIPPET_MAX - 1) + CODE_CONTEXT)
                text = "\n".join(lines[s - 1:t_end])
            elif key in snippets:
                # the LLM snippet holds the whole cited range; the panel keeps its own window (as in the branch above)
                last = min(b, a + SNIPPET_MAX - 1) + CODE_CONTEXT
                rows = [re.match(r"\s*(\d+)  ?(.*)$", r) for r in snippets[key].split("\n")]
                rows = [r for r in rows if r and int(r.group(1)) <= last]
                if not rows:
                    continue
                s, text = int(rows[0].group(1)), "\n".join(r.group(2) for r in rows)
            else:
                continue
            if used + len(text) > CODE_BUDGET:
                return out
            used += len(text)
            out[key] = dict(s=s, t=text, a=a, b=b)
    return out


# ---------------------------------------------------------------- payload

# ---------------------------------------------------------------- fix first + effort (one source for report.md and HTML)
PROV = "provisional (team decision pending)"


def _eff(n, s, m):
    return None if n is None else "S" if n <= s else "M" if n <= m else "L"


def effort_of(f: dict) -> tuple[str, str]:
    """Effort S/M/L = our estimate from the size of the change (not measured time). Presentation rule."""
    if f.get("source") == "judge":  # a judge Fix-first card (judge/fix_first.py): its size fact
        e = (f.get("judge") or {}).get("effort") or {}
        return (_eff(e.get("n"), 2, 6) or "M"), (f"{e['n']} {e.get('basis', '')}" if e.get("n") is not None
                                                 else "no size fact for this card (default)")
    x, k = f.get("facts") or {}, f["kind"]
    cuts = x.get("cuts") or []
    if k == "cycle" and not x.get("part_of_cycle") and cuts:
        return "S", f"{cuts[0].get('imports')} import(s) to remove first"
    table = {"cycle": ((cuts[0].get("imports") if cuts else None), 5, 50, "imports to change"),
             "quick_win": (x.get("effort_imports"), 5, 50, "imports to change"),
             "complex_function": (x.get("nloc"), 80, 250, "lines in the function"),
             "hotspot_file": (x.get("decisions"), 100, 250, "decision points in the file"),
             "large_file": (x.get("loc"), 1500, 3000, "lines in the file"),
             "rule_violation": (x.get("imports") or x.get("n_imports"), 5, 50, "imports to change")}
    if k == "hub_file":
        return "M", "API change with many callers"
    if k == "hidden_coupling":
        return "S", "two files"
    if k in table and table[k][0] is not None:
        n, a, b, what = table[k]
        return _eff(n, a, b), f"{n} {what}"
    return "M", "no size fact for this kind (default)"


def _rule_status(f: dict) -> str:
    return f.get("rule_status") or (f.get("facts") or {}).get("rule_status") or "violation"


def fix_first(findings: list[dict], n: int = 3) -> list[int]:
    """Indices into the results findings, in Fix-first order.
    After a judge run: every entry the judge marked (`fix_first` = place in its top N, DEC-003 order, N = `judge --top`,
    default 5; written by judge/fix_first.py), in that order. Without one: the first open rule violation (if any), then the best-ranked
    production finding of each kind not yet listed, until n (analysis order)."""
    marked = sorted((f["fix_first"], i) for i, f in enumerate(findings)
                    if isinstance(f.get("fix_first"), int) and not isinstance(f.get("fix_first"), bool))
    if marked:
        return [i for _, i in marked]
    out, kinds = [], set()
    rv = next((i for i, f in enumerate(findings) if f["kind"] == "rule_violation" and _rule_status(f) == "violation"), None)
    if rv is not None:
        out.append(rv)
        kinds.add("rule_violation")
    for i, f in enumerate(findings):
        if len(out) >= n:
            break
        if f["kind"] in kinds or (f.get("role") and f["role"] != "prod"):
            continue
        kinds.add(f["kind"])
        out.append(i)
    return out


def fix_rule(n: int = 5) -> str:
    """The one-sentence Fix-first rule for a judge top of n (the SMAA share stays a top-5 count: it orders the list)."""
    return (f"Fix first lists the judge's top {n} in its DEC-003 rank order (Pareto tiers, then how often a finding lands in "
            "the top 5 over random criterion weightings; weight-free, no score), and without a judge run the first open "
            "rule violation, then the best-ranked production issue of each other kind by score = severity × change "
            "weight × role weight.")


def fix_n(result: dict) -> int:
    """Fix-first size N: the judge top size recorded in results.json fix_first.n (judge/fix_first.py), else the
    number of Fix-first entries the report shows."""
    n = (result.get("fix_first") or {}).get("n") if isinstance(result.get("fix_first"), dict) else None
    return n if isinstance(n, int) and not isinstance(n, bool) and n > 0 else len(fix_first(result["findings"]))


def fix_first_bullet(findings: list[dict], i: int) -> str:
    """report.md bullet for Fix-first entry i: title — rank i+1 of N, why — effort — evidence[0] file:line."""
    f = findings[i]
    eff, why = effort_of(f)
    e = f["evidence"][0] if f["evidence"] else {"file": "(none)", "start": 0}
    return (f"- {f['title']} — rank {i + 1} of {len(findings)}, {score_text(f)}; effort basis: {why} — "
            f"effort: {eff} — {e['file']}:{e['start']}")


def score_text(f: dict) -> str:
    """'score X' for an analysis finding; the judge's place and weight-free evidence for a judge card."""
    j = f.get("judge") if f.get("source") == "judge" else None
    if not j:
        return f"score {f['score']}"
    p = j.get("p_top5")
    return (f"judge #{j['top']} of {j['of']} ({j.get('verdict')}, {j.get('n_witnesses')}/3 witnesses"
            + (f", top 5 in {round(100 * p)} of 100 weightings" if p is not None else "") + "; weight-free, no score)")


def _fallback_reason(f: dict) -> str:
    sev, sc = f.get("severity") or 0, f.get("score") or 0
    w = sc / sev if sev else 0
    return (f"score {sc:.3f} = severity {sev:.3f} ({f['kind'].replace('_', ' ')}) × change weight {w:.2f}; "
            "change weight grows with how often the involved files were committed "
            f"(role weight: test × {ROLE_WEIGHT['test']}, aux × {ROLE_WEIGHT['aux']})")


def _slim(f: dict, cap: int = EVIDENCE_CAP) -> dict:
    d = {k: f[k] for k in ("id", "kind", "title", "score", "severity", "modules") if k in f}
    d["facts"] = {k: v for k, v in f.get("facts", {}).items() if k != "modules"}
    d["evidence"] = [{k: e[k] for k in ("file", "start", "end", "why")} for e in f["evidence"][:cap]]
    d["n_evidence"] = len(f["evidence"])
    if f.get("rank_reason"):
        d["rank_reason"] = str(f["rank_reason"])
    else:
        d["rank_reason_derived"] = _fallback_reason(f)
    if f.get("judgment"):
        d["judgment"] = f["judgment"]
    for k, v in f.items():  # optional rule fields from the analysis (rule_status, rule_source, rule, ...)
        if (k.startswith("rule_") or k == "rule") and k != "rank_reason" and isinstance(v, (str, int, float, bool, dict, list)):
            d[k] = v
    if f.get("role"):
        d["role"] = f["role"]
    d["effort"], d["effort_why"] = effort_of(f)
    return d


def _module_meta(model, result) -> tuple[dict, dict]:
    from repojudge.analysis.analyze import is_test
    langs, tests, files_of = defaultdict(Counter), Counter(), defaultdict(list)
    for p, m in model.module_of.items():
        langs[m][model.files[p].lang] += 1
        tests[m] += is_test(p)
        files_of[m].append(p)
    mods = sorted(model.module_graph.nodes)
    layer = {m: classify(m, langs[m], tests[m] / max(1, len(files_of[m]))) for m in mods}
    labels = short_labels(mods, {m: _tag(layer[m], langs[m]) for m in mods})
    return dict(layer=layer, labels=labels, langs=langs, files_of=files_of), layer


def _start_here(modules: dict, edges: list, n: int = 5) -> list[dict]:
    prod = [m for m, d in modules.items() if d["layer"] not in ("test", "tooling")] or list(modules)
    top = sorted(prod, key=lambda m: (-modules[m]["loc"], m))[:n]
    out_w, in_w = defaultdict(list), defaultdict(list)
    for a, b, w in edges:
        out_w[a].append((w, b))
        in_w[b].append((w, a))
    res = []
    for m in top:
        d = modules[m]
        deps = sorted(out_w[m], key=lambda x: (-x[0], x[1]))[:3]
        users = sorted(in_w[m], key=lambda x: (-x[0], x[1]))[:2]
        res.append(dict(module=m, deps=[[b, w] for w, b in deps], users=[[a, w] for w, a in users]))
    return res


# ---------------------------------------------------------------- domains (Overview map)
# Rule (deterministic, display-only; the analysis module set is untouched; documented in "How this works"):
#  1. Test and tooling modules are not domains (drawn nowhere on the map, counted in a note). Test files inside a
#     production module stay on the map: acceptance B6 measures the map against the module table's LOC.
#  2. A module that is the parent folder of other modules is a "container" -> domain "(root files)".
#  3. Otherwise domain = the module's last path segment, lower-cased, so server and webapp parts
#     of the same feature merge (src/main/java/.../exam + src/main/webapp/app/exam -> "exam").
#     DOMAIN_ALIAS folds generic shared-code names into one "shared" domain.
#  4. A domain holding more than MAX_SHARE of the map's lines is split: first into its modules, then a single
#     module into its sub-folders ("model/jpa"), repeatedly, so no node dominates the picture.
#  5. The largest domains stay; the rest are packed (largest first) into "smaller domains N" buckets of at
#     most MAX_SHARE each, so the map has at most MAX_NODES nodes.
#  6. Names are ids (node ids `d:<name>`, findings[].dom, the metro input) and stay as computed; the label shown
#     never says "other": a "smaller domains" bucket reads "N smaller modules", the bucket of a split
#     domain's small sub-folders ("<parent> · other") reads "<parent>: <2 largest sub-folders> +N" (1 or none named
#     when that does not wrap into the metro's 3 label lines).
# Sublayer = first folder below the domain's root folder inside a module (web, service, repository, ...).
DOMAIN_ALIAS = {"shared-ui": "shared", "foundation": "shared", "common": "shared", "commons": "shared",
                "util": "shared", "utils": "shared", "lib": "shared", "libs": "shared"}
MAX_NODES = 25
MAX_SHARE = 0.10
SPLIT_MIN, SPLIT_KEEP = 0.02, 6  # when splitting: sub-folders >= 2% of the map (at most 6) get their own node
OTHER_DOMAIN = "smaller domains"
SPLIT_REST_ID = re.compile(r"^(?P<parent>.+) · other(?: \d+)?$")   # id of a split domain's bucket of small sub-folders
ROOT_DOMAIN = "(root files)"
SUB_MAX, SUB_FILES = 9, 15


def _raw_domain(m: str, mods: list[str]) -> str:
    if any(o != m and o.startswith(m + "/") for o in mods):
        return ROOT_DOMAIN
    seg = m.rstrip("/").split("/")[-1].lower()
    return DOMAIN_ALIAS.get(seg, seg)


def _below(path: str, prefix: str) -> str | None:
    """first folder of path below prefix ('' = module '(root)'), None if the file sits directly in prefix"""
    rel = path[len(prefix) + 1:] if prefix not in ("", "(root)") and path.startswith(prefix + "/") else path
    return rel.split("/", 1)[0] if "/" in rel else None


def domain_parts(files: dict[str, tuple[str, int]], mods: list[str], layer: dict) -> tuple[dict, dict]:
    """files: path -> (module, loc). Returns (path -> domain or None, domain -> {module: root prefix}).
    A part = (module, root prefix); prefix == module for whole modules, deeper for split ones."""
    prod = {p: v for p, v in files.items() if layer.get(v[0]) not in ("test", "tooling")}
    total = sum(v[1] for v in prod.values()) or 1
    fdom = {p: None for p in files}
    part_of = {p: (prod[p][0], prod[p][0]) for p in prod}         # path -> (module, prefix)
    name_of = {}                                                   # part -> domain name
    for m in sorted({v[0] for v in prod.values()}):
        name_of[(m, m)] = _raw_domain(m, mods)

    def sizes():
        sz = Counter()
        for p, pt in part_of.items():
            sz[name_of[pt]] += prod[p][1]
        return sz

    for _ in range(12):  # rule 4: split oversized domains (bounded depth)
        sz = sizes()
        big = sorted(d for d, n in sz.items() if n > MAX_SHARE * total)
        if not big:
            break
        changed = False
        for d in big:
            parts = sorted({pt for pt in part_of.values() if name_of[pt] == d})
            if len({pt[0] for pt in parts}) > 1:  # several modules -> one node per module part, named by layer or shortest unique path
                tag = {"web": "web", "backend": "server", "shared": "shared", "mobile": "mobile"}
                segs = {pt: [x for x in pt[1].split("/") if x] or ["(root)"] for pt in parts}
                k = {pt: 1 for pt in parts}
                for _ in range(20):
                    lab = {pt: "/".join(segs[pt][-k[pt]:]) for pt in parts}
                    dup = [pt for pt in parts if list(lab.values()).count(lab[pt]) > 1 and k[pt] < len(segs[pt])]
                    if not dup:
                        break
                    for pt in dup:
                        k[pt] += 1
                for pt in parts:
                    lt = tag.get(layer.get(pt[0]), "")
                    uniq_layer = lt and sum(1 for q in parts if layer.get(q[0]) == layer.get(pt[0])) == 1
                    nm = f"{d} · {lt}" if uniq_layer else f"{d} · {lab[pt]}"
                    if list(lab.values()).count(lab[pt]) > 1 and not uniq_layer:
                        nm = f"{d} · {pt[1]}"
                    name_of[pt] = nm
                changed = True
                continue
            if len(parts) > 1:
                continue  # several pieces of one module under one name (rest bins) are already <= MAX_SHARE
            (m, pre), = parts
            kids = defaultdict(list)
            for p, pt in part_of.items():
                if pt == (m, pre):
                    kids[_below(p, pre)].append(p)
            if len([k for k in kids if k is not None]) < 2 and None not in kids:  # single sub-folder: descend
                k = next(iter(kids))
                newpre = k if pre in ("", "(root)") else f"{pre}/{k}"
                for p in kids[k]:
                    part_of[p] = (m, newpre)
                name_of[(m, newpre)] = d
                changed = True
                continue
            if len(kids) < 2:
                continue  # one folder of loose files: cannot split further
            ksz = {k: sum(prod[q][1] for q in ps) for k, ps in kids.items()}
            ranked = sorted(kids, key=lambda k: (-ksz[k], str(k)))
            own = [k for k in ranked if k is not None and ksz[k] >= SPLIT_MIN * total][:SPLIT_KEEP] or ranked[:2]
            rest = [k for k in ranked if k not in own]
            bins = []  # small sub-folders stay together under this domain, in pieces of <= MAX_SHARE
            for k in rest:
                for bn in bins:
                    if bn[0] + ksz[k] <= MAX_SHARE * total:
                        bn[0] += ksz[k]
                        bn[1].append(k)
                        break
                else:
                    bins.append([ksz[k], [k]])
            for k in own:
                newpre = pre if k is None else (k if pre in ("", "(root)") else f"{pre}/{k}")
                pt = (m, newpre) if k is not None else (m, pre + "/.")
                for q in kids[k]:
                    part_of[q] = pt
                base = d.split(" · ")[0].split("/")[0]
                short = f"{base}/{k}" if k is not None else f"{base} (files)"
                name_of[pt] = short if short not in name_of.values() else f"{d}/{k}"
            for i, (_, ks) in enumerate(bins, 1):
                pt = (m, f"{pre}/.rest{i}")
                for k in ks:
                    for q in kids[k]:
                        part_of[q] = pt
                base = d.split(" · ")[0].split("/")[0]
                nm = f"{base} · other" + (f" {i}" if len(bins) > 1 else "")
                name_of[pt] = nm if nm not in name_of.values() else f"{d} · other" + (f" {i}" if len(bins) > 1 else "")
            changed = True
        if not changed:
            break
    sz = sizes()
    order = sorted(sz, key=lambda d: (-sz[d], d))
    keep = order
    if len(order) > MAX_NODES:  # rule 5: pack the tail into buckets of <= MAX_SHARE
        for k in range(MAX_NODES - 1, 0, -1):
            rest, bins = order[k:], []
            for d in rest:  # first-fit decreasing
                for bn in bins:
                    if bn[0] + sz[d] <= MAX_SHARE * total:
                        bn[0] += sz[d]
                        bn[1].append(d)
                        break
                else:
                    bins.append([sz[d], [d]])
            if k + len(bins) <= MAX_NODES:
                keep = order[:k]
                for i, (_, ds) in enumerate(bins, 1):
                    for d in ds:
                        for pt in [pt for pt, n in name_of.items() if n == d]:
                            name_of[pt] = OTHER_DOMAIN if len(bins) == 1 else f"{OTHER_DOMAIN} {i}"
                break
    roots = defaultdict(dict)
    for p, pt in part_of.items():
        d = name_of[pt]
        fdom[p] = d
        roots[d][pt[0]] = re.sub(r"/\.(rest\d+)?$", "", pt[1])
    return fdom, dict(roots)


def domain_labels(domains: dict[str, list[str]], members: dict[str, Counter]) -> dict[str, str]:
    """domain id -> its label (rule 6). domains: id -> its modules; members: id -> LOC per first folder below the
    domain's root (None = files directly in it). Labels are unique: a repeated one gets " (2)", " (3)", ..."""
    out, seen = {}, Counter()
    fits = metro_label_fits(len(domains))
    for d in sorted(domains):
        rest = SPLIT_REST_ID.match(d)
        if d.startswith(OTHER_DOMAIN):
            n = len(domains[d])
            lab = f"{n} smaller module" + ("s" if n != 1 else "")
        elif rest and len(domains[d]) == 1:
            lab = split_bucket_label(rest["parent"], members.get(d) or Counter(), fits)
        else:
            lab = d
        seen[lab] += 1
        out[d] = lab if seen[lab] == 1 else f"{lab} ({seen[lab]})"
    return out


def split_bucket_label(parent: str, members: Counter, fits=lambda text: True) -> str:
    """'<parent>: <largest>, <second> +N' over the bucket's sub-folders by LOC (name order on ties); with one name,
    then none ('<parent>: N folders') when the longer label does not fit."""
    subs = sorted((k for k in members if k is not None), key=lambda k: (-members[k], k))
    if not subs:
        return f"{parent} (files)"
    total = len(subs) + (None in members)   # loose files directly in the root count as one more
    for k in (2, 1):
        more = total - len(subs[:k])
        lab = f"{parent}: {', '.join(subs[:k])}" + (f" +{more}" if more > 0 else "")
        if fits(lab):
            return lab
    return f"{parent}: {total} folders"


def metro_label_fits(n_stations: int):
    """text -> True when the metro map (report/metro.py) can show it as one line or wrapped into its 3 label lines."""
    k = max_label_chars(grid_shape(n_stations, CANVAS_W, CANVAS_H))
    return lambda text: len(text) <= k or len(wrap_label(text, k)) > 1


def domain_members(fdom: dict, roots: dict, files: dict[str, tuple[str, int]]) -> dict[str, Counter]:
    """domain id -> LOC per first folder below its root (the folders a bucket is made of)."""
    out = defaultdict(Counter)
    for p, d in fdom.items():
        if d is not None:
            m, loc = files[p]
            out[d][_below(p, roots[d][m])] += loc
    return dict(out)


def domain_of_modules(mods: list[str], layer: dict, loc: dict) -> dict[str, str | None]:
    """module -> raw domain name (None for test/tooling); kept for tests/older callers (rules 1-3 only)."""
    return {m: None if layer.get(m) in ("test", "tooling") else _raw_domain(m, mods) for m in mods}


def _sub_of(path: str, module: str) -> str:
    rel = path[len(module) + 1:] if module not in ("", "(root)") and path.startswith(module + "/") else path
    return rel.split("/", 1)[0] if "/" in rel else "(module root)"


def _domain_layout(names: list[str], edges: dict) -> dict:
    import networkx as nx
    g = nx.Graph()
    g.add_nodes_from(sorted(names))
    import math
    for (a, b), w in sorted(edges.items()):
        if g.has_edge(a, b):
            g[a][b]["weight"] += math.log2(1 + w)
        else:
            g.add_edge(a, b, weight=math.log2(1 + w))
    if not names:  # no parsed module (e.g. a language repojudge does not parse yet)
        return {}
    if len(names) == 1:
        return {names[0]: [0.0, 0.0]}
    pos = nx.kamada_kawai_layout(g, weight=None) if nx.is_connected(g) and len(names) > 2 else \
        nx.spring_layout(g, seed=7, iterations=300, weight="weight")
    return {n: [round(float(p[0]) * 520, 1), round(float(p[1]) * 360, 1)] for n, p in pos.items()}


def domains_payload(model, modules: dict, layer: dict, findings_slim: list[dict]) -> dict:
    mods = sorted(modules)
    files = {p: (m, model.files[p].loc) for p, m in model.module_of.items() if p in model.files and m in modules}
    fdom, roots = domain_parts(files, mods, layer)
    fcount = Counter()
    for f in findings_slim:
        for e in f["evidence"][:1]:
            fcount[e["file"]] += 1
    D = {}
    for p in sorted(files):
        d = fdom[p]
        if d is None:
            continue
        m, loc = files[p]
        x = D.setdefault(d, dict(modules=[], loc=0, n_files=0, by_layer=Counter(), n_issues=0, mod_loc=Counter()))
        if m not in x["mod_loc"]:
            x["modules"].append(m)
        x["mod_loc"][m] += loc
        x["loc"] += loc
        x["n_files"] += 1
        x["by_layer"][layer[m]] += loc
    for f in findings_slim:  # the finding's domain = domain of its first evidence file (falls back to its home module)
        e0 = f["evidence"][0]["file"] if f["evidence"] else None
        d = fdom.get(e0) if e0 in fdom else None
        if d is None and f.get("home"):
            hm = [q for q in files if files[q][0] == f["home"] and fdom[q]]
            d = Counter(fdom[q] for q in hm).most_common(1)[0][0] if hm else None
        f["dom"] = d
        if d:
            D[d]["n_issues"] += 1
    # sublayers per (domain, module): first folder below the domain's root inside that module
    subs, sub_key, sub_names = defaultdict(list), {}, defaultdict(dict)
    for d in sorted(D):
        for m in D[d]["modules"]:
            root = roots[d][m]
            pre = "" if root == m else root[len(m) + 1:] + "/"
            agg = defaultdict(lambda: [0, 0, []])
            for p in sorted(q for q in files if fdom[q] == d and files[q][0] == m):
                s = _sub_of(p, root)
                s = pre + s if s != "(module root)" else (pre.rstrip("/") or s)
                a = agg[s]
                a[0] += files[p][1]
                a[1] += 1
                a[2].append(p)
            order = sorted(agg, key=lambda s: (-agg[s][0], s))
            kept = order[:SUB_MAX]
            if len(order) > SUB_MAX:
                rest = [agg[s] for s in order[SUB_MAX:]]
                oth = f"{pre}(other folders)"
                agg[oth] = [sum(r[0] for r in rest), sum(r[1] for r in rest), [q for r in rest for q in r[2]]]
                kept.append(oth)
                for s in order[SUB_MAX:]:
                    for q in agg[s][2]:
                        sub_key[q] = f"{m}::{oth}"
            for s in kept:
                loc, n, ps = agg[s]
                top = sorted(ps, key=lambda q: (-fcount.get(q, 0), -files[q][1], q))[:SUB_FILES]
                subs[m].append(dict(name=s, loc=loc, n_files=n, files=[[q, files[q][1], fcount.get(q, 0)] for q in top]))
                for q in ps:
                    sub_key.setdefault(q, f"{m}::{s}")
            sub_names[d][m] = kept
    # edges from the file graph (file-level domains)
    dedges, sedges, sext = Counter(), defaultdict(Counter), defaultdict(Counter)
    fg = getattr(model, "file_graph", None)
    for a, b in (fg.edges() if fg is not None else ()):
        da, db = fdom.get(a), fdom.get(b)
        if not da or not db:
            continue
        if da != db:
            dedges[(da, db)] += 1
            if a in sub_key:
                sext[da][(sub_key[a], db)] += 1
        elif a in sub_key and b in sub_key and sub_key[a] != sub_key[b]:
            sedges[da][(sub_key[a], sub_key[b])] += 1
    names = sorted(D)
    pos = _domain_layout(names, dedges)
    labels = domain_labels({d: D[d]["modules"] for d in names}, domain_members(fdom, roots, files))
    hidden = Counter()
    for p, (m, loc) in files.items():
        if fdom[p] is None:
            hidden[layer[m]] += loc
    dom_of = {}
    for m in mods:  # module -> domain holding most of its lines (for the module panel)
        c = Counter()
        for d in D:
            if m in D[d]["mod_loc"]:
                c[d] = D[d]["mod_loc"][m]
        if c:
            dom_of[m] = sorted(c.items(), key=lambda t: (-t[1], t[0]))[0][0]
    out = {}
    for d in names:
        x = D[d]
        out[d] = dict(label=labels[d], modules=x["modules"], loc=x["loc"], n_files=x["n_files"], n_issues=x["n_issues"],
                      by_layer=dict(x["by_layer"]), pos=pos[d], mod_loc=dict(x["mod_loc"]), sub_names=sub_names[d],
                      other=d.startswith(OTHER_DOMAIN), roots=roots[d],
                      edges=[[a, b, w] for (a, b), w in sorted(sedges[d].items(), key=lambda t: (-t[1], t[0]))[:60]],
                      ext=[[a, b, w] for (a, b), w in sorted(sext[d].items(), key=lambda t: (-t[1], t[0]))[:40]])
    return dict(domains=out, domain_of=dom_of, subs=dict(subs), _fdom=fdom,
                edges=[[a, b, w] for (a, b), w in sorted(dedges.items())], hidden_loc=dict(hidden),
                rule=dict(alias=DOMAIN_ALIAS, max=MAX_NODES, share=MAX_SHARE, other=OTHER_DOMAIN, root=ROOT_DOMAIN))


EDGE_TOP, EDGE_TOP_LIGHT, EDGE_TOP_HEAVY_N, EDGE_RULE_BREAKS = 5, 2, 60, 20  # size: <= 5 pairs on the 60 heaviest edges


def edge_files_payload(model, fdom: dict, findings: list[dict]) -> dict:
    """'a|b' -> {imports (= the drawn edge's weight: importing file pairs), files (distinct importing files),
    top [[src, first import line, dst, import lines]] (EDGE_TOP on the EDGE_TOP_HEAVY_N heaviest edges, else
    EDGE_TOP_LIGHT: Artemis has 415 edges), rule_breaks [[file, line, rule]]} for every L1 domain edge."""
    pairs, lines = defaultdict(list), getattr(model, "edge_lines", {}) or {}
    fg = getattr(model, "file_graph", None)
    for a, b in (fg.edges() if fg is not None else ()):
        da, db = fdom.get(a), fdom.get(b)
        if da and db and da != db:
            ln = sorted(lines.get((a, b)) or [0])
            pairs[f"{da}|{db}"].append((a, ln[0], b, len(lines.get((a, b)) or ln)))
    breaks = defaultdict(set)
    for f in findings:
        if f.get("kind") != "rule_violation":
            continue
        src = (f.get("facts") or {}).get("rule_source") or "rule"
        for v in (f.get("facts") or {}).get("violations") or []:
            da, db = fdom.get(v.get("file")), fdom.get(v.get("target_file"))
            if da and db and da != db:
                rule = f"declared: {v.get('target_package') or v.get('target_module')}" if src == "declared" \
                    else "layer: imports a higher layer"
                breaks[f"{da}|{db}"].add((v["file"], int(v.get("line") or 0), rule))
    out, heavy = {}, set(sorted(pairs, key=lambda k: (-len(pairs[k]), k))[:EDGE_TOP_HEAVY_N])
    for k, ps in sorted(pairs.items()):
        dst_n = Counter(p[2] for p in ps)
        top = sorted(ps, key=lambda p: (-p[3], -dst_n[p[2]], p[0], p[2]))[:EDGE_TOP if k in heavy else EDGE_TOP_LIGHT]
        out[k] = dict(imports=len(ps), files=len({p[0] for p in ps}), top=[list(p) for p in top],
                      rule_breaks=[list(r) for r in sorted(breaks.get(k, ()))[:EDGE_RULE_BREAKS]])
    return out


def timeline_payload(drift: dict, dirs: dict | None, fdom: dict, dom_of: dict, today: list[str]) -> tuple[dict, dict]:
    """D.timeline + D.snap_edges: drift's snapshots on today's display domains. A snapshot directory (HEAD identity
    path, drift's module mapping) takes the domain of today's files in it, else its module's domain (domain_of)."""
    dir_dom = defaultdict(Counter)
    for p, d in fdom.items():
        dir_dom[posixpath.dirname(p)][d] += 1
    dir_dom = {k: c.most_common(1)[0][0] for k, c in dir_dom.items()}
    tl = {k: v for k, v in (drift.get("timeline") or {}).items()}
    tl.setdefault("marker", drift.get("ai_marker"))
    snaps, snap_edges, now = [], {}, set(today)
    for s in drift.get("snapshots", []):
        dv = (dirs or {}).get(s["date"])
        if dv:
            dd = [dir_dom[d] if d in dir_dom else dom_of.get(m) for d, m, _ in dv["dirs"]]
            present = {dd[i] for i, (_, _, loc) in enumerate(dv["dirs"]) if loc and dd[i]}
            raw = [(dd[a], dd[b], w) for a, b, w in dv["edges"]]
        else:  # drift.json without drift_dirs.json.gz: module level only
            present = {dom_of.get(m) for m, v in s.get("modules", {}).items() if v.get("n_files")} - {None}
            raw = [(dom_of.get(e[0]), dom_of.get(e[1]), e[2] if len(e) > 2 else 1) for e in s.get("edges", [])]
        ew = Counter()
        for a, b, w in raw:
            if a and b and a != b:
                ew[(a, b)] += w
        snap_edges[s["date"]] = [[a, b, w] for (a, b), w in sorted(ew.items())]
        snaps.append(dict(date=s["date"], sha=s["sha"], findings=s.get("findings"), by_kind=s.get("by_kind") or {},
                          loc=s.get("loc"), modules=sorted(present & now), born=sorted(now - present)))
    tl["snapshots"] = snaps
    return tl, snap_edges


def align_today(tl: dict, findings: list, head: str | None) -> None:
    """The snapshot at HEAD shows the same issue count as the Findings tab (today also has the judge's design smells,
    e.g. controllers and god classes, which the historical snapshots do not compute; by_kind keeps the like-for-like split)."""
    for s in tl.get("snapshots") or []:
        if head and s.get("sha") == head:
            s["findings_like_for_like"], s["findings"] = s.get("findings"), len(findings)


def _src_refs() -> dict:
    """'name' -> 'file.py:line' for the How-this-works page (found by anchor text, so it follows code moves)."""
    anchors = {
        "history": ("core/history.py", "def read_history"), "parse": ("core/parse.py", "def parse_repo"),
        "resolve": ("core/resolve.py", "class Resolver"), "model": ("core/model.py", "def build_model"),
        "modules": ("core/model.py", "def adaptive_modules"), "analyze": ("analysis/analyze.py", "def analyze"),
        "rank": ("analysis/analyze.py", "def rank"), "severity": ("analysis/analyze.py", "SEVERITY_DOC ="),
        "weight": ("analysis/analyze.py", "WEIGHT_DOC ="), "scores": ("analysis/analyze.py", "def _scores"),
        "maintainability": ("analysis/analyze.py", 'dims["maintainability"]'), "modularity": ("analysis/analyze.py", 'dims["modularity"]'),
        "change_risk": ("analysis/analyze.py", 'dims["change_risk"]'), "security": ("analysis/analyze.py", 'dims["security"]'),
        "k": ("analysis/analyze.py", "K_MAINT ="), "cycles": ("analysis/analyze.py", "def _cycles"), "untangle": ("analysis/analyze.py", "def untangle_steps"),
        "hubs": ("analysis/analyze.py", "def _hubs"), "coupling": ("analysis/analyze.py", "def _hidden_coupling"),
        "llm": ("llm/finding_judge.py", "def judge"), "drift": ("analysis/drift.py", "def run_drift"),
        "payload": ("report/render.py", "def build_payload"), "domains": ("report/render.py", "def domain_of_modules"),
        "layers": ("report/render.py", "def classify"), "cli": ("commands/analyze.py", "def run"),
        "explain": ("report/render.py", "def markdown"),
    }
    out = {}
    for k, (fn, a) in anchors.items():
        try:
            for i, line in enumerate((PKG_DIR / fn).read_text().splitlines(), 1):
                if a in line:
                    out[k] = f"{PKG_REL}/{fn}:{i}"
                    break
        except OSError:
            pass
    return out


def build_payload(repo_name: str, result: dict, model, snippets: dict, base: str | None,
                  drift: dict | None = None, blobs: dict | None = None, run_info: dict | None = None,
                  judge: dict | None = None) -> dict:
    findings = result["findings"]
    meta, layer = _module_meta(model, result)
    mg = model.module_graph
    mm = result["metrics"]["modules"]
    edges = [[a, b, int(d["weight"])] for a, b, d in sorted(mg.edges(data=True))]
    in_cycle = sorted({m for f in findings if f["kind"] == "cycle"
                       for m in (f.get("facts", {}).get("modules") or f["modules"]) if m in mg})
    fcount = Counter(f["evidence"][0]["file"] for f in findings if f["evidence"])
    modules = {}
    for m in sorted(mg.nodes):
        top_files = sorted(meta["files_of"][m], key=lambda p: (-model.files[p].loc, p))[:8]
        modules[m] = dict(mm.get(m, {}), layer=layer[m], label=meta["labels"][m],
                          top_files=[[p, model.files[p].loc, fcount.get(p, 0)] for p in top_files])
    pos, back = layered_positions(sorted(mg.nodes), {(a, b): w for a, b, w in edges}, layer, [k for k, _, _ in LAYERS])
    slim = [_slim(f, EVIDENCE_CAP if i < FULL_TOP else 2) for i, f in enumerate(findings)]
    for s, f in zip(slim, findings):  # 'home' = module of the first evidence file (where the balloon sits)
        s["home"] = model.module_of.get(f["evidence"][0]["file"]) if f["evidence"] else None
        s["home"] = s["home"] if s["home"] in mg else (f["modules"][0] if f["modules"] else None)
    cyc = [dict(id=f["id"], modules=f.get("facts", {}).get("modules") or f["modules"])
           for f in findings if f["kind"] == "cycle"]
    payload = dict(
        repo=repo_name, base=base, metrics={k: v for k, v in result["metrics"].items() if k != "modules"},
        n_findings=len(findings), layers=[dict(id=k, name=n, color=c) for k, n, c in LAYERS],
        modules=modules, edges=edges, positions=pos, back_edges=sorted([a, b] for a, b in back),
        cycle_modules=in_cycle, cycles=cyc, findings=slim, code=_code_entries(findings, blobs, snippets, fix_first(findings)),
        start_here=_start_here(modules, edges), scores=result.get("scores"),
        severity_doc=result.get("severity_doc"), weight_doc=result.get("weight_doc"), src=_src_refs(),
        fix_first=[findings[i]["id"] for i in fix_first(findings)], fix_n=fix_n(result), fix_rule=fix_rule(fix_n(result)), prov=PROV,
        run={k: (run_info or {}).get(k) for k in ("robust", "cold", "llm_usage_this_run", "seconds", "window_months", "llm_top")})
    payload["dom"] = domains_payload(model, modules, layer, slim)
    fdom = payload["dom"].pop("_fdom")
    payload["dom"]["edge_files"] = edge_files_payload(model, fdom, findings)
    payload["metro"] = metro_payload(payload["dom"])
    if drift:
        drift = dict(drift)
        dirs = drift.pop("_dirs", None)
        payload["timeline"], payload["snap_edges"] = timeline_payload(drift, dirs, fdom, payload["dom"]["domain_of"],
                                                                      sorted(payload["dom"]["domains"]))
        align_today(payload["timeline"], findings, (result.get("metrics") or {}).get("head"))
        drift.pop("timeline", None)  # lives in D.timeline (with the snapshots on today's domains)
        payload["drift"] = drift_payload(drift, layer, meta["labels"])
    if judge:  # Counterproof judge (two commits A/B), rendered by frontend/js/judge/judge.js
        payload["judge"] = judge
    return payload


def metro_payload(dom: dict) -> dict:
    """L1 metro map geometry (report/metro.py) over the display domains and their cross-domain imports; station
    labels show each domain's label (rule 6), stations stay keyed by domain id."""
    doms = dom["domains"]
    return metro_layout({d: x["loc"] for d, x in doms.items()}, dom["edges"],
                        labels={d: x.get("label") or d for d, x in doms.items()},
                        buckets=sorted(d for d, x in doms.items() if x.get("other")),
                        members={d: metro_members(x, dom.get("subs") or {}) for d, x in doms.items()})


def metro_members(x: dict, subs: dict) -> dict:
    """one domain's L2 members as frontend/js/metro.js keys them ('<module>::<sub-folder>', a catch-all's modules as
    '<module>::*'), their LOC, the imports between them and out of the domain (dom.domains[d].edges / .ext)."""
    loc = {}
    for m in x.get("modules") or []:
        if x.get("other"):
            loc[f"{m}::*"] = int((x.get("mod_loc") or {}).get(m) or 0)
            continue
        rows = {r["name"]: r for r in subs.get(m) or []}
        for s in (x.get("sub_names") or {}).get(m) or []:
            loc[f"{m}::{s}"] = int((rows.get(s) or {}).get("loc") or 0)
    key = (lambda k: k.split("::")[0] + "::*") if x.get("other") else (lambda k: k)
    return dict(loc=loc, edges=[[key(a), key(b), n] for a, b, n in x.get("edges") or []],
                ext=[[key(a), t, n] for a, t, n in x.get("ext") or []])


def drift_payload(drift: dict, layer_now: dict, labels_now: dict) -> dict:
    """Embed drift.json plus one shared layout over the union of all snapshots (same positions everywhere)."""
    names = set(drift.get("module_names") or [])
    weights: dict = {}
    for s in drift.get("snapshots", []):
        names |= set(s.get("modules", {}))
        for e in s.get("edges", []):
            a, b, w = e[0], e[1], (e[2] if len(e) > 2 else 1)
            names |= {a, b}
            weights[(a, b)] = max(weights.get((a, b), 0), w)
    names = sorted(names)
    layer = {m: layer_now.get(m) or classify(m) for m in names}
    labels = short_labels(names, {m: ("tool" if layer[m] == "tooling" else layer[m] if layer[m] in ("test", "shared")
                                      else "web" if layer[m] == "web" else "src") for m in names})
    labels.update({m: labels_now[m] for m in names if m in labels_now})
    pos, _ = layered_positions(names, weights, layer, [k for k, _, _ in LAYERS])
    return dict(drift, layout=dict(positions=pos, layer=layer, labels=labels))


def write_all(out: Path, repo_name: str, result: dict, model, snippets: dict, base: str | None, top_n: int = 25,
              drift: dict | None = None, blobs: dict | None = None, run_info: dict | None = None,
              judge: dict | None = None):
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    findings = result["findings"]
    for f in findings:
        for e in f["evidence"]:
            e["url"] = link(base, e)
    (out / "results.json").write_text(json.dumps(result, indent=1, sort_keys=True))
    (out / "report.md").write_text(markdown(repo_name, result, top_n))
    if drift is None and (out / "drift.json").exists():
        try:
            drift = json.loads((out / "drift.json").read_text())
        except (OSError, ValueError):
            drift = None
    if drift is not None and "_dirs" not in drift and (out / "drift_dirs.json.gz").exists():
        try:  # drift's per-snapshot directory view (analysis/drift.py DIRS_FILE), mapped onto today's domains
            drift = dict(drift, _dirs=json.loads(gzip.decompress((out / "drift_dirs.json.gz").read_bytes())))
        except (OSError, ValueError):
            pass
    if blobs is None:
        blobs = getattr(snippets, "blobs", None)
    payload = build_payload(repo_name, result, model, snippets, base, drift, blobs, run_info, judge)
    if judge and (out / "selftest.json").exists():  # repojudge selftest output copied next to judge.json
        payload["selftest"] = json.loads((out / "selftest.json").read_text())
    fix_audit = load_fix_audit_view(out)   # repojudge fix-audit output copied next to results.json (js/judge/fix_audit.js)
    if fix_audit:
        payload["fix_audit"] = fix_audit
    fix_proof = load_fix_proof_view(out)   # repojudge fix-proof output, still for this judge run (js/judge/fix_proof.js)
    if fix_proof:
        payload["fix_proof"] = fix_proof
    (out / "index.html").write_text(render_html(payload))


def frontend_dir() -> Path:
    """The UI bundle folder: $REPOJUDGE_FRONTEND_DIR if set, else <repo root>/frontend (next to backend/)."""
    d = Path(os.environ[FRONTEND_ENV]) if os.environ.get(FRONTEND_ENV) else Path(__file__).resolve().parents[4] / "frontend"
    if not (d / "template.html").is_file():
        raise FileNotFoundError(f"frontend bundle not found at {d} (no template.html); set {FRONTEND_ENV} to the frontend/ folder")
    return d


def _ends_inside_template(line: str, inside: bool) -> bool:
    """Whether a JS line ends inside a multi-line template literal (quotes and // comments outside one are skipped)."""
    i, n = 0, len(line)
    while i < n:
        c = line[i]
        if c == "\\":
            i += 2
            continue
        if c == "`":
            inside = not inside
        elif not inside and c in "'\"":
            j = i + 1
            while j < n and line[j] != c:
                j += 2 if line[j] == "\\" else 1
            i = j
        elif not inside and line.startswith("//", i):
            break
        i += 1
    return inside


def compact_js(src: str) -> str:
    """Drop indentation, blank lines and full-line // comments; lines inside a multi-line template literal stay verbatim.
    Line breaks between kept lines stay, so automatic semicolon insertion is unchanged."""
    out, inside, block = [], False, False
    for line in src.splitlines():
        if block or (not inside and line.lstrip().startswith("/*")):
            s = line.strip()
            end = s.find("*/", 0 if block else 2)
            block = end < 0
            line = "" if block else s[end + 2:]  # whole-line /* block comments */ go; code after '*/' stays
            if not line.strip():
                continue
        if inside:
            out.append(line)
        else:
            s = line.strip()
            i = s.find(" //")
            if i > 0 and not any(q in s[:i] for q in "'\"`/"):
                s = s[:i].rstrip()  # trailing comment after plain code (no string/regex before it)
            if s and not s.startswith("//"):
                out.append(s)
        inside = _ends_inside_template(line, inside)
    return "\n".join(out)


# d4 "Quiet precision" layers come last so they win; one file per owner (base: chrome+overview, trace: evidence+code, tabs: findings/before-after/history).
CSS_FILES = ["style.css", "map.css", "d4/base.css", "d4/trace.css", "d4/tabs.css"]


def compact_css(src: str) -> str:
    """Drop /* comments */, indentation, blank lines and the spaces around { } ; , > and after ':' (never before ':',
    which would turn 'a :hover' into 'a:hover'). Our CSS has no '/*' and no such characters inside strings."""
    css = "\n".join(s for s in (l.strip() for l in re.sub(r"/\*.*?\*/", "", src, flags=re.S).splitlines()) if s)
    tight = lambda m: m.group(0) if m.group(0)[0] in "'\"" else (m.group(1) or ":")
    return re.sub(r"\"[^\"]*\"|'[^']*'|\s*([{};,>])\s*|:\s+", tight, css)


def render_html(payload: dict) -> str:
    frontend = frontend_dir()
    html = (frontend / "template.html").read_text()
    css = re.sub(r'url\("(fonts/[\w.-]+\.woff2)"\)', lambda m: "url(data:font/woff2;base64," + base64.b64encode((frontend / m[1]).read_bytes()).decode() + ")", (frontend / "tokens.css").read_text())
    html = html.replace("/*CSS*/", compact_css("\n".join([css] + [(frontend / f).read_text() for f in CSS_FILES])))
    html = html.replace("/*CYTOSCAPE*/", (frontend / "vendor" / "cytoscape.min.js").read_text())
    html = html.replace("/*APP*/", "\n".join(compact_js((frontend / n).read_text()) for n in APP_FILES) + "\nboot();")
    data = json.dumps(payload, separators=(",", ":"), sort_keys=True).replace("<", "\\u003c")
    return fill_static(html.replace("/*DATA*/null", data, 1), payload)


# ---------------------------------------------------------------- server-rendered verdict + Fix first (JS off, N12)

def _ff_findings(payload: dict) -> list[dict]:
    by = {f["id"]: f for f in payload.get("findings") or []}
    return [by[i] for i in payload.get("fix_first") or [] if i in by]


def _ff_name(f: dict) -> str:
    return f["evidence"][0]["file"].rsplit("/", 1)[-1] if f.get("evidence") else f["title"]


def static_verdict(payload: dict) -> str:
    """The one-line verdict shell.js draws at boot, as HTML for a reader without JavaScript."""
    ff = _ff_findings(payload)
    if not ff:
        return "No finding passed the checks for Fix first; the map and the Findings tab show what was measured."
    said = (payload.get("judge") or {}).get("verdict")
    return (f'Fix first: <b class="v-file">{_esc(_ff_name(ff[0]))}</b>.'
            + (f' <span class="v-said">{_esc(said.strip())}</span>' if isinstance(said, str) and said.strip() else ""))


def static_fix(payload: dict) -> str:
    """The Fix-first rows (file, why, effort) in report.fix_first order; app.js renderFix replaces them at boot."""
    rows = []
    for k, f in enumerate(_ff_findings(payload), 1):
        name = _ff_name(f)
        why = f["title"][len(name) + 2:] if f["title"].startswith(name + ": ") else f["title"]
        eff = f' <span class="fx-eff">Effort {_esc(str(f["effort"]))}</span>' if f.get("effort") else ""
        rows.append(f'<li data-fid="{_esc(f["id"])}"><span class="fx-n">{k}</span> <b class="fx-file">{_esc(name)}</b> '
                    f'<span class="fx-why">{_esc(why)}</span>{eff}</li>')
    return "".join(rows)


def fill_static(html: str, payload: dict) -> str:
    """Fill the template's <!--STATIC_VERDICT--> / <!--STATIC_FIX--> (last step: the payload escapes '<', so the
    comments occur only in the template)."""
    return html.replace("<!--STATIC_VERDICT-->", static_verdict(payload), 1).replace("<!--STATIC_FIX-->", static_fix(payload), 1)


def markdown(repo: str, result: dict, top_n: int) -> str:
    m = result["metrics"]
    lines = [f"# Quality report: {repo}", "",
             f"Commit `{m['head'][:12]}` · {m['n_files']} source files · {m['loc']} LOC · {m['n_functions']} functions · "
             f"{m['n_modules']} modules ({'adaptive' if not m['module_depth'] else 'dir depth ' + str(m['module_depth'])}) · {m['n_commits']} commits analysed", "",
             f"Import resolution: {m['imports_resolved_internal']} internal, {m['imports_unresolved']} external/unresolved.", ""]
    sc = result.get("scores")
    if sc:
        lines += [f"## Scores: overall {sc.get('overall')} — {PROV}", "",
                  "Fixed 0–100 formulas; whether to show a composite score at all is open (conflict C6).", "",
                  f"`{sc.get('formula', '')}`", ""]
        for dim, d in (sc.get("dimensions") or {}).items():
            v = d.get("score")
            lines.append(f"- **{dim}**: {'not measured' if v is None else v} — `{d.get('formula', '')}` "
                         f"({len(d.get('finding_ids') or [])} findings)")
        lines.append("")
    fs = result["findings"]
    lines += ["## Fix first", "", f"_{fix_rule(fix_n(result))}_", ""]
    lines += [fix_first_bullet(fs, i) for i in fix_first(fs)]
    lines += ["", f"## Top {min(top_n, len(fs))} findings (analysis order)", ""]
    for i, f in enumerate(fs[:top_n], 1):
        lines.append(f"### {i}. {f['title']}")
        sev = f" · severity {f['severity']}" if f.get("source") != "judge" else ""
        lines.append(f"`{f['kind']}` · {score_text(f)}{sev} · modules: {', '.join(f['modules'])}")
        lines.append("")
        lines.append("Facts: " + ", ".join(f"{k}={v}" for k, v in f["facts"].items() if k != "modules"))
        if f.get("rank_reason"):
            lines.append(f"\nWhy ranked here: {f['rank_reason']}")
        j = f.get("judgment")
        if j and j.get("status") == "ok":
            lines.append(f"\n> LLM judgment ({j.get('confidence')}): {j.get('judgment')}")
        elif j and j.get("status") == "skipped_no_code":
            lines.append("\n> Deterministic only: no code lines to judge for this kind of finding.")
        elif j:
            lines.append(f"\n> LLM judgment withheld ({j.get('status')}: {j.get('reason') or j.get('error') or ''}); "
                         "the facts above stand on their own.")
        for e in f["evidence"][:5]:
            loc = f"{e['file']}:{e['start']}-{e['end']}"
            lines.append(f"- [{loc}]({e['url']}) {e['why']}" if e.get("url") else f"- `{loc}` {e['why']}")
        lines.append("")
    lines.append(f"_{len(result['findings'])} findings total; full list in results.json._")
    return "\n".join(lines) + "\n"
