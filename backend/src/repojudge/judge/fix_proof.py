"""Fix Proof: an LLM writes a patch for one design finding; deterministic gates decide whether it may be shown.

    select_targets      which ranked findings v1 can prove (brain controller moves, Maven manifest fixes) and a
                        precise reason for every other one
    build_patch_packet  the only repo content the LLM sees: subject + target service source, members, rules
    prove_finding       packet -> up to 2 attempts (propose edits -> verify_edits through G1..G9) -> proof.json
    label_verdict       the label table of the contract (REJECTED / NO ANSWER / NOT VERIFIED / VERIFIED · level)
    hash_proof          sha256 over what decides the verdict (never cost, timing or usage)
Tier 0 (rule_divergence in a pom.xml) is deterministic: `insert_maven_dependency`, no LLM.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import subprocess
import time
import xml.etree.ElementTree as ET
from pathlib import Path

from repojudge.judge import fix_plan, whatif
from repojudge.judge import fix_proof_gates as gates
from repojudge.judge.fix_proof_types import (EDIT_OPS, GATES, LEVELS, VERSION, AfterState, Attempt, EditError, FileChange,
                                             Gate, Patch, ProofBase, ReportFn, no_report)

MAX_ATTEMPTS = 3
MAX_SUBJECT_LINES = 700
MAX_SERVICE_LINES = 500
MAX_HEADER_LINES = 160
MAX_PACKET_BYTES = 120_000
V1_MOVE_PACKET_BYTES = 60_000     # the brain-controller packet keeps v1's reduction (same prompt, same LLM cache key)
HASH_EXCLUDED_KEYS = frozenset({"seconds", "ms", "per_gate", "usage", "cost", "timing", "tool_version"})
L1_GATES = tuple(g for g, _, level in GATES if level == 1)
GATE_NAMES = {g: name for g, name, _ in GATES}
HARD_RULES = (
    "Answer with JSON only, in the edit schema (summary, edits, moved). Line numbers are the numbered lines shown (commit B).",
    "Change only the files in allowed_files; you may create at most one new file, in allowed_new_dir.",
    "Keep every endpoint's annotations and signature (name, parameters, parameter annotations, return type) exactly as "
    "they are; only method bodies may change. replace_method new_source starts at the signature line, never with '@'.",
    "Move code, do not delete it: every string literal and method call of the moved logic must reappear in the target.",
    "Add imports for every type the moved code uses; never write fully qualified type names inline.",
    "Do not add annotations (only @Override is allowed), @SuppressWarnings, NOSONAR or NOPMD.",
    "The service must not import web types (ResponseEntity, HttpStatus, HttpHeaders, servlet, web.bind.annotation): "
    "return domain or DTO values and keep HTTP responses in the controller.",
    "Never change tests, build files, resources or CI configuration.",
)
NOT_CHECKED_ALWAYS = ("behaviour: no test was run",)


# ------------------------------------------------------------------ target selection

def select_targets(base: ProofBase, finding_ids: list[str], top: int) -> tuple[list[dict], list[dict]]:
    """(eligible findings, not attempted rows {id, title, position, reason}) from the ranked findings of judge.json.
    Every finding whose subject is a Java / TypeScript source at B and whose kind has a structural form is eligible."""
    ranked = sorted(base.judged.get("findings") or [], key=lambda f: (f.get("position") is None, f.get("position") or 0))
    by_id = {f["id"]: f for f in ranked}
    candidates = [by_id[i] for i in finding_ids if i in by_id] if finding_ids else ranked[:max(0, top)]
    eligible, skipped = [], [dict(id=i, title="", position=None, reason="not a ranked finding of this judge run")
                             for i in finding_ids if i not in by_id]
    for f in candidates:
        reason = explain_ineligible(base, f)
        if reason is None:
            eligible.append(f)
        else:
            skipped.append(dict(id=f["id"], title=f.get("title", ""), position=f.get("position"), reason=reason))
    return eligible, skipped


def explain_ineligible(base: ProofBase, finding: dict) -> str | None:
    """None when a patch can be attempted and re-checked for this finding, else the precise reason it cannot."""
    kind = finding.get("kind")
    if kind == "rule_divergence":
        return explain_manifest_fix_ineligible(base, finding)
    if gates.pick_strategy(finding) is None:
        return explain_unsupported_kind(finding)
    subject_problem = explain_subject_unusable(base, finding)
    if subject_problem:
        return subject_problem
    if kind in ("brain_controller", "promiscuous_controller"):
        return explain_controller_ineligible(base, finding)
    return None


def explain_subject_unusable(base: ProofBase, finding: dict) -> str | None:
    kind, path = finding.get("kind"), gates.subject_file(finding)
    if not path:
        return f"{kind}: the finding names no subject file"
    if not gates.is_patchable_path(path):
        return f"{kind}: {Path(path).name} is not Java or TypeScript source, so no edit can be applied and re-checked"
    if path not in base.snap.blobs or path not in base.snap.files:
        return f"{kind}: {Path(path).name} is missing at B or not a parsed source (binary or over the size limit)"
    return None


def list_methods_to_move(base: ProofBase, finding: dict) -> list[dict]:
    """The what-if's methods (most complex first until the metric is under the bar), with span and complexity:
    brain controller -> under the controller WMC bar, god class -> under the god-class bar."""
    path = gates.subject_file(finding)
    sf = base.snap.files.get(path)
    need = measure_complexity_to_move(base, finding)
    if sf is None or need is None:
        return []
    picked, _moved = whatif.methods_to_extract(base.snap, path, need)
    ordered = sorted(sf.functions, key=lambda fn: (-fn.ccn, fn.name, fn.start))[:len(picked)]
    return [dict(name=fn.name.rsplit("::", 1)[-1], start=fn.start, end=fn.end, cc=fn.ccn) for fn in ordered]


def measure_complexity_to_move(base: ProofBase, finding: dict) -> int | None:
    kind = finding.get("kind")
    if kind == "brain_controller":
        fx = gates.card_facts(finding, "brain_controller")
        bar = math.floor(fx.get("bar", base.bars.get("controller_wmc", 0)))
        return fx["wmc"] - bar if fx.get("wmc") is not None else None
    if kind == "god_class":
        fx = gates.card_facts(finding, "god_class")
        return fx["wmc"] - (gates.GOD_CLASS_WMC - 1) if fx.get("wmc") is not None else None
    return None


def explain_controller_ineligible(base: ProofBase, finding: dict) -> str | None:
    path = gates.subject_file(finding)
    c = base.snap.classes.get(path)
    if c is None or c.kind != "controller":
        return (f"{finding.get('kind')}: {Path(str(path)).name} is not a production controller at B, so the fix "
                "cannot be re-checked")
    return None


def explain_manifest_fix_ineligible(base: ProofBase, finding: dict) -> str | None:
    fx = gates.card_facts(finding, "rule_divergence")
    manifest, rule = str(fx.get("manifest") or ""), str(fx.get("rule") or "")
    if not manifest.endswith("pom.xml"):
        return "rule_divergence: only Maven manifests (pom.xml) are fixed deterministically; this rule needs code or package.json changes"
    if not rule.startswith("transitive-only"):
        return f"rule_divergence: only undeclared Maven dependencies are fixed deterministically, not '{rule.split(':', 1)[0]}'"
    if find_maven_unit(base, fx.get("target_module")) is None:
        return f"rule_divergence: the target module {fx.get('target_module')} has no pom.xml in this repo"
    return None


def explain_unsupported_kind(finding: dict) -> str:
    kind = finding.get("kind")
    if kind == "modularity_violation":
        return ("modularity_violation: a hidden co-change between files of two modules, measured only in git history; it "
                "has no structural form a patch could remove or the import graph could show, and the history cannot be "
                "re-measured until new commits exist")
    if kind == "spreading_module":
        return "spreading_module: measured only in git history (how far a module's changes spread); no structural form to re-check"
    if kind == "package_cycle":
        return "package_cycle: cutting a module dependency cycle touches many modules at once; no single subject to re-check"
    return f"{kind}: no structural refactoring recipe for this kind"


# ------------------------------------------------------------------ the packet the LLM sees

STRATEGY_TEXT = {
    "move_method": (
        "move_method: move the business logic of methods_to_move from {name} into {target}. The controller keeps a thin "
        "endpoint (same annotations and signature) that delegates; HTTP concerns stay in the controller, the service "
        "returns domain or DTO values."),
    "split_controller": (
        "split_controller: split {name} into {parts} controllers by route group (cohesive URL prefixes). Move whole "
        "endpoint methods (annotations, signature and body unchanged) with delete_method in {name} and create_file for "
        "each new controller in the same package. A new controller repeats the class-level annotations of {name} "
        "(@RestController, @RequestMapping base path, profile and security annotations) and injects through its "
        "constructor only the services its endpoints use. Every endpoint exists exactly once afterwards (same HTTP "
        "method + full path). Every controller ends with <= 10 routes and <= 3 injected services."),
    "extract_class": (
        "extract_class: create one or more new classes in the same package (create_file) holding the bodies of "
        "methods_to_move and the private helpers only they use. Keep each public method of {name} as a one-line "
        "delegate (complexity 1) so callers do not change; inject the new class through the constructor with the same "
        "role annotation as {name}. {name} must end with WMC <= {wmc_bar} and so must every new class."),
    "split_module": (
        "split_module: move groups of related functions of {name} into new sibling modules (create_file, .ts) and "
        "re-export them from {name} (`export {{ a, b }} from './x';`) so importers do not change. Every module ends with "
        "a WMC (sum of function complexity) <= {wmc_bar}."),
    "extract_interface": (
        "extract_interface: create a stable interface in a new file next to {name} (create_file) that declares only what "
        "the listed dependents use from {name}. Java: make {name} implement / extend it (for a class of static helpers, "
        "a small instance facade class instead); TypeScript: an interface / type module the dependents import (it must "
        "define the types, not `export * from` {name}: the import graph follows re-exports). Then change each listed "
        "dependent you touch to import and use the new type instead of {name} (fields, parameters, variables, imports); "
        "calls stay as they are. Every dependent you change must stop importing {name}. {name}'s behaviour does not change."),
}
COMMON_RULES = (
    "Answer with JSON only, in the edit schema (summary, edits, moved). Line numbers are the numbered lines shown (commit B).",
    "Change only allowed_files; create at most allowed_new_files.count new files, each inside allowed_new_files.dirs "
    "(the subject's package, a sub-package or a sibling package).",
    "Keep every endpoint's annotations and signature (name, parameters, parameter annotations, return type) exactly as "
    "they are; replace_method new_source starts at the signature line, never with an annotation.",
    "Move code, do not delete it: every string literal and method call of the moved logic must reappear after the patch.",
    "Add imports for every type the moved code uses; never write fully qualified type names inline.",
    "Do not add annotations (only @Override; a new class may repeat the subject's class-level and role annotations), "
    "no @SuppressWarnings, NOSONAR, NOPMD, eslint-disable or @ts-ignore.",
    "Never change tests, build files, resources or CI configuration.",
)
MOVE_RULES = ("The service must not import web types (ResponseEntity, HttpStatus, HttpHeaders, servlet, web.bind.annotation): "
              "return domain or DTO values and keep HTTP responses in the controller.",)
MAX_RELATED_LINES = 400
MAX_SPLIT_SUBJECT_LINES = 1600


def build_patch_packet(base: ProofBase, finding: dict) -> dict:
    """Everything the LLM may use for one finding, and nothing else of the repo."""
    if gates.is_manifest_fix(finding):
        return build_manifest_packet(base, finding)
    if finding.get("kind") == "brain_controller":
        return build_move_packet(base, finding)
    return build_refactor_packet(base, finding)


def build_common_packet(base: ProofBase, finding: dict, subject_source: str, related: list[dict]) -> dict:
    """The fields every strategy shares: subject, strategy paragraph, scope, related files, success criteria."""
    snap, subject = base.snap, gates.subject_file(finding)
    scope = gates.build_allowed_scope(base, finding)
    wi = finding.get("what_if") or {}
    return dict(
        finding_id=finding["id"], title=finding.get("title", ""), kind=finding.get("kind"),
        strategy=dict(name=scope.strategy, text=describe_strategy(base, finding, scope)),
        language=describe_language(subject),
        detectors=gates.card_detectors(finding), facts=finding.get("facts") or {},
        what_if=dict(action=wi.get("action", ""), effect=wi.get("effect", "")),
        subject_file=subject, subject_source=subject_source,
        members=fix_plan.member_list(subject, snap), imports=fix_plan.import_list(subject, snap),
        allowed_files=scope.allowed_files,
        allowed_new_files=dict(count=scope.max_new_files, dirs=scope.allowed_new_dirs),
        caps=dict(files=scope.max_files, new_files=scope.max_new_files, changed_lines=scope.max_changed_lines),
        related=related, success=build_success_criteria(base, finding),
        edit_ops=list(EDIT_OPS), rules=list(COMMON_RULES))


def describe_language(path: str | None) -> str:
    return "typescript" if gates.is_typescript_path(path) else "java"


def describe_strategy(base: ProofBase, finding: dict, scope) -> str:
    action = (finding.get("what_if") or {}).get("action", "")
    m = re.search(r"into (\d+) (?:controllers|classes)", action)
    text = STRATEGY_TEXT.get(scope.strategy, "{name}: " + action)
    return text.format(name=Path(str(gates.subject_file(finding))).name, target=scope.target_service,
                       parts=m.group(1) if m else 2, wmc_bar=gates.GOD_CLASS_WMC - 1)


def build_success_criteria(base: ProofBase, finding: dict) -> dict:
    """The exact measured numbers the re-analysis will check (G3), per kind."""
    kind, subject = finding.get("kind"), gates.subject_file(finding)
    c = base.snap.classes.get(subject)
    if kind == "brain_controller":
        fx = gates.card_facts(finding, kind)
        bar = math.floor(fx.get("bar", base.bars.get("controller_wmc", 0)))
        return dict(metric="wmc", before=fx.get("wmc"), must_reach=bar, bar=round(float(base.bars.get("controller_wmc", 0)), 1),
                    check="the controller's WMC (sum of method complexity) is <= must_reach; no new brain controller")
    if kind == "promiscuous_controller":
        fx = gates.card_facts(finding, kind)
        return dict(metric="routes / injected services", before=dict(routes=fx.get("routes"), services=fx.get("services")),
                    must_reach=dict(routes=10, services=3),
                    check="every controller (the subject and each new one) has <= 10 routes and <= 3 injected services; "
                          "every endpoint exists exactly once")
    if kind == "god_class":
        fx = gates.card_facts(finding, kind)
        return dict(metric="wmc", before=fx.get("wmc"), must_reach=gates.GOD_CLASS_WMC - 1, fan_out=fx.get("fan_out"),
                    check=f"the subject's WMC < {gates.GOD_CLASS_WMC} (or fan-out <= 5) and no new class reaches WMC "
                          f"{gates.GOD_CLASS_WMC} with fan-out > 5")
    if gates.is_history_kind(kind):
        listed = gates.list_listed_dependents(base, finding)
        return dict(metric="listed dependents importing the new interface", before=0, listed=listed,
                    check=f"every listed dependent you change stops importing {Path(str(subject)).name} and imports the "
                          f"new interface file instead; at least one does (co-change history itself is not re-measured)")
    if kind == "layer_leak":
        return dict(metric="web type imports", before=len(getattr(c, "http_types", []) or []), must_reach=0,
                    check="the service imports no HTTP / web types")
    if kind == "meddling_service":
        return dict(metric="persistence API imports", before=len(getattr(c, "persistence_api", []) or []), must_reach=0,
                    check="the service imports no JPA / JDBC / Hibernate query API")
    if kind == "fat_repository":
        return dict(metric="entities per repository", before=len(getattr(c, "entities", []) or []), must_reach=1,
                    check="every repository depends on at most one entity type")
    if kind == "brain_repository":
        return dict(metric="@Query complexity", before=getattr(c, "query_complexity", None),
                    must_reach=math.floor(base.bars.get("repository_query", 0)), check="@Query SQL tokens <= must_reach")
    return dict(check="the finding is gone on re-analysis")


def build_move_packet(base: ProofBase, finding: dict) -> dict:
    """The v1 brain-controller packet, byte for byte (its prompt and LLM cache key stay the same; llm/fix_patch reads
    a packet without `strategy` as move_method)."""
    snap, subject = base.snap, gates.subject_file(finding)
    scope = gates.build_allowed_scope(base, finding)
    methods = list_methods_to_move(base, finding)
    fx = gates.card_facts(finding, "brain_controller")
    wi = finding.get("what_if") or {}
    service = scope.target_service_path
    packet = dict(
        finding_id=finding["id"], title=finding.get("title", ""), kind=finding.get("kind"),
        detectors=gates.card_detectors(finding), facts=finding.get("facts") or {},
        what_if=dict(action=wi.get("action", ""), effect=wi.get("effect", "")),
        subject_file=subject, subject_source=build_numbered_source(snap, subject, MAX_SUBJECT_LINES, methods),
        members=fix_plan.member_list(subject, snap), imports=fix_plan.import_list(subject, snap),
        target_service=scope.target_service, target_service_file=service,
        target_service_source=build_numbered_source(snap, service, MAX_SERVICE_LINES, []) if service else None,
        target_service_imports=fix_plan.import_list(service, snap) if service else [],
        allowed_files=scope.allowed_files,
        allowed_new_dir=next((d for d in scope.allowed_new_dirs if d.endswith("/service")), scope.allowed_new_dirs[0]),
        bar=round(float(base.bars.get("controller_wmc", 0)), 1), wmc=fx.get("wmc"),
        wmc_must_reach=math.floor(fx.get("bar", base.bars.get("controller_wmc", 0))),
        methods_to_move=methods, edit_ops=list(EDIT_OPS), rules=list(HARD_RULES))
    return fit_packet_sources(packet, snap, subject, service, methods)


def build_refactor_packet(base: ProofBase, finding: dict) -> dict:
    """split_controller / extract_class / split_module / extract_interface / layer moves: the subject (full when it
    fits), the related files reduced to what the fix needs, the strategy and the measured success criteria."""
    snap, subject = base.snap, gates.subject_file(finding)
    methods = list_methods_to_move(base, finding)
    related = build_related_sources(base, finding)
    packet = build_common_packet(base, finding, build_numbered_source(snap, subject, MAX_SPLIT_SUBJECT_LINES, methods),
                                 related)
    if methods:
        packet["methods_to_move"] = methods
    if finding.get("kind") in ("layer_leak", "meddling_service"):
        packet["rules"] = list(COMMON_RULES + MOVE_RULES)
    return fit_refactor_packet(packet, base, finding, methods)


def build_related_sources(base: ProofBase, finding: dict, exclude: set | None = None) -> list[dict]:
    """[{file, role, source}]: services as header + constructor, dependents as imports + the lines using the subject."""
    subject = gates.subject_file(finding)
    out = []
    for row in gates.list_related_files(base, finding):
        if row["path"] in (exclude or set()):
            continue
        if row["role"] == "dependent":
            source = build_usage_source(base.snap, row["path"], subject)
        else:
            source = build_numbered_source(base.snap, row["path"], MAX_RELATED_LINES, [])
        out.append(dict(file=row["path"], role=row["role"], source=source))
    return out


def fit_refactor_packet(packet: dict, base: ProofBase, finding: dict, methods: list[dict]) -> dict:
    """Over the size cap: related sources to header only, then the subject to header + methods to move (or, for an
    interface extraction, the subject's members the dependents call)."""
    snap, subject = base.snap, gates.subject_file(finding)
    if is_packet_too_large(packet):
        for row in packet["related"]:
            if row["role"] != "dependent":
                row["source"] = build_numbered_source(snap, row["file"], 0, [])
    if is_packet_too_large(packet):
        keep = methods or list_members_used_by_dependents(base, finding)
        packet["subject_source"] = build_numbered_source(snap, subject, 0, keep)
    if is_packet_too_large(packet):
        packet["related"] = packet["related"][:max(1, len(packet["related"]) // 2)]
    return packet


def list_members_used_by_dependents(base: ProofBase, finding: dict) -> list[dict]:
    """Subject functions whose name the listed dependents call (span for the reduced subject source)."""
    snap, subject = base.snap, gates.subject_file(finding)
    called = set()
    for dep in gates.list_listed_dependents(base, finding):
        called.update(gates.CALL_NAME.findall(gates.decode(snap.blobs.get(dep))))
    fns = snap.files[subject].functions if subject in snap.files else []
    return [dict(name=fn.name.rsplit("::", 1)[-1], start=fn.start, end=fn.end, cc=fn.ccn) for fn in fns
            if fn.name.rsplit("::", 1)[-1] in called][:40]


def build_usage_source(snap, path: str, subject: str) -> str:
    """A dependent reduced to its imports and the lines that use the subject (its type name or the names it imports
    from the subject), with B's line numbers."""
    if path not in snap.blobs:
        return ""
    lines = snap.blobs[path].decode("utf-8", "replace").split("\n")
    names = list_subject_names(snap, path, subject)
    pattern = re.compile(r"(?<![\w$])(" + "|".join(re.escape(n) for n in sorted(names)) + r")(?![\w$])") if names else None
    keep = [(1, min(len(lines), 3))]
    spans = list_function_spans(snap, path)
    for i, ln in enumerate(lines, start=1):
        s = ln.strip()
        if s.startswith(("import ", "package ")):
            keep.append((i, i))
        elif pattern and pattern.search(ln):
            keep.append(find_enclosing_span(spans, i))
    keep.append((len(lines), len(lines)))
    ranges = merge_ranges(keep)
    if sum(b - a + 1 for a, b in ranges) > MAX_RELATED_LINES:      # too much: back to the usage lines alone
        ranges = merge_ranges([(a, b) for a, b in keep if b - a < 3 or a == 1])
    if sum(b - a + 1 for a, b in ranges) > MAX_RELATED_LINES:
        ranges = ranges[:MAX_RELATED_LINES]
    return render_numbered_lines(lines, ranges)


def list_function_spans(snap, path: str) -> list[tuple[int, int]]:
    sf = snap.files.get(path)
    return sorted((fn.start, fn.end) for fn in (getattr(sf, "functions", None) or []))


def find_enclosing_span(spans: list[tuple[int, int]], line: int) -> tuple[int, int]:
    """The innermost function span holding `line` (so the model can replace that method whole), else the line."""
    inside = [(a, b) for a, b in spans if a <= line <= b]
    return min(inside, key=lambda ab: ab[1] - ab[0]) if inside else (line, line)


def list_subject_names(snap, path: str, subject: str) -> set[str]:
    """Identifiers through which `path` uses `subject`: the Java type name, or the TypeScript names imported from it."""
    names = {Path(subject).stem} if subject.endswith(".java") else set()
    sf = snap.files.get(path)
    stem = Path(subject).name.rsplit(".", 1)[0]
    exported = set(getattr(getattr(snap.files.get(subject), "exports", None), "local", None) or ())
    for (raw, line), imported in (getattr(sf, "import_names", None) or {}).items():
        idents = {n for n in (imported or ()) if isinstance(n, str) and n.isidentifier()}
        if raw.rsplit("/", 1)[-1].split(".")[0] == stem.split(".")[0] or raw.endswith("/" + stem) or raw.endswith(stem):
            names.update(idents)
        else:
            names.update(idents & exported)    # imported through a barrel (index.ts / package name)
    return names


def fit_packet_sources(packet: dict, snap, subject: str, service: str | None, methods: list[dict]) -> dict:
    """Over the size cap: cut the subject to header + constructor + methods to move, then the service to header +
    constructor (line numbers stay B's; omitted ranges are marked)."""
    if measure_packet_bytes(packet) > V1_MOVE_PACKET_BYTES:
        packet["subject_source"] = build_numbered_source(snap, subject, 0, methods)
    if measure_packet_bytes(packet) > V1_MOVE_PACKET_BYTES and service:
        packet["target_service_source"] = build_numbered_source(snap, service, 0, [])
    return packet


def build_manifest_packet(base: ProofBase, finding: dict) -> dict:
    fx = gates.card_facts(finding, "rule_divergence")
    return dict(finding_id=finding["id"], title=finding.get("title", ""), kind="rule_divergence", facts=fx,
                what_if=finding.get("what_if") or {}, subject_file=fx.get("manifest"), allowed_files=[fx.get("manifest")],
                fix="declare the dependency deterministically (no LLM)",
                strategy=dict(name="declare_dependency", text="declare the dependency deterministically (no LLM)"),
                related=[], success=dict(metric="divergences", before=1, must_reach=0))


def build_numbered_source(snap, path: str | None, max_lines: int, keep_methods: list[dict]) -> str:
    """'  12| code' lines; a longer file keeps the header (package, imports, fields), the constructor and the methods
    to move, with the omitted ranges marked."""
    if not path or path not in snap.blobs:
        return ""
    lines = snap.blobs[path].decode("utf-8", "replace").split("\n")
    if len(lines) <= max_lines:
        return render_numbered_lines(lines, [(1, len(lines))])
    return render_numbered_lines(lines, list_kept_ranges(snap, path, lines, keep_methods))


def list_kept_ranges(snap, path: str, lines: list[str], keep_methods: list[dict]) -> list[tuple[int, int]]:
    functions = sorted(snap.files[path].functions, key=lambda fn: fn.start) if path in snap.files else []
    first = functions[0].start - 1 if functions else len(lines)
    ranges = [(1, min(first, MAX_HEADER_LINES))]
    stem = Path(path).stem
    for fn in functions:
        if fn.name.rsplit("::", 1)[-1] == stem:
            ranges.append((max(1, fn.start - 3), fn.end))
    for m in keep_methods:
        ranges.append((max(1, m["start"] - 4), m["end"]))
    ranges.append((len(lines), len(lines)))
    return merge_ranges(ranges)


def merge_ranges(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for a, b in sorted(ranges):
        if out and a <= out[-1][1] + 1:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def render_numbered_lines(lines: list[str], ranges: list[tuple[int, int]]) -> str:
    width = len(str(len(lines)))
    out, last = [], 0
    for a, b in ranges:
        if a > last + 1:
            out.append(f"{'':>{width}}  ... (lines {last + 1}-{a - 1} omitted)")
        out += [f"{i:>{width}}| {lines[i - 1]}" for i in range(a, b + 1)]
        last = b
    return "\n".join(out)


def measure_packet_bytes(packet: dict) -> int:
    return len(json.dumps(packet, sort_keys=True, default=str).encode("utf-8"))


def is_packet_too_large(packet: dict) -> bool:
    return measure_packet_bytes(packet) > MAX_PACKET_BYTES


# ------------------------------------------------------------------ proving one finding

def prove_finding(base: ProofBase, finding: dict, usage, cache_dir: Path, max_attempts: int = MAX_ATTEMPTS,
                  proposer=None, report: ReportFn = no_report, replay_edits=None) -> dict:
    """Packet -> attempts (propose edits, verify through the gates, retry with the first failed gate) -> proof.json."""
    started = time.monotonic()
    packet = build_patch_packet(base, finding)
    report("packet", dict(finding=finding["id"], bytes=measure_packet_bytes(packet)))
    if is_packet_too_large(packet):
        return build_not_attempted_proof(base, finding, f"packet too large ({measure_packet_bytes(packet) // 1000} KB > "
                                         f"{MAX_PACKET_BYTES // 1000} KB)", started)
    attempts, timings = run_attempts(base, finding, packet, usage, cache_dir, max_attempts, proposer, report, replay_edits)
    proof = build_proof(base, finding, attempts, started, timings)
    proof["proof_hash"] = hash_proof(proof)
    return proof


def run_attempts(base: ProofBase, finding: dict, packet: dict, usage, cache_dir: Path, max_attempts: int, proposer,
                 report: ReportFn, replay_edits) -> tuple[list[Attempt], dict[int, dict]]:
    attempts: list[Attempt] = []
    timings: dict[int, dict] = {}
    feedback = None
    for n in range(1, max(1, max_attempts) + 1):
        report("llm", dict(finding=finding["id"], attempt=n, retry=feedback is not None))
        attempt = propose_edits(base, finding, packet, feedback, n, usage, cache_dir, proposer, replay_edits)
        attempts.append(attempt)
        if not attempt.edits:
            if not can_retry_no_answer(attempt, n, max_attempts):
                break
            feedback = build_no_answer_feedback(attempt)
            continue
        timings[n] = verify_edits(base, finding, attempt, report)
        if attempt.is_verified() or not can_retry(attempt, n, max_attempts, replay_edits):
            break
        feedback = build_feedback(attempt)
    return attempts, timings


def can_retry_no_answer(attempt: Attempt, n: int, max_attempts: int) -> bool:
    """An LLM answer that was cut off, unreadable or empty counts as an attempt and is retried with its problem as
    feedback; no key, budget and network errors are not retried; a model that says "impossible:" is believed."""
    problem = (attempt.usage or {}).get("problem")
    return (n < max_attempts and attempt.source == "llm" and problem is not None
            and not is_declared_impossible(attempt))


def is_declared_impossible(attempt: Attempt) -> bool:
    return (attempt.summary or "").strip().lower().startswith("impossible")


def build_no_answer_feedback(attempt: Attempt) -> dict:
    from repojudge.llm import fix_patch
    return fix_patch.build_no_answer_feedback((attempt.usage or {}).get("problem"), attempt.error, attempt.summary)


def can_retry(attempt: Attempt, n: int, max_attempts: int, replay_edits) -> bool:
    """Only an LLM attempt that failed a gate is retried (deterministic and replayed edits would repeat themselves)."""
    is_replay_list = isinstance(replay_edits, list) and len(replay_edits) > n
    return n < max_attempts and attempt.failed_gate() is not None and (attempt.source == "llm" or is_replay_list)


def build_feedback(attempt: Attempt) -> dict:
    from repojudge.llm import fix_patch
    first = attempt.failed_gate()
    more = [g.to_json() for g in attempt.gates if g.is_failed() and g.id != first.id]
    return fix_patch.build_retry_feedback(attempt.edits, first.to_json(), more)


def propose_edits(base: ProofBase, finding: dict, packet: dict, feedback: dict | None, n: int, usage, cache_dir: Path,
                  proposer, replay_edits) -> Attempt:
    if replay_edits is not None:
        return build_replay_attempt(replay_edits, n)
    if gates.is_manifest_fix(finding):
        return build_pom_attempt(base, finding, n)
    return request_llm_attempt(packet, feedback, n, usage, cache_dir, proposer)


def build_replay_attempt(replay_edits, n: int) -> Attempt:
    """Stored edits: a dict {edits, summary, moved, source?} or a list of them (one per attempt)."""
    stored = replay_edits[min(n, len(replay_edits)) - 1] if isinstance(replay_edits, list) else replay_edits
    stored = stored if isinstance(stored, dict) else dict(edits=list(stored or []))
    return Attempt(n, stored.get("source", "replay"), list(stored.get("edits") or []), stored.get("summary", ""),
                   list(stored.get("moved") or []), error=None if stored.get("edits") else "no stored edits")


def request_llm_attempt(packet: dict, feedback: dict | None, n: int, usage, cache_dir: Path, proposer) -> Attempt:
    from repojudge.llm import fix_patch
    request = proposer or fix_patch.request_edits
    reply, meta = request(packet, feedback, usage, cache_dir)
    meta = meta or {}
    edits, summary, moved, errors = fix_patch.parse_edits(reply) if reply is not None else ([], "", [], [])
    error = meta.get("error") or (None if edits else ("; ".join(errors) if errors else fix_patch.NO_EDITS))
    problem = meta.get("problem") if meta.get("error") else (
        None if edits else fix_patch.classify_no_answer(error, reply is not None))
    attempt_usage = dict(meta.get("usage") or {}, cache_hit=bool(meta.get("cache_hit")), model=meta.get("model"),
                         schema_errors=list(errors or []), problem=problem)
    return Attempt(n, "llm", edits, summary, moved, prompt_sha=meta.get("prompt_sha"), usage=attempt_usage, error=error)


def build_pom_attempt(base: ProofBase, finding: dict, n: int) -> Attempt:
    fx = gates.card_facts(finding, "rule_divergence")
    unit = find_maven_unit(base, fx.get("target_module"))
    manifest = fx["manifest"]
    pom = read_git_blob(base.repo, base.b_sha, manifest) or b""
    edit = dict(op="add_maven_dependency", file=manifest, group_id=read_maven_group_id(base, unit),
                artifact_id=fx["target_module"], version=pick_dependency_version(pom, read_maven_group_id(base, unit)))
    return Attempt(n, "deterministic", [edit], f"declare {fx['target_module']} in {manifest}", [])


def find_maven_unit(base: ProofBase, name: str | None):
    units = getattr(base.manifests, "units", None) or []
    return next((u for u in units if u.name == name), None)


def read_git_blob(repo: str, sha: str, path: str) -> bytes | None:
    r = subprocess.run(["git", "-C", repo, "show", f"{sha}:{path}"], capture_output=True)
    return r.stdout if r.returncode == 0 else None


def read_maven_group_id(base: ProofBase, unit) -> str:
    """groupId of the target module's pom (inherited from <parent> when the pom does not set one)."""
    text = read_git_blob(base.repo, base.b_sha, unit.manifest) if unit else None
    try:
        root = ET.fromstring(text or b"")
    except ET.ParseError:
        return ""
    for el in root.iter():
        el.tag = el.tag.rsplit("}", 1)[-1]
    return (root.findtext("groupId") or root.findtext("./parent/groupId") or "").strip()


def pick_dependency_version(pom: bytes, group_id: str) -> str | None:
    """No <version> when the pom's other in-repo dependencies omit it (managed by the parent), else ${project.version}."""
    try:
        root = ET.fromstring(pom)
    except ET.ParseError:
        return None
    for el in root.iter():
        el.tag = el.tag.rsplit("}", 1)[-1]
    same_group = [d for d in root.findall("./dependencies/dependency") if (d.findtext("groupId") or "").strip() == group_id]
    return "${project.version}" if same_group and all(d.find("version") is not None for d in same_group) else None


# ------------------------------------------------------------------ verification through the gates

def verify_edits(base: ProofBase, finding: dict, attempt: Attempt, report: ReportFn = no_report) -> dict:
    """apply -> G1 G2 -> overlay re-analysis -> G3 G4 G6 G7 -> G5 -> G8 -> G9; sets attempt.patch and attempt.gates,
    returns the seconds per gate."""
    timing: dict[str, float] = {}
    report("apply", dict(attempt=attempt.n, edits=len(attempt.edits)))
    patch, edit_error = apply_attempt_edits(base, finding, attempt)
    attempt.patch = patch
    found = [timed(timing, "G1", gates.check_applies, base, finding, patch, attempt.edits, edit_error)]
    if found[0].is_passed():
        found.append(timed(timing, "G2", gates.check_scope, base, finding, patch))
    if not all(g.is_passed() for g in found):
        attempt.gates = complete_with_blocked(found)
        return timing
    report("reanalyze", dict(attempt=attempt.n, files=len(patch.changes)))
    found += check_structure_after(base, finding, patch, timing)
    report("jdt", dict(attempt=attempt.n))
    found.append(timed(timing, "G5", gates.check_source_compile, base, finding, patch))
    if is_ready_for_build(found):
        report("gradle", dict(attempt=attempt.n))
        found.append(timed(timing, "G8", gates.check_project_build, base, patch))
    else:
        found.append(gates.build_blocked_gate("G8", first_unpassed_gate(found)))
    found.append(gates.list_tests_not_run(base, finding))
    attempt.gates = found
    return timing


def apply_attempt_edits(base: ProofBase, finding: dict, attempt: Attempt) -> tuple[Patch | None, EditError | None]:
    try:
        if gates.is_manifest_fix(finding):
            return build_pom_patch(base, attempt.edits), None
        from repojudge.judge import patch_apply
        return patch_apply.apply_edits(base.snap.blobs, attempt.edits), None
    except EditError as e:
        return None, e


def build_pom_patch(base: ProofBase, edits: list[dict]) -> Patch:
    from repojudge.judge import patch_apply
    if len(edits) != 1 or edits[0].get("op") != "add_maven_dependency":
        raise EditError("a manifest fix is exactly one add_maven_dependency edit", 0)
    e = edits[0]
    before = read_git_blob(base.repo, base.b_sha, e["file"])
    if before is None:
        raise EditError(f"{e['file']} does not exist at B", 0)
    after = patch_apply.insert_maven_dependency(before, e["group_id"], e["artifact_id"], e.get("version"))
    changes = {e["file"]: FileChange(e["file"], before, after)}
    return Patch(changes, patch_apply.build_unified_diff(changes))


def check_structure_after(base: ProofBase, finding: dict, patch: Patch, timing: dict) -> list[Gate]:
    """G3 G4 G6 G7 on the re-analysed snapshot; a crashing re-analysis fails G3 and blocks the rest."""
    try:
        t0 = time.monotonic()
        after = build_after_state(base, patch)
        timing["reanalyze"] = round(time.monotonic() - t0, 3)
    except Exception as e:  # noqa: BLE001 - a re-analysis failure must reject the patch, not crash the run
        failed = Gate.make("G3", "failed", f"Re-analysis of the patched snapshot failed: {type(e).__name__}: {e}"[:300],
                           dict(error=f"{type(e).__name__}: {e}"[:1000]))
        return [failed] + [gates.build_blocked_gate(g, "G3") for g in ("G4", "G6", "G7")]
    return [timed(timing, "G3", gates.check_finding_gone, base, finding, after),
            timed(timing, "G4", gates.check_nothing_worse, base, finding, after),
            timed(timing, "G6", gates.check_not_gamed, base, finding, patch, after),
            timed(timing, "G7", gates.check_api_unchanged, base, finding, patch, after)]


def build_after_state(base: ProofBase, patch: Patch) -> AfterState:
    from repojudge.judge import snapshot_overlay
    return snapshot_overlay.build_after_state(base, patch.changed_blobs())


def timed(timing: dict, gate_id: str, check, *args) -> Gate:
    t0 = time.monotonic()
    gate = check(*args)
    timing[gate_id] = round(time.monotonic() - t0, 3)
    return gate


def complete_with_blocked(found: list[Gate]) -> list[Gate]:
    """Fill the receipt with not_run gates blocked by the first failed one."""
    by = first_unpassed_gate(found)
    done = {g.id for g in found}
    return found + [gates.build_blocked_gate(g, by) for g, _, _ in GATES if g not in done]


def first_unpassed_gate(found: list[Gate]) -> str:
    return next((g.id for g in found if not is_gate_ok(g)), found[-1].id if found else "G1")


def is_gate_ok(gate: Gate) -> bool:
    return gate.status in ("passed", "not_applicable")


def is_ready_for_build(found: list[Gate]) -> bool:
    by_id = {g.id: g for g in found}
    return all(g in by_id and by_id[g].is_passed() for g in L1_GATES) and "G5" in by_id and is_gate_ok(by_id["G5"])


# ------------------------------------------------------------------ verdict, proof, hash

def label_verdict(attempt: Attempt | None, is_java: bool, is_typescript: bool = False) -> dict:
    """The contract's label table, plus per-level status. A TypeScript-only patch reaches level 2 through tsc."""
    levels = summarize_levels(attempt)
    if attempt is None or not attempt.edits:
        return label_no_answer(attempt, levels)
    failed = attempt.failed_gate()
    if failed is not None:
        return dict(status="rejected", label=f"REJECTED at {failed.id} · {failed.name}", level=0, failed_gate=failed.id,
                    levels=levels)
    if not attempt.is_verified():
        return dict(status="unverified", label="NOT VERIFIED · structural checks incomplete", level=0, failed_gate=None,
                    levels=levels)
    by_id = {g.id: g for g in attempt.gates}
    if is_typescript and not is_java:
        return label_typescript_verdict(by_id, levels)
    if not is_java:
        return dict(status="verified", label="VERIFIED · structural", level=1, failed_gate=None, levels=levels)
    if not ("G5" in by_id and by_id["G5"].is_passed()):
        return dict(status="unverified", label="NOT VERIFIED · structural checks passed, compile not checked", level=1,
                    failed_gate=None, levels=levels)
    if "G8" in by_id and by_id["G8"].is_passed():
        return dict(status="verified", label="VERIFIED · structural + compiled (Gradle, JDK 25)", level=3,
                    failed_gate=None, levels=levels)
    return dict(status="verified", label="VERIFIED · structural + source-level compile", level=2, failed_gate=None,
                levels=levels)


def label_no_answer(attempt: Attempt | None, levels: list[dict]) -> dict:
    """NO PATCH · model: <reason> when the model answered with no edits and said why; else NO ANSWER · <error>."""
    if attempt is not None and attempt.source == "llm" and attempt.summary and is_empty_reply(attempt):
        reason = re.sub(r"^\s*(impossible|no edits)\s*[:.,-]\s*", "", attempt.summary, flags=re.I)
        return dict(status="no_answer", label=f"NO PATCH · model: {reason}", level=0, failed_gate=None, levels=levels)
    reason = (attempt.error if attempt else None) or "no edits"
    return dict(status="no_answer", label=f"NO ANSWER · {reason}", level=0, failed_gate=None, levels=levels)


def is_empty_reply(attempt: Attempt) -> bool:
    """The model answered (readable) with an empty edit list."""
    return (attempt.usage or {}).get("problem") == "no_edits" or (attempt.error or "") == "the AI returned no edits"


def label_typescript_verdict(by_id: dict, levels: list[dict]) -> dict:
    if "G5" in by_id and by_id["G5"].is_passed():
        return dict(status="verified", label="VERIFIED · structural + type-check (tsc)", level=2, failed_gate=None,
                    levels=levels)
    return dict(status="unverified", label="NOT VERIFIED · structural checks passed, type-check not run", level=1,
                failed_gate=None, levels=levels)


def detect_patch_languages(attempt: Attempt | None, finding: dict) -> tuple[bool, bool]:
    """(has Java, has TypeScript) over the shown patch's files, else the subject's language."""
    paths = list(attempt.patch.changes) if attempt is not None and attempt.patch is not None else []
    if not paths:
        paths = [] if gates.is_manifest_fix(finding) else [str(gates.subject_file(finding) or "")]
    return any(p.endswith(".java") for p in paths), any(gates.is_typescript_path(p) for p in paths)


def summarize_levels(attempt: Attempt | None) -> list[dict]:
    out = []
    for level, name in sorted(LEVELS.items()):
        at_level = [g for g in (attempt.gates if attempt else []) if g.level == level]
        if any(g.is_failed() for g in at_level):
            status, reason = "failed", next(g.summary for g in at_level if g.is_failed())
        elif at_level and all(is_gate_ok(g) for g in at_level):
            status, reason = "passed", ""
        else:
            status = "not_run"
            reason = next((g.summary for g in at_level if not is_gate_ok(g)), "not reached")
        out.append(dict(level=level, name=name, status=status, reason=reason))
    return out


def pick_shown_attempt(attempts: list[Attempt]) -> Attempt | None:
    """The verified attempt, else the last one that had edits (its failed gate is the honest verdict), else the last."""
    with_edits = [a for a in attempts if a.edits]
    return next((a for a in attempts if a.is_verified()),
                with_edits[-1] if with_edits else (attempts[-1] if attempts else None))


def build_proof(base: ProofBase, finding: dict, attempts: list[Attempt], started: float,
                timings: dict[int, dict] | None = None) -> dict:
    shown = pick_shown_attempt(attempts)
    is_java, is_ts = detect_patch_languages(shown, finding)
    verdict = label_verdict(shown, is_java, is_ts)
    strategy = gates.pick_strategy(finding)
    g3 = next((g for g in (shown.gates if shown else []) if g.id == "G3"), None)
    return {
        "version": VERSION,
        "finding": describe_finding(finding),
        "repo": dict(name=Path(base.repo).name, b_sha=base.b_sha), "judge_hash": base.judge_hash,
        "tier": 0 if gates.is_manifest_fix(finding) else 1, "fix": strategy,
        "verdict": verdict,
        "predicted": gates.predict_lead_metric(base, finding),
        "measured": build_measured(g3),
        "patch": describe_patch(shown, base.b_sha),
        "attempts": [a.to_json() for a in attempts],
        "accepted_attempt": shown.n if shown and shown.is_verified() else None,
        "cost": sum_cost(attempts),
        "not_checked": list_not_checked(shown, is_java, is_ts, finding),
        "timing": dict(seconds=round(time.monotonic() - started, 3), per_gate=(timings or {}).get(shown.n, {}) if shown else {}),
    }


def build_not_attempted_proof(base: ProofBase, finding: dict, reason: str, started: float) -> dict:
    proof = build_proof(base, finding, [], started)
    proof["verdict"] = dict(status="not_attempted", label=f"NOT ATTEMPTED · {reason}", level=0, failed_gate=None,
                            levels=summarize_levels(None))
    proof["proof_hash"] = hash_proof(proof)
    return proof


def describe_finding(finding: dict) -> dict:
    return dict(id=finding["id"], title=finding.get("title", ""), kind=finding.get("kind"),
                file=gates.subject_file(finding), position=finding.get("position"))


def build_measured(g3: Gate | None) -> dict | None:
    if g3 is None or g3.status == "not_run":
        return None
    m = dict(g3.evidence.get("measured") or {})
    m.pop("bar", None)
    return dict(m, detectors_cleared=g3.evidence.get("detectors_cleared", []), card_keeps=g3.evidence.get("card_keeps", []),
                not_rerun=g3.evidence.get("not_rerun", []))


def describe_patch(attempt: Attempt | None, b_sha: str) -> dict | None:
    if attempt is None or attempt.patch is None:
        return None
    diff = attempt.patch.diff
    return dict(file="patch.diff", sha256=hashlib.sha256(diff.encode("utf-8")).hexdigest(), files=attempt.patch.files_json(),
                apply=f"git apply patch.diff   # on {b_sha[:10]}")


def sum_cost(attempts: list[Attempt]) -> dict:
    llm = [a for a in attempts if a.source == "llm"]
    hits = sum(1 for a in llm if a.usage.get("cache_hit"))
    return dict(model=next((a.usage.get("model") for a in llm if a.usage.get("model")), None), calls=len(llm) - hits,
                cache_hits=hits, tokens_in=sum(int(a.usage.get("input_tokens") or 0) for a in llm),
                tokens_out=sum(int(a.usage.get("output_tokens") or 0) for a in llm),
                usd=round(sum(float(a.usage.get("usd") or 0) for a in llm), 6))


def list_not_checked(attempt: Attempt | None, is_java: bool, is_typescript: bool = False,
                     finding: dict | None = None) -> list[str]:
    by_id = {g.id: g for g in (attempt.gates if attempt else [])}
    compiled = bool(by_id.get("G5") and by_id["G5"].is_passed())
    out = list(NOT_CHECKED_ALWAYS)
    if is_java:
        out.append("Spring wiring at runtime")
        if not compiled:
            out.append("compilation (the JDT source-level compile did not run)")
    if is_typescript:
        out.append("dependency injection at runtime")
        if not compiled:
            out.append("type-check (tsc did not run)")
    if not (by_id.get("G8") and by_id["G8"].is_passed()):
        out.append("calls into libraries and the full build (no project build ran)")
    if finding is not None and gates.is_history_kind(finding.get("kind")):
        out.append(f"the {finding.get('kind')} itself: {gates.HISTORY_NOTE} (only the import graph was re-checked)")
    else:
        out.append("history-based detectors (co-change) were not re-run")
    return out


def hash_proof(proof: dict) -> str:
    """16 hex of sha256 over finding id, B sha, every attempt's edits + gate id/status/evidence, the patch sha256
    and the verdict; cost, timing and usage are excluded (re-running the same patch gives the same hash)."""
    material = dict(
        finding=(proof.get("finding") or {}).get("id"), b_sha=(proof.get("repo") or {}).get("b_sha"),
        attempts=[dict(edits=a.get("edits"), gates=[dict(id=g["id"], status=g["status"], evidence=g.get("evidence"))
                                                    for g in a.get("gates") or []]) for a in proof.get("attempts") or []],
        patch=(proof.get("patch") or {}).get("sha256"), verdict=proof.get("verdict"))
    blob = json.dumps(drop_volatile_keys(material), sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def drop_volatile_keys(value):
    if isinstance(value, dict):
        return {k: drop_volatile_keys(v) for k, v in value.items() if k not in HASH_EXCLUDED_KEYS}
    if isinstance(value, list):
        return [drop_volatile_keys(v) for v in value]
    return value
