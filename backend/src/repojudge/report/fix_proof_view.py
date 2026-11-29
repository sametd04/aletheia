"""Fix Proof report payload (D.fix_proof, drawn by frontend/js/judge/fix_proof.js) from `repojudge fix-proof` output:
<out>/fix_proof.json + <out>/fix_proof/<id>/proof.json. A proof made for another commit or another judge run is stale
and dropped (the whole view when the index is stale). Heavy gate evidence and the LLM's edit sources are slimmed.
`embed_fix_proof_in_report` rewrites only that key of the payload in <out>/index.html (~1 s, no analysis)."""
from __future__ import annotations

import json
import re
from pathlib import Path

INDEX_FILE, PROOF_DIR = "fix_proof.json", "fix_proof"
LIST_CAP = 20                 # items per evidence list
STRING_CAP = 2_000            # characters per evidence string
DIFF_CAP = 120_000            # characters of the shown diff (accepted or last attempt) per finding
OTHER_DIFF_CAP = 40_000       # characters per earlier (rejected) attempt's diff
PAYLOAD_PREFIX = "const D = "
ATTEMPT_KEYS = ("n", "source", "prompt_sha", "summary", "moved", "gates", "failed_gate", "error", "usage")


def proof_dir_name(finding_id: str) -> str:
    """Folder of one finding's proof: the id with ':' -> '_' (file:0dc58104 -> file_0dc58104)."""
    return str(finding_id).replace(":", "_").replace("/", "_")


def load_fix_proof_view(out) -> dict | None:
    out = Path(out)
    index, judged = read_json(out / INDEX_FILE), read_json(out / "judge.json")
    if not index or not judged or not is_same_judge_run(index.get("b_sha"), index.get("judge_hash"), judged):
        return None
    by_finding = {}
    for row in index.get("proofs") or []:
        proof = read_json(out / str(row.get("dir") or f"{PROOF_DIR}/{proof_dir_name(row.get('id', ''))}") / "proof.json")
        if proof and is_same_judge_run((proof.get("repo") or {}).get("b_sha"), proof.get("judge_hash"), judged):
            by_finding[proof["finding"]["id"]] = slim_proof(proof)
    return dict(b_sha=index.get("b_sha"), judge_hash=index.get("judge_hash"), model=index.get("model"),
                summary=index.get("summary"), hash=index.get("hash"), by_finding=by_finding,
                not_attempted={x["id"]: x.get("reason") for x in index.get("not_attempted") or [] if x.get("id")},
                selftest=index.get("selftest"))


def is_same_judge_run(b_sha, judge_hash, judged: dict) -> bool:
    return bool(b_sha) and b_sha == (judged.get("b") or {}).get("sha") and judge_hash == judged.get("hash")


def slim_proof(proof: dict) -> dict:
    """proof.json minus edit sources and heavy evidence, plus `diff` = the accepted attempt's diff, else the last one's."""
    attempts = proof.get("attempts") or []
    shown = shown_attempt(proof)
    view = {k: v for k, v in proof.items() if k != "attempts"}
    view["attempts"] = [slim_attempt(a, DIFF_CAP if a is shown else OTHER_DIFF_CAP) for a in attempts]
    view["shown_attempt"] = shown.get("n") if shown else None
    view["diff"], view["diff_truncated"] = cap_text(shown.get("diff") if shown else None, DIFF_CAP)
    return view


def shown_attempt(proof: dict) -> dict | None:
    attempts = proof.get("attempts") or []
    n = proof.get("accepted_attempt")
    return next((a for a in attempts if a.get("n") == n), attempts[-1] if attempts else None)


def slim_attempt(attempt: dict, diff_cap: int) -> dict:
    a = {k: attempt.get(k) for k in ATTEMPT_KEYS if k in attempt}
    a["gates"] = [dict(g, evidence=slim_value(g.get("evidence") or {})) for g in attempt.get("gates") or []]
    a["summary"] = cap_text(attempt.get("summary"), STRING_CAP)[0]
    a["diff"], a["diff_truncated"] = cap_text(attempt.get("diff"), diff_cap)
    a["edits_n"] = len(attempt.get("edits") or [])
    return a


def slim_value(v, depth: int = 0):
    """Lists capped to LIST_CAP items (+ a "… N more" marker), strings to STRING_CAP characters, nesting to 4 levels."""
    if isinstance(v, str):
        return cap_text(v, STRING_CAP)[0]
    if isinstance(v, dict):
        return {k: slim_value(x, depth + 1) for k, x in v.items()} if depth < 4 else "…"
    if isinstance(v, (list, tuple)):
        items = [slim_value(x, depth + 1) for x in list(v)[:LIST_CAP]] if depth < 4 else []
        return items + ([f"… {len(v) - LIST_CAP} more"] if len(v) > LIST_CAP else [])
    return v


def cap_text(s, cap: int) -> tuple[str | None, bool]:
    """(text cut at the last line break before `cap`, whether it was cut)."""
    if s is None or len(s) <= cap:
        return s, False
    cut = s.rfind("\n", 0, cap)
    return s[: cut + 1 if cut > 0 else cap], True


def read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def embed_fix_proof_in_report(out) -> bool:
    """Put load_fix_proof_view(out) into <out>/index.html's payload (or remove a stale one); everything else in the
    payload stays as it is. False when there is no report to update."""
    from repojudge.report.render import render_html   # render.py imports this module: import late
    page = Path(out) / "index.html"
    payload = read_embedded_payload(page)
    if payload is None:
        return False
    view = load_fix_proof_view(out)
    if view:
        payload["fix_proof"] = view
    else:
        payload.pop("fix_proof", None)
    page.write_text(render_html(payload))
    return True


def read_embedded_payload(page: Path) -> dict | None:
    """The `const D = {...};` line of a rendered index.html (the same parse as scripts/rehtml.py)."""
    try:
        line = next((l for l in page.read_text().split("\n") if l.startswith(PAYLOAD_PREFIX)), None)
        return json.loads(line[len(PAYLOAD_PREFIX):].rstrip().rstrip(";")) if line else None
    except (OSError, ValueError):
        return None


def md(text, limit: int = 300) -> str:
    """LLM / repo text for markdown: one line, no links, images or HTML (same rule as llm/fix_plan.md)."""
    t = " ".join(str(text or "").split())[:limit]
    return re.sub(r"([\[\]<>!`*_|])", r"\\\1", t)


def render_fix_proof_md(view: dict | None) -> list[str]:
    """Markdown summary of D.fix_proof: one bullet per proof (verdict, size, cost), then the not-attempted ones."""
    if not view:
        return []
    s = view.get("summary") or {}
    lines = ["## Fix Proof", "",
             f"{s.get('attempted', 0)} attempted, {s.get('verified', 0)} verified, {s.get('rejected', 0)} rejected, "
             f"{s.get('not_attempted', 0)} not attempted (model {md(view.get('model'), 60)}, hash `{md(view.get('hash'), 20)}`). "
             "Tests not run.", ""]
    proofs = sorted(view.get("by_finding", {}).values(), key=lambda p: (p.get("finding") or {}).get("position") or 99)
    lines += [render_proof_bullet(p) for p in proofs]
    lines += [f"- {md(fid, 60)}: not attempted ({md(reason)})" for fid, reason in (view.get("not_attempted") or {}).items()]
    return lines + [""]


def render_proof_bullet(p: dict) -> str:
    f, v, cost = p.get("finding") or {}, p.get("verdict") or {}, p.get("cost") or {}
    files = (p.get("patch") or {}).get("files") or []
    size = f"{len(files)} files +{sum(x.get('added', 0) for x in files)} −{sum(x.get('removed', 0) for x in files)}" if files else "no patch"
    usd = f"${cost['usd']:.4f}" if cost.get("usd") is not None else "$–"
    shown = next((a for a in p.get("attempts") or [] if a.get("n") == p.get("shown_attempt")), {})
    why = f" AI summary: {md(shown.get('summary'))}" if shown.get("summary") else ""
    return (f"- #{f.get('position') or '?'} `{md(str(f.get('file') or f.get('id')).rsplit('/', 1)[-1], 80)}`: "
            f"**{md(v.get('label') or v.get('status'), 120)}** · {size} · {usd}.{why}")
