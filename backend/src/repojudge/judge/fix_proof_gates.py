"""Fix Proof gates: deterministic checks that decide whether an LLM patch for a design finding may be shown.

Receipt order G1 G2 G3 G4 G6 G7 (level 1, structural) -> G5 (level 2, source compile) -> G8 (level 3, project build)
-> G9 (level 4, tests, never run). Each gate returns `Gate.make(id, status, summary, evidence)`; the summary is one
plain sentence with numbers, the evidence is what a reviewer needs to re-check it (first offending line on failure).
Nothing here touches a target repo's working tree: git reads objects, `git apply --check` runs on a temporary index.
"""
from __future__ import annotations

import difflib
import os
import re
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from repojudge.core.parse import parse_file
from repojudge.judge import fix_audit, whatif
from repojudge.judge.fix_proof_types import AfterState, Gate, Patch, ProofBase
from repojudge.judge.roles import JAVA_TYPE_DECL, ROUTE
from repojudge.judge.snapshots import file_role

MAX_FILES = 3                 # v1 caps (move_method keeps them close); per-strategy caps in STRATEGY_CAPS
MAX_CHANGED_LINES = 400
MAX_NEW_FILES = 1
MAX_EXTRA_UNITS = 200
MAX_LISTED = 5
MAX_DEPENDENTS = 8
CALL_NAME_KEEP_SHARE = 0.85
CCN_DELTA_MIN, CCN_DELTA_MAX = -2, 4
CCN_DELTA_PER_NEW_FILE = 3    # a new class brings constructors / delegates (complexity 1 each)
GOD_CLASS_WMC = fix_audit.GOD_CLASS_WMC
PATCHABLE_EXTS = (".java", ".ts", ".tsx")
TS_EXTS = (".ts", ".tsx")
DESIGN_KINDS = ("brain_controller", "promiscuous_controller", "god_class", "layer_leak", "meddling_service",
                "fat_repository", "brain_repository")
STRATEGY_BY_KIND = dict(brain_controller="move_method", layer_leak="move_method", meddling_service="move_method",
                        brain_repository="move_method", promiscuous_controller="split_controller",
                        god_class="extract_class", fat_repository="extract_class", unstable_interface="extract_interface",
                        crossing="extract_interface", rule_divergence="declare_dependency")
STRATEGY_CAPS = {   # strategy -> (files, new files, changed lines)
    "move_method": (6, 2, 1000), "split_controller": (12, 4, 1500), "extract_class": (12, 4, 1500),
    "split_module": (12, 4, 1500), "extract_interface": (12, 4, 1500), "declare_dependency": (1, 0, 200)}
ALLOWED_NEW_ANNOTATIONS = frozenset({"Override", "Nullable", "NotNull", "Nonnull"})
ROLE_ANNOTATIONS = frozenset({"Service", "Component", "Repository", "RestController", "Controller", "RequestMapping",
                              "Injectable", "Lazy", "Profile", "Conditional"})
SECURITY_ANNOTATION = re.compile(r"@(Enforce\w*|PreAuthorize|PostAuthorize|Secured|RolesAllowed|PermitAll|DenyAll|"
                                 r"GlobalScope|ProjectScope)\b")
SUPPRESSION = re.compile(r"@SuppressWarnings\b|NOSONAR|NOPMD|CHECKSTYLE[:.]OFF|noinspection|@Generated\b|"
                         r"eslint-disable|@ts-ignore|@ts-expect-error|@ts-nocheck")
STRING_LITERAL = re.compile(r'"(?:[^"\\\n]|\\.)*"')
TS_STRING_LITERAL = re.compile(r'"(?:[^"\\\n]|\\.)*"|\'(?:[^\'\\\n]|\\.)*\'')
TS_MODULE_LINE = re.compile(r"^\s*(?:\}\s*)?(?:from\s+['\"]|export\s+(?:type\s+)?(?:\*|\{[^}]*\})\s*from\s)|"
                            r"\bfrom\s+['\"][^'\"]+['\"]\s*;?\s*$|\brequire\(\s*['\"]")
TS_CLASS_DECL = re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:abstract\s+)?class\s+([A-Za-z_$][\w$]*)")
JAVA_MAPPING = re.compile(r"@(Get|Post|Put|Delete|Patch|Request)Mapping\b(\s*\((?:[^()]|\([^()]*\))*\))?")
TS_ROUTE = re.compile(r"@(Get|Post|Put|Patch|Delete)\s*\(((?:[^()]|\([^()]*\))*)\)")
TS_CONTROLLER = re.compile(r"@RestController\s*\(\s*(['\"`])([^'\"`]*)\1")
CALL_NAME = re.compile(r"(?<![\w$])([a-z_$][\w$]*)\s*\(")
ANNOTATION = re.compile(r"(?<![\w.])@([A-Za-z_]\w*)")
QUALIFIED_TYPE = re.compile(r"(?<![\w.])((?:[a-z_][\w]*\.)+[A-Z][\w]*)")
WMC_PREDICTION = re.compile(r"WMC (\d+) -> (\d+)")
NOT_CALLS = frozenset({"if", "for", "while", "switch", "catch", "synchronized", "return", "new", "super", "this",
                       "assert", "try", "else", "throw", "do", "case", "yield"})
BUILD_FILE = re.compile(r"(^|/)(pom\.xml|build\.gradle(\.kts)?|settings\.gradle(\.kts)?|gradle\.properties|gradlew(\.bat)?|"
                        r"package\.json|package-lock\.json|yarn\.lock|pnpm-lock\.yaml)$")
CI_PART = re.compile(r"(^|/)(\.github|\.gitlab|\.circleci|\.ci|jenkins|ci)/", re.I)
FREEZE_STORE = re.compile(r"archunit|frozen|\.freeze|violation[-_]store", re.I)
HISTORY_KINDS = tuple(fix_audit.HISTORY_KINDS)
JAVA_LANG = frozenset("""Object String Integer Long Double Float Boolean Character Byte Short Number Void Math StrictMath
System Thread Runnable Iterable Comparable CharSequence StringBuilder StringBuffer Class Enum Record Override Deprecated
SuppressWarnings FunctionalInterface SafeVarargs AutoCloseable Cloneable Process ProcessBuilder Runtime ThreadLocal
InheritableThreadLocal StackTraceElement Throwable Exception RuntimeException Error AssertionError
IllegalArgumentException IllegalStateException NullPointerException UnsupportedOperationException
IndexOutOfBoundsException ArrayIndexOutOfBoundsException StringIndexOutOfBoundsException ArithmeticException
ClassCastException NumberFormatException InterruptedException CloneNotSupportedException ReflectiveOperationException
ClassNotFoundException SecurityException NegativeArraySizeException ArrayStoreException OutOfMemoryError
StackOverflowError LinkageError NoSuchFieldException NoSuchMethodException InstantiationException
IllegalAccessException ExceptionInInitializerError Module Package ClassLoader Appendable Readable""".split())
TESTS_NOT_RUN_REASON = "tests need the full Spring context and a database; would execute the patched code"


# ------------------------------------------------------------------ finding helpers (shared with fix_proof.py)

def subject_file(finding: dict) -> str | None:
    """The file the finding is about: the manifest for a manifest rule, else the card's first file."""
    if finding.get("kind") == "rule_divergence" and card_facts(finding, "rule_divergence").get("manifest"):
        return card_facts(finding, "rule_divergence")["manifest"]
    files = finding.get("files") or []
    return files[0] if files else None


def card_facts(finding: dict, kind: str) -> dict:
    """Facts of one detector: merged cards (`file:` ids) keep them under facts[<kind>], single cards flat."""
    facts = finding.get("facts") or {}
    nested = facts.get(kind)
    return nested if isinstance(nested, dict) else facts


def card_detectors(finding: dict) -> list[str]:
    return list(finding.get("detectors") or [finding.get("kind")])


def is_manifest_fix(finding: dict) -> bool:
    return finding.get("kind") == "rule_divergence"


def build_identity(kind: str, finding: dict, baseline: list[dict] = ()) -> tuple[str, str] | None:
    """(kind, key) of one detector of the card as `snapshot_overlay.detect_findings` keys it; None: not re-detected.
    A single (non-merged) card has the same id as its baseline finding (kind:sha1(key)), so that match wins."""
    if kind in HISTORY_KINDS:
        return None
    if kind == finding.get("kind") and not str(finding.get("id", "")).startswith("file:"):
        hit = next((f for f in baseline if f.get("id") == finding.get("id")), None)
        if hit is not None:
            return (hit["kind"], hit.get("key"))
    if kind == "rule_divergence":
        fx = card_facts(finding, kind)
        rule = str(fx.get("rule") or "").split(":", 1)[0]
        return (kind, f"{fx.get('from_unit')}|{fx.get('target_module')}|{rule}")
    path = (finding.get("files") or [None])[0]
    return (kind, path) if path else None


def list_identities(findings: list[dict]) -> set[tuple[str, str]]:
    return {(f["kind"], f.get("key")) for f in findings if f.get("kind") != "package_cycle"}


def find_service_path(snap, type_simple_name: str, near: str | None = None) -> str | None:
    """Path of a production java file declaring `type_simple_name` (closest to `near` when several)."""
    hits = sorted(p for p in snap.files if p.endswith("/" + type_simple_name + ".java") and snap.roles.get(p) == "prod")
    if not hits:
        return None
    if near:
        hits.sort(key=lambda p: -len(os.path.commonprefix([p, near])))
    return hits[0]


def is_typescript_path(path: str | None) -> bool:
    return bool(path) and str(path).endswith(TS_EXTS)


def is_patchable_path(path: str | None) -> bool:
    return bool(path) and str(path).endswith(PATCHABLE_EXTS)


def pick_strategy(finding: dict) -> str | None:
    """The refactoring a patch for this finding performs (None: no structural recipe for the kind)."""
    kind = finding.get("kind")
    if kind == "god_class" and is_typescript_path(subject_file(finding)):
        return "split_module"
    return STRATEGY_BY_KIND.get(kind)


def is_history_kind(kind: str | None) -> bool:
    return kind in HISTORY_KINDS


def list_listed_dependents(base: ProofBase, finding: dict) -> list[str]:
    """Dependents the fix must point at the new interface: the card's co-changing examples (else the subject's
    production importers), patchable, importing the subject at B; at most MAX_DEPENDENTS."""
    subject, snap = subject_file(finding), base.snap
    g = snap.model.file_graph
    examples = list(card_facts(finding, "unstable_interface").get("examples") or [])
    if not examples and subject in g:
        examples = sorted(g.predecessors(subject))
    out = [p for p in examples if p != subject and p in snap.files and snap.roles.get(p) == "prod"
           and is_patchable_path(p) and p in g and g.has_edge(p, subject)]
    return out[:MAX_DEPENDENTS]


def list_service_files(base: ProofBase, finding: dict) -> tuple[str, str | None, list[str]]:
    """(named target service, its path, the paths of the services the subject injects)."""
    snap, subject = base.snap, subject_file(finding)
    named = whatif.target_service(snap, subject) if subject.endswith(".java") else "a separate module"
    named_type = named.removeprefix("a new ").strip()
    named_path = find_service_path(snap, named_type, subject) if not named.startswith("a ") else None
    injected = [find_service_path(snap, whatif.type_name(s), subject) for s in getattr(snap.classes.get(subject), "services", [])]
    return named, named_path, [p for p in injected if p]


def list_controller_callers(base: ProofBase, subject: str, limit: int = 4) -> list[str]:
    """Controllers importing the subject (where web types moved out of a service belong)."""
    g, classes = base.snap.model.file_graph, base.snap.classes
    callers = sorted(g.predecessors(subject)) if subject in g else []
    return [p for p in callers if getattr(classes.get(p), "kind", None) == "controller"][:limit]


def list_related_files(base: ProofBase, finding: dict) -> list[dict]:
    """[{path, role}] the patch may change besides the subject (and the packet shows): services for a move or a
    split, controllers for a layer leak, the listed dependents for an interface extraction."""
    strategy, subject = pick_strategy(finding), subject_file(finding)
    if strategy == "extract_interface":
        return [dict(path=p, role="dependent") for p in list_listed_dependents(base, finding)]
    if strategy not in ("move_method", "split_controller"):
        return []
    _named, named_path, injected = list_service_files(base, finding)
    rows = [dict(path=p, role="target_service" if p == named_path else "injected_service")
            for p in sorted({p for p in [named_path, *injected] if p and p != subject})]
    if finding.get("kind") == "layer_leak":
        rows += [dict(path=p, role="controller") for p in list_controller_callers(base, subject)]
    return rows


@dataclass
class Scope:
    allowed_files: list[str]
    allowed_new_dirs: list[str]
    target_service: str
    target_service_path: str | None
    strategy: str | None = None
    max_files: int = MAX_FILES
    max_new_files: int = MAX_NEW_FILES
    max_changed_lines: int = MAX_CHANGED_LINES


def build_allowed_scope(base: ProofBase, finding: dict) -> Scope:
    """Files a patch for this finding may touch: the subject, its related files (services, listed dependents) and
    new files in the subject's package, a sub-package of it or a sibling package. A manifest fix: only its manifest."""
    subject = subject_file(finding)
    strategy = pick_strategy(finding)
    files, new, lines = STRATEGY_CAPS.get(strategy, (MAX_FILES, MAX_NEW_FILES, MAX_CHANGED_LINES))
    if is_manifest_fix(finding):
        return Scope([subject] if subject else [], [], "", None, strategy, files, new, lines)
    named, named_path, _injected = list_service_files(base, finding)
    allowed = sorted({subject, *(r["path"] for r in list_related_files(base, finding))})
    subject_dir = subject.rsplit("/", 1)[0]
    parent_dir = subject_dir.rsplit("/", 1)[0]
    return Scope(allowed, sorted({subject_dir, parent_dir + "/service", parent_dir + "/*"}), named, named_path,
                 strategy, files, new, lines)


def is_allowed_new_path(path: str, subject: str) -> bool:
    """A new file lives in the subject's directory, a sub-directory of it, or a sibling directory."""
    subject_dir = subject.rsplit("/", 1)[0]
    parent_dir = subject_dir.rsplit("/", 1)[0]
    new_dir = path.rsplit("/", 1)[0]
    return new_dir == subject_dir or new_dir.rsplit("/", 1)[0] in (subject_dir, parent_dir)


# ------------------------------------------------------------------ text helpers

def decode(blob: bytes | None) -> str:
    return (blob or b"").decode("utf-8", "replace")


def is_code_line(line: str, path: str = "") -> bool:
    """Not blank, an import / package line or a comment; for TypeScript also not a module specifier line."""
    s = line.strip()
    if not s or s.startswith(("import ", "package ", "//", "*", "/*")):
        return False
    return not (is_typescript_path(path) and TS_MODULE_LINE.search(s))


def literal_pattern(path: str = "") -> re.Pattern:
    return TS_STRING_LITERAL if is_typescript_path(path) else STRING_LITERAL


def strip_literals(line: str, path: str = "") -> str:
    return literal_pattern(path).sub('""', line)


def list_line_changes(before: bytes | None, after: bytes | None) -> tuple[list[tuple[int, str]], list[tuple[int, str]]]:
    """(removed lines with their B line numbers, added lines with their after line numbers)."""
    old, new = decode(before).split("\n") if before else [], decode(after).split("\n") if after else []
    removed, added = [], []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        if op in ("replace", "delete"):
            removed += [(i + 1, old[i]) for i in range(i1, i2)]
        if op in ("replace", "insert"):
            added += [(j + 1, new[j]) for j in range(j1, j2)]
    return removed, added


def java_changes(patch: Patch) -> list:
    return [c for p, c in sorted(patch.changes.items()) if p.endswith(".java")]


def code_changes(patch: Patch) -> list:
    """Changed Java and TypeScript files (new files included: moved code may live there)."""
    return [c for p, c in sorted(patch.changes.items()) if is_patchable_path(p)]


def list_changed_paths(base: ProofBase, after: AfterState) -> list[str]:
    """Paths whose source differs between B and the overlay (added, modified or deleted)."""
    before, now = base.snap.blobs, after.snap.blobs
    return sorted(p for p in set(before) | set(now) if before.get(p) is not now.get(p) and before.get(p) != now.get(p))


def first_line(path: str, line: int, text: str) -> dict:
    return dict(file=path, line=line, text=text.strip()[:200])


def sum_ccn(blob: bytes | None, path: str) -> int:
    return sum(fn.ccn for fn in parse_file(path, blob).functions) if blob else 0


# ------------------------------------------------------------------ G1 applies

def check_applies(base: ProofBase, finding: dict, patch: Patch | None, edits: list[dict], edit_error=None) -> Gate:
    """Edits applied without EditError; no changed file parses worse than before; `git apply --check` accepts the diff
    against B on a temporary index."""
    if patch is None or edit_error is not None:
        index = getattr(edit_error, "edit_index", None)
        msg = getattr(edit_error, "message", None) or str(edit_error or "no patch was produced")
        which = "The edits" if index is None else f"Edit {index + 1} of {len(edits)}"
        return Gate.make("G1", "failed", f"{which} could not be applied: {msg}", dict(edits=len(edits), edit_index=index, error=msg))
    files = patch.files_json()
    evidence = dict(edits=len(edits), files=files, added=patch.added, removed=patch.removed)
    if not patch.changes or not patch.diff.strip():
        return Gate.make("G1", "failed", "The edits change nothing.", evidence)
    worse = find_parse_regressions(patch)
    if worse:
        evidence["parse_regressions"] = worse
        w = worse[0]
        return Gate.make("G1", "failed", f"{Path(w['file']).name} parses worse after the patch "
                         f"({w['before']} -> {w['after']} syntax errors).", evidence)
    applied, detail = check_git_apply(base.repo, base.b_sha, patch.diff)
    evidence["git_apply_check"] = detail
    if not applied:
        return Gate.make("G1", "failed", f"git apply --check rejects the diff on {base.b_sha[:10]}: {detail[:160]}", evidence)
    return Gate.make("G1", "passed", f"{len(edits)} edit(s) applied to {len(files)} file(s) (+{patch.added} / "
                     f"-{patch.removed} lines); no new syntax errors; git apply --check accepts the diff on {base.b_sha[:10]}.",
                     evidence)


def find_parse_regressions(patch: Patch) -> list[dict]:
    out = []
    for path, change in sorted(patch.changes.items()):
        if change.after is None:
            continue
        before, after = count_syntax_errors(path, change.before), count_syntax_errors(path, change.after)
        if after > before:
            out.append(dict(file=path, before=before, after=after))
    return out


def count_syntax_errors(path: str, blob: bytes | None) -> int:
    if blob is None:
        return 0
    if path.endswith(".xml"):
        try:
            ET.fromstring(blob)
            return 0
        except ET.ParseError:
            return 1
    if is_patchable_path(path):
        return parse_file(path, blob).parse_errors
    return 0


def check_git_apply(repo: str, sha: str, diff: str) -> tuple[bool, str]:
    """`git apply --cached --check` against the tree of `sha` read into a throw-away index (never the working tree)."""
    with tempfile.TemporaryDirectory(prefix="fixproof-index-") as tmp:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(tmp) / "index"))
        read = subprocess.run(["git", "-C", repo, "read-tree", sha], env=env, capture_output=True, text=True)
        if read.returncode != 0:
            return False, "git read-tree failed: " + read.stderr.strip()[:300]
        r = subprocess.run(["git", "-C", repo, "apply", "--cached", "--check", "-"], env=env, input=diff,
                           capture_output=True, text=True)
        return r.returncode == 0, (r.stderr.strip()[:300] or "ok")


# ------------------------------------------------------------------ G2 scope

def check_scope(base: ProofBase, finding: dict, patch: Patch) -> Gate:
    """Every changed path is production Java / TypeScript inside the finding's allowed files (or a new file in the
    subject's package, a sub-package or a sibling package); never tests, build files, resources, CI or ArchUnit
    freeze stores; within the strategy's caps (files, new files, changed lines)."""
    scope = build_allowed_scope(base, finding)
    rows = patch.files_json()
    changed_lines = sum(r["added"] + r["removed"] for r in rows)
    caps = dict(files=scope.max_files, new_files=scope.max_new_files, changed_lines=scope.max_changed_lines)
    evidence = dict(files=[r["path"] for r in rows], allowed_files=scope.allowed_files, strategy=scope.strategy,
                    allowed_new_dirs=scope.allowed_new_dirs, changed_lines=changed_lines, caps=caps)
    problem = find_scope_violation(base, finding, patch, scope)
    if problem:
        evidence["violation"] = problem
        return Gate.make("G2", "failed", problem["why"], evidence)
    if len(rows) > scope.max_files or changed_lines > scope.max_changed_lines:
        return Gate.make("G2", "failed", f"The patch is too large: {len(rows)} file(s), {changed_lines} changed lines "
                         f"(cap {scope.max_files} files, {scope.max_changed_lines} lines for {scope.strategy}).", evidence)
    return Gate.make("G2", "passed", f"{len(rows)} file(s), {changed_lines} changed lines, all inside the finding's "
                     f"allowed files ({len(scope.allowed_files)} allowed, caps {scope.max_files} files / "
                     f"{scope.max_new_files} new / {scope.max_changed_lines} lines for {scope.strategy}).", evidence)


def find_scope_violation(base: ProofBase, finding: dict, patch: Patch, scope: Scope) -> dict | None:
    subject = subject_file(finding)
    new_files = 0
    for path, change in sorted(patch.changes.items()):
        if is_manifest_fix(finding):
            if path not in scope.allowed_files:
                return dict(file=path, why=f"{path} is outside the fix: a manifest fix may change only {scope.allowed_files[0]}.")
            continue
        forbidden = classify_forbidden_path(path)
        if forbidden:
            return dict(file=path, why=f"{path} is {forbidden}: a design fix may change production Java / TypeScript only.")
        if change.status == "deleted":
            return dict(file=path, why=f"{path} would be deleted: deleting a file is not a design fix.")
        if change.status == "added":
            new_files += 1
            if not is_allowed_new_path(path, subject):
                return dict(file=path, why=f"New file {path} is outside the subject's package, its sub-packages and its "
                                           f"sibling packages.")
            if new_files > scope.max_new_files:
                return dict(file=path, why=f"The patch creates {new_files} new files (at most {scope.max_new_files}).")
            continue
        if path not in scope.allowed_files:
            return dict(file=path, why=f"{Path(path).name} is not the subject or one of its {len(scope.allowed_files) - 1} "
                                       f"related files (named / injected services, listed dependents).")
    return None


def classify_forbidden_path(path: str) -> str | None:
    if BUILD_FILE.search(path):
        return "a build file"
    if CI_PART.search(path):
        return "CI configuration"
    if FREEZE_STORE.search(path) and not path.endswith(".java"):
        return "an ArchUnit freeze store"
    if file_role(path) == "test":
        return "test code"
    if "/resources/" in path:
        return "a resource file"
    if not is_patchable_path(path) or path.endswith(".d.ts"):
        return "not Java or TypeScript source"
    if file_role(path) != "prod":
        return "not production code"
    return None


# ------------------------------------------------------------------ G3 finding gone

HISTORY_NOTE = "co-change history cannot be re-measured until new commits exist"


def check_finding_gone(base: ProofBase, finding: dict, after: AfterState) -> Gate:
    """Design kinds: the card's lead detector is absent on its subject after the overlay re-analysis and the patch
    created no new finding of the same kind (a split must not create a new promiscuous controller). History kinds
    (co-change, cannot be re-run): the listed dependents the patch touches import a new interface file instead of
    the subject. Other detectors of the card are recorded either way."""
    if is_history_kind(finding.get("kind")):
        return check_dependents_adopted(base, finding, after)
    return check_design_finding_gone(base, finding, after)


def build_card_evidence(base: ProofBase, finding: dict, after: AfterState) -> dict:
    lead = build_identity(finding.get("kind"), finding, base.baseline)
    base_ids, after_ids = list_identities(base.baseline), list_identities(after.findings)
    cleared, keeps, not_rerun = classify_card_detectors(finding, base.baseline, base_ids, after_ids)
    return dict(lead=list(lead) if lead else None, detectors_cleared=cleared, card_keeps=keeps, not_rerun=not_rerun,
                predicted=predict_lead_metric(base, finding))


def check_design_finding_gone(base: ProofBase, finding: dict, after: AfterState) -> Gate:
    kind = finding.get("kind")
    lead = build_identity(kind, finding, base.baseline)
    base_ids, after_ids = list_identities(base.baseline), list_identities(after.findings)
    measured = measure_lead_metric(base, finding, after)
    evidence = dict(build_card_evidence(base, finding, after), measured=measured)
    keeps, not_rerun = evidence["card_keeps"], evidence["not_rerun"]
    if lead is None or lead not in base_ids:
        return Gate.make("G3", "failed", f"The {kind} finding is not reproduced on B by the re-analysis, so its removal "
                         "cannot be shown.", evidence)
    if lead in after_ids:
        return Gate.make("G3", "failed", f"The {kind} finding is still there after the patch{describe_metric(measured)}.", evidence)
    moved_to = sorted(key for k, key in after_ids - base_ids if k == kind)
    if moved_to:
        evidence["new_same_kind"] = moved_to
        return Gate.make("G3", "failed", f"The {kind} moved instead of going away: the patch creates a new {kind} on "
                         f"{Path(str(moved_to[0])).name}.", evidence)
    keeps_text = f"; the card keeps {', '.join(keeps + not_rerun)}" if keeps or not_rerun else ""
    return Gate.make("G3", "passed", f"Re-analysis no longer finds the {kind}{describe_metric(measured)}, and no new "
                     f"{kind} appears{keeps_text}.", evidence)


def list_dependent_moves(base: ProofBase, finding: dict, after: AfterState) -> tuple[list[str], list[str], list[dict]]:
    """(listed dependents, new files, one row per listed dependent the patch changed: does it still import the
    subject, which new files does it depend on now)."""
    subject = subject_file(finding)
    listed = list_listed_dependents(base, finding)
    changed = set(list_changed_paths(base, after))
    new_files = sorted(p for p in changed if p not in base.snap.blobs and p in after.snap.blobs)
    g = after.snap.model.file_graph
    rows = []
    for d in listed:
        if d not in changed:
            continue
        still = d in g and subject in g and g.has_edge(d, subject)
        via = [n for n in new_files if d in g and n in g and g.has_edge(d, n)]
        rows.append(dict(file=d, still_imports_subject=still, now_depends_on=via, moved=not still and bool(via)))
    return listed, new_files, rows


def check_dependents_adopted(base: ProofBase, finding: dict, after: AfterState) -> Gate:
    kind, subject = finding.get("kind"), subject_file(finding)
    listed, new_files, rows = list_dependent_moves(base, finding, after)
    moved = [r for r in rows if r["moved"]]
    evidence = dict(build_card_evidence(base, finding, after), check="interface adoption on the import graph",
                    listed=listed, new_files=new_files, dependents=rows, history_note=HISTORY_NOTE,
                    measured=dict(metric="dependents_on_interface", before=0, after=len(moved), listed=len(listed)))
    name = Path(str(subject)).name
    if not listed:
        return Gate.make("G3", "failed", f"No listed dependent of {name} imports it at B, so pointing dependents at an "
                         "interface cannot be shown.", evidence)
    if not new_files:
        return Gate.make("G3", "failed", f"The patch adds no interface / type file for the dependents of {name} to depend on.",
                         evidence)
    if not rows:
        return Gate.make("G3", "failed", f"The patch changes none of the {len(listed)} listed dependents of {name}, so none "
                         "was pointed at the new interface.", evidence)
    stuck = next((r for r in rows if not r["moved"]), None)
    if stuck is not None:
        why = (f"still imports {name}" if stuck["still_imports_subject"] else "does not depend on any new file")
        return Gate.make("G3", "failed", f"{Path(stuck['file']).name} {why} after the patch ({len(moved)} of {len(rows)} "
                         f"changed dependents moved).", evidence)
    return Gate.make("G3", "passed", f"{len(moved)} of {len(listed)} listed dependents now depend on "
                     f"{', '.join(Path(n).name for n in new_files)} instead of {name} (import graph re-checked); {kind} is "
                     f"co-change based: {HISTORY_NOTE}.", evidence)


def classify_card_detectors(finding: dict, baseline: list[dict], base_ids: set,
                            after_ids: set) -> tuple[list[str], list[str], list[str]]:
    cleared, keeps, not_rerun = [], [], []
    for kind in card_detectors(finding):
        ident = build_identity(kind, finding, baseline)
        if ident is None:
            not_rerun.append(kind)
        elif ident in base_ids and ident not in after_ids:
            cleared.append(kind)
        elif ident in after_ids:
            keeps.append(kind)
    return cleared, keeps, not_rerun


def measure_lead_metric(base: ProofBase, finding: dict, after: AfterState) -> dict | None:
    kind, path = finding.get("kind"), subject_file(finding)
    if kind == "brain_controller":
        b, a = base.snap.classes.get(path), after.snap.classes.get(path)
        return dict(metric="wmc", before=getattr(b, "wmc", None), after=getattr(a, "wmc", None),
                    bar=round(float(base.bars.get("controller_wmc", 0)), 1))
    if kind in fix_audit.METRIC:
        field = fix_audit.METRIC[kind]
        b, a = base.snap.classes.get(path), after.snap.classes.get(path)
        return dict(metric=field, before=fix_audit.metric_value(b, kind) if b else None,
                    after=fix_audit.metric_value(a, kind) if a else None)
    if kind == "rule_divergence":
        lead = build_identity(kind, finding, base.baseline)
        count = lambda fs: sum(1 for f in fs if (f["kind"], f.get("key")) == lead)
        return dict(metric="divergences", before=count(base.baseline), after=count(after.findings))
    return None


def predict_lead_metric(base: ProofBase, finding: dict) -> dict | None:
    effect = (finding.get("what_if") or {}).get("effect", "")
    m = WMC_PREDICTION.search(effect)
    if finding.get("kind") == "brain_controller" and m:
        return dict(metric="wmc", before=int(m.group(1)), after=int(m.group(2)),
                    bar=round(float(base.bars.get("controller_wmc", 0)), 1), source="what_if")
    if finding.get("kind") == "rule_divergence":
        return dict(metric="divergences", before=1, after=0, source="what_if")
    return None


def describe_metric(measured: dict | None) -> str:
    if not measured or measured.get("before") is None:
        return ""
    bar = f" (bar {measured['bar']})" if measured.get("bar") is not None else ""
    return f": {measured['metric'].upper() if measured['metric'] == 'wmc' else measured['metric']} " \
           f"{measured['before']} -> {measured['after']}{bar}"


# ------------------------------------------------------------------ G4 nothing worse

def check_nothing_worse(base: ProofBase, finding: dict, after: AfterState) -> Gate:
    """No new (kind, key) finding anywhere, the package tangle is not larger, no remaining finding's metric grew."""
    new = sorted(list_identities(after.findings) - list_identities(base.baseline))
    cycle = dict(before=largest_cycle(base.baseline), after=largest_cycle(after.findings))
    grown = find_grown_metrics(base, after)
    receivers = describe_receivers(base, finding, after)
    evidence = dict(new_findings=[dict(kind=k, key=key) for k, key in new], package_cycle=cycle, grown_metrics=grown,
                    receivers=receivers, note="history-based detectors (co-change: " + ", ".join(HISTORY_KINDS)
                    + ") were not re-run")
    if new:
        k, key = new[0]
        return Gate.make("G4", "failed", f"The patch creates {len(new)} new finding(s), first {k} on {Path(str(key)).name}.", evidence)
    if cycle["after"] > cycle["before"]:
        return Gate.make("G4", "failed", f"The module tangle grows from {cycle['before']} to {cycle['after']} modules.", evidence)
    if grown:
        g = grown[0]
        return Gate.make("G4", "failed", f"{g['kind']} on {Path(g['key']).name} gets worse: {g['field']} "
                         f"{g['before']} -> {g['after']}.", evidence)
    recv = "; " + ", ".join(f"{Path(r['path']).name} WMC {r['before']} -> {r['after']} (headroom {r['headroom']} to "
                            f"{GOD_CLASS_WMC})" for r in receivers) if receivers else ""
    return Gate.make("G4", "passed", f"No new finding, tangle {cycle['before']} -> {cycle['after']} modules, no remaining "
                     f"finding got worse{recv}.", evidence)


def largest_cycle(findings: list[dict]) -> int:
    return max((len((f.get("facts") or {}).get("modules") or []) for f in findings if f.get("kind") == "package_cycle"),
               default=0)


def find_grown_metrics(base: ProofBase, after: AfterState) -> list[dict]:
    out = []
    for kind, key in sorted(list_identities(base.baseline) & list_identities(after.findings)):
        if kind not in fix_audit.METRIC_FIELDS:
            continue
        b, a = base.snap.classes.get(key), after.snap.classes.get(key)
        if b is None or a is None:
            continue
        for field in fix_audit.METRIC_FIELDS[kind]:
            vb, va = fix_audit.count_or_value(getattr(b, field)), fix_audit.count_or_value(getattr(a, field))
            if va > vb:
                out.append(dict(kind=kind, key=key, field=field, before=vb, after=va))
    return out


def describe_receivers(base: ProofBase, finding: dict, after: AfterState) -> list[dict]:
    """Services whose WMC changed (or that are new): where the moved logic landed, and its headroom to the god-class bar."""
    subject = subject_file(finding)
    out = []
    for path, a in sorted(after.snap.classes.items()):
        b = base.snap.classes.get(path)
        if path == subject or a.kind != "service" or (b is not None and b.wmc == a.wmc):
            continue
        out.append(dict(path=path, before=b.wmc if b else 0, after=a.wmc, headroom=GOD_CLASS_WMC - a.wmc))
    return out


# ------------------------------------------------------------------ G6 no tricks

def check_not_gamed(base: ProofBase, finding: dict, patch: Patch, after: AfterState) -> Gate:
    """The detector was not silenced by a trick: fix_audit's cosmetic signals, suppressions, FQN dodges, new
    annotations; the code was moved, not deleted (literals, call names and complexity are conserved)."""
    changes = code_changes(patch)
    conservation = measure_conservation(changes)
    evidence = dict(conservation=conservation)
    allowed = list_allowed_class_annotations(base, changes, subject_file(finding))
    trick = (find_cosmetic_signal(base, java_changes(patch), after) or find_added_trick(base, changes)
             or find_header_change(changes) or find_new_annotation(changes, allowed)
             or find_conservation_break(conservation))
    if trick:
        evidence["offending"] = trick
        return Gate.make("G6", "failed", trick["why"], evidence)
    c = conservation
    return Gate.make("G6", "passed", f"No suppression, FQN dodge or new annotation; {c['literals_kept']}/{c['literals_removed']} "
                     f"removed string literals and {c['calls_kept']}/{c['calls_removed']} removed call names reappear; "
                     f"complexity {c['ccn_before']} -> {c['ccn_after']} over the changed files.", evidence)


def build_file_states(base: ProofBase, change, after: AfterState) -> tuple:
    kinds_before = [f for f in base.baseline if f.get("key") == change.path]
    kinds_after = [f for f in after.findings if f.get("key") == change.path]
    before = fix_audit.FileState(change.path, decode(change.before), base.snap.classes.get(change.path), kinds_before)
    now = fix_audit.FileState(change.path, decode(change.after), after.snap.classes.get(change.path), kinds_after)
    return before, now


def find_cosmetic_signal(base: ProofBase, changes: list, after: AfterState) -> dict | None:
    """fix_audit's cosmetic-fix detectors on the before/after versions of each changed file (for the kinds it had)."""
    for change in changes:
        if change.before is None or change.after is None:
            continue
        before, now = build_file_states(base, change, after)
        for kind in sorted(before.kinds() & {"layer_leak", "meddling_service", "promiscuous_controller", "fat_repository"}):
            hit = fix_audit.find_lingering_type_use(kind, before, now)
            if hit:
                return dict(first_line(change.path, hit[1], now.text.split("\n")[hit[1] - 1]),
                            why=f"{Path(change.path).name}:{hit[1]} still uses {hit[0]} after its import was removed ({kind}).")
            swap = fix_audit.find_service_swapped_for_facade(kind, before, now)
            if swap:
                return dict(first_line(change.path, swap[2], now.text.split("\n")[swap[2] - 1]),
                            why=f"{Path(change.path).name} swaps {swap[0]} for {swap[1]}: same dependency under a new name.")
            web = fix_audit.find_remaining_web_type(kind, before, now)
            if web:
                return dict(first_line(change.path, web[1], now.text.split("\n")[web[1] - 1]),
                            why=f"{Path(change.path).name}:{web[1]} still imports the web type {web[0]}.")
    return None


def list_known_fqns(base: ProofBase, changes: list) -> set[str]:
    out = {f"{f.package}.{Path(p).stem}" for p, f in base.snap.files.items() if f.lang == "java" and f.package}
    for change in changes:
        if change.after is not None:
            out.add(f"{parse_file(change.path, change.after).package}.{Path(change.path).stem}")
    return out


def find_added_trick(base: ProofBase, changes: list) -> dict | None:
    """Suppression markers or an inline fully qualified in-repo / web / persistence type name on an added line."""
    known = None
    web_prefixes = tuple(p for prefixes in fix_audit.FQN_PREFIX.values() for p in prefixes)
    for change in changes:
        _removed, added = list_line_changes(change.before, change.after)
        for line_no, text in added:
            if SUPPRESSION.search(text):
                return dict(first_line(change.path, line_no, text),
                            why=f"{Path(change.path).name}:{line_no} adds a warning suppression: {text.strip()[:80]}")
            if not is_code_line(text, change.path) or not change.path.endswith(".java"):
                continue
            for m in QUALIFIED_TYPE.finditer(strip_literals(text)):
                known = known if known is not None else list_known_fqns(base, changes)
                if m.group(1) in known or m.group(1).startswith(web_prefixes):
                    return dict(first_line(change.path, line_no, text),
                                why=f"{Path(change.path).name}:{line_no} uses the fully qualified name {m.group(1)} "
                                    f"instead of an import (hides the dependency from import-based detectors).")
    return None


def count_annotations(blob: bytes | None, path: str = "") -> Counter:
    c = Counter()
    for line in decode(blob).split("\n"):
        if is_code_line(line, path):
            c.update(ANNOTATION.findall(strip_literals(line, path)))
    return c


def find_type_decl_line(lines: list[str], path: str) -> int | None:
    """1-based line of the first type declaration (Java class / interface / record, TypeScript class)."""
    pattern = TS_CLASS_DECL if is_typescript_path(path) else JAVA_TYPE_DECL
    return next((i + 1 for i, ln in enumerate(lines) if pattern.match(ln)), None)


def read_class_annotation_names(blob: bytes | None, path: str) -> Counter:
    lines = decode(blob).split("\n")
    decl = find_type_decl_line(lines, path)
    return Counter(ANNOTATION.findall(strip_literals(read_annotation_block(lines, decl), path))) if decl else Counter()


MAX_SIBLINGS = 40


def list_allowed_class_annotations(base: ProofBase, changes: list, subject: str | None) -> set[str]:
    """Class-level annotations a NEW file may carry: those of the subject class and of sibling classes of the same
    role in its package (@RestController, @RequestMapping, @Profile, @Lazy, n8n @Service() ...), plus role
    annotations (@Service, @Component, @Conditional* ...)."""
    if not subject:
        return set(ROLE_ANNOTATIONS)
    subject_change = next((c for c in changes if c.path == subject), None)
    blob = subject_change.before if subject_change else base.snap.blobs.get(subject)
    allowed = set(read_class_annotation_names(blob, subject)) | ROLE_ANNOTATIONS
    subject_dir, role = subject.rsplit("/", 1)[0], getattr(base.snap.classes.get(subject), "kind", None)
    siblings = [p for p in base.snap.blobs if p.rsplit("/", 1)[0] == subject_dir and p != subject
                and Path(p).suffix == Path(subject).suffix and getattr(base.snap.classes.get(p), "kind", None) == role]
    for p in sorted(siblings)[:MAX_SIBLINGS]:
        allowed |= set(read_class_annotation_names(base.snap.blobs[p], p))
    return allowed


def is_allowed_class_annotation(name: str, allowed: set[str]) -> bool:
    return name in allowed or name.startswith("Conditional")


def count_new_class_role_annotations(changes: list, allowed: set[str]) -> Counter:
    """Class-level annotations of new files that a split legitimately repeats (see list_allowed_class_annotations)."""
    out = Counter()
    for change in changes:
        if change.before is None and change.after is not None:
            names = read_class_annotation_names(change.after, change.path)
            out += Counter({n: k for n, k in names.items() if is_allowed_class_annotation(n, allowed)})
    return out


COPYABLE_INJECTION_ANNOTATIONS = frozenset({"Value", "Qualifier"})


def count_copied_injection_annotations(changes: list) -> Counter:
    """A split copies an injected config value into the new class: `@Value("${x}")` / `@Qualifier("y")` lines of a
    NEW file that appear verbatim in a changed file before the patch are not new annotations."""
    existing = {ln.strip() for c in changes if c.before is not None for ln in decode(c.before).split("\n")}
    out = Counter()
    for change in changes:
        if change.before is not None or change.after is None:
            continue
        for ln in decode(change.after).split("\n"):
            names = ANNOTATION.findall(strip_literals(ln, change.path)) if is_code_line(ln, change.path) else []
            copied = [n for n in names if n in COPYABLE_INJECTION_ANNOTATIONS]
            if copied and ln.strip() in existing:
                out.update(copied)
    return out


def find_new_annotation(changes: list, allowed: set[str] | None = None) -> dict | None:
    """An annotation that appears more often over all changed files after the patch (moves cancel out: endpoint
    annotations moved verbatim into a new controller are fine, G7 checks them; a new class may carry the allowed
    class-level annotations)."""
    before, now = Counter(), Counter()
    for change in changes:
        before += count_annotations(change.before, change.path)
        now += count_annotations(change.after, change.path)
    now -= count_new_class_role_annotations(changes, set(allowed if allowed is not None else ROLE_ANNOTATIONS))
    now -= count_copied_injection_annotations(changes)
    new = sorted(n for n, k in (now - before).items() if k > 0 and n not in ALLOWED_NEW_ANNOTATIONS)
    if not new:
        return None
    for change in changes:
        for line_no, text in list_line_changes(change.before, change.after)[1]:
            if is_code_line(text, change.path) and new[0] in ANNOTATION.findall(strip_literals(text, change.path)):
                return dict(first_line(change.path, line_no, text),
                            why=f"{Path(change.path).name}:{line_no} adds the annotation @{new[0]} (only "
                                f"{', '.join('@' + a for a in sorted(ALLOWED_NEW_ANNOTATIONS))} may be added).")
    return dict(file="", line=0, text="", why=f"The patch adds the annotation @{new[0]}.")


def read_type_header(blob: bytes | None, path: str) -> str | None:
    """The first type declaration from its line up to the opening '{', whitespace-normalised."""
    lines = decode(blob).split("\n")
    decl = find_type_decl_line(lines, path)
    if decl is None:
        return None
    out = []
    for ln in lines[decl - 1:decl + 9]:
        out.append(ln.split("{", 1)[0])
        if "{" in ln:
            break
    return normalise_header(" ".join(out))


def normalise_header(header: str) -> str:
    return " ".join(header.replace(",", " , ").replace("<", " < ").replace(">", " > ").split())


def list_new_type_names(changes: list) -> set[str]:
    """Types declared by the patch's new files (an extracted interface / facade the subject may now implement)."""
    out = set()
    for change in changes:
        if change.before is None and change.after is not None:
            out.add(Path(change.path).name.split(".")[0])
            out.update(re.findall(r"\b(?:class|interface|type|enum|record)\s+([A-Za-z_$][\w$]*)", decode(change.after)))
    return out


def strip_added_supertypes(header: str, names: set[str]) -> str:
    """The header without supertypes named in `names` (and the empty implements / extends / commas left behind)."""
    for n in sorted(names, key=len, reverse=True):
        header = re.sub(rf"(?<![\w$.]){re.escape(n)}(?![\w$])(\s*<[^{{]*?>)?", " ", header)
    header = normalise_header(header)
    for _ in range(3):
        header = re.sub(r"\b(implements|extends)\s*,\s*", r"\1 ", header)
        header = re.sub(r",\s*(?=,|$|\bimplements\b|\bextends\b)", "", header)
        header = re.sub(r"\b(?:implements|extends)\s*(?=$|\bimplements\b|\bextends\b)", "", header)
        header = normalise_header(header)
    return header


def find_header_change(changes: list) -> dict | None:
    """A modified file's type header (class declaration up to '{') may only gain `implements` / `extends` of a type
    the patch creates (replace_class_header for an extracted interface); any other header change is a trick."""
    new_types = list_new_type_names(changes)
    for change in changes:
        if change.before is None or change.after is None:
            continue
        before, now = read_type_header(change.before, change.path), read_type_header(change.after, change.path)
        if before == now:
            continue
        if before is not None and now is not None and strip_added_supertypes(now, new_types) == before:
            continue
        return dict(file=change.path, line=0, text=str(now or "")[:200], before=before, after=now,
                    why=f"{Path(change.path).name}: the class header changed beyond adding a new in-patch interface "
                        f"({before!r} -> {now!r}).")
    return None


def measure_conservation(changes: list) -> dict:
    """Removed string literals and call names that reappear somewhere in the changed files after the patch, and the
    complexity sum before/after (moving code keeps complexity; deleting logic lowers it)."""
    removed_lits, removed_calls, removed_at = set(), set(), {}
    after_lits, after_calls = set(), set()
    for change in changes:
        removed, _added = list_line_changes(change.before, change.after)
        lits = literal_pattern(change.path)
        for line_no, text in removed:
            if not is_code_line(text, change.path):
                continue
            for lit in map(normalise_literal, [] if is_route_annotation_line(text) else lits.findall(text)):
                removed_lits.add(lit)
                removed_at.setdefault(("lit", lit), first_line(change.path, line_no, text))
            for name in CALL_NAME.findall(strip_literals(text, change.path)):
                if name not in NOT_CALLS:
                    removed_calls.add(name)
                    removed_at.setdefault(("call", name), first_line(change.path, line_no, text))
        for text in decode(change.after).split("\n"):
            if is_code_line(text, change.path):
                after_lits.update(map(normalise_literal, [] if is_route_annotation_line(text) else lits.findall(text)))
                after_calls.update(n for n in CALL_NAME.findall(strip_literals(text, change.path)) if n not in NOT_CALLS)
    lost_lits, lost_calls = sorted(removed_lits - after_lits), sorted(removed_calls - after_calls)
    ccn_before = sum(sum_ccn(c.before, c.path) for c in changes)
    ccn_after = sum(sum_ccn(c.after, c.path) for c in changes)
    new_files = sum(1 for c in changes if c.before is None and c.after is not None)
    return dict(literals_removed=len(removed_lits), literals_kept=len(removed_lits) - len(lost_lits), lost_literals=lost_lits[:10],
                new_files=new_files, ccn_delta_max=CCN_DELTA_MAX + CCN_DELTA_PER_NEW_FILE * new_files,
                calls_removed=len(removed_calls), calls_kept=len(removed_calls) - len(lost_calls), lost_calls=lost_calls[:10],
                ccn_before=ccn_before, ccn_after=ccn_after,
                first_lost_literal=removed_at.get(("lit", lost_lits[0])) if lost_lits else None,
                first_lost_call=removed_at.get(("call", lost_calls[0])) if lost_calls else None)


def is_route_annotation_line(text: str) -> bool:
    """A route annotation line: its path may move to the class level of a new controller (G7 checks full paths)."""
    s = text.lstrip()
    return s.startswith("@") and bool(JAVA_MAPPING.search(s) or TS_ROUTE.search(s) or TS_CONTROLLER.search(s))


def normalise_literal(lit: str) -> str:
    """'x' and "x" are the same TypeScript string (a move may switch quote style)."""
    return '"' + lit[1:-1] + '"' if lit[:1] == "'" else lit


def find_conservation_break(c: dict) -> dict | None:
    if c["lost_literals"]:
        at = c["first_lost_literal"] or {}
        return dict(at, why=f"The string literal {c['lost_literals'][0][:60]} was removed and appears nowhere after the "
                            f"patch ({len(c['lost_literals'])} lost): logic was deleted, not moved.")
    if c["calls_removed"] and c["calls_kept"] / c["calls_removed"] < CALL_NAME_KEEP_SHARE:
        at = c["first_lost_call"] or {}
        return dict(at, why=f"Only {c['calls_kept']}/{c['calls_removed']} removed method calls reappear (needs "
                            f"{int(CALL_NAME_KEEP_SHARE * 100)}%); lost: {', '.join(c['lost_calls'][:5])}: logic was deleted, not moved.")
    delta, delta_max = c["ccn_after"] - c["ccn_before"], c.get("ccn_delta_max", CCN_DELTA_MAX)
    if not CCN_DELTA_MIN <= delta <= delta_max:
        return dict(file="", line=0, text="", why=f"Complexity over the changed files goes {c['ccn_before']} -> {c['ccn_after']} "
                    f"({delta:+d}; allowed {CCN_DELTA_MIN:+d}..{delta_max:+d}): code was "
                    f"{'deleted' if delta < 0 else 'added'}, not moved.")
    return None


# ------------------------------------------------------------------ G7 API and security

@dataclass
class Endpoint:
    route: tuple            # (HTTP method, full path = class-level path + method path)
    method: str             # method name
    file: str
    annotations: str        # the method's annotation block without its route annotation
    signature: str
    security: tuple         # security annotations that guard it: its own + its class's, sorted


@dataclass
class ApiSurface:
    endpoints: list         # [Endpoint]
    class_annotations: str
    security: int           # every security annotation in the file
    other_security: int     # security annotations outside endpoint and class-level blocks


def check_api_unchanged(base: ProofBase, finding: dict, patch: Patch, after: AfterState) -> Gate:
    """Over the UNION of the patch's files: every endpoint (Spring *Mapping / n8n @Get..@Delete, keyed by HTTP
    method + full path) exists exactly as often after as before, with the same annotation block, signature and
    guarding security annotations; other security annotations keep their count; a modified file keeps its
    class-level annotations. An endpoint moved to a new controller passes, a dropped one fails."""
    checked, before_all, after_all, other = [], [], [], [0, 0]
    for change in code_changes(patch):
        before, now = read_api_surface(change.path, change.before), read_api_surface(change.path, change.after)
        checked.append(dict(file=change.path, endpoints=len(before.endpoints), security=before.security))
        if change.before is not None and change.after is not None and before.class_annotations != now.class_annotations:
            diff = dict(file=change.path, why=f"{Path(change.path).name}: the class-level annotations changed.",
                        before=before.class_annotations, after=now.class_annotations)
            return Gate.make("G7", "failed", diff["why"], dict(files=checked, difference=diff))
        before_all += before.endpoints
        after_all += now.endpoints
        other[0], other[1] = other[0] + before.other_security, other[1] + now.other_security
    diff = find_endpoint_difference(before_all, after_all) or find_security_count_difference(*other)
    if diff:
        return Gate.make("G7", "failed", diff["why"], dict(files=checked, difference=diff))
    moved = sum(1 for e in after_all if e.file not in {b.file for b in before_all if b.route == e.route})
    security = sum(len(e.security) for e in before_all) + other[0]
    moved_text = f" ({moved} moved to another file)" if moved else ""
    return Gate.make("G7", "passed", f"{len(before_all)} endpoint(s) exist exactly once after the patch{moved_text} with "
                     f"their annotations, signatures and guards; {security} security annotation(s) unchanged; class-level "
                     f"annotations unchanged.", dict(files=checked, endpoints=len(before_all), moved=moved))


def find_endpoint_difference(before: list, now: list) -> dict | None:
    by_route_before, by_route_after = group_endpoints(before), group_endpoints(now)
    for route in sorted(set(by_route_before) | set(by_route_after)):
        b, a = by_route_before.get(route, []), by_route_after.get(route, [])
        if [describe_endpoint(e) for e in b] == [describe_endpoint(e) for e in a]:
            continue
        first = (b or a)[0]
        what = describe_endpoint_change(b, a)
        return dict(file=first.file, method=first.method, route=list(route), before=[describe_endpoint(e) for e in b],
                    after=[describe_endpoint(e) for e in a],
                    why=f"{Path(first.file).name}: endpoint {first.method}() ({route[0]} /{route[1]}) {what}.")
    return None


def group_endpoints(endpoints: list) -> dict:
    out: dict = {}
    for e in endpoints:
        out.setdefault(e.route, []).append(e)
    return {k: sorted(v, key=describe_endpoint) for k, v in out.items()}


def describe_endpoint(e: Endpoint) -> tuple:
    return (e.annotations, e.signature, e.security)


def describe_endpoint_change(before: list, after: list) -> str:
    if not after:
        return "was removed"
    if not before:
        return "was added"
    if len(after) != len(before):
        return f"exists {len(after)} time(s) after, {len(before)} before"
    b, a = before[0], after[0]
    if b.security != a.security:
        return f"changed its security guards {list(b.security)} -> {list(a.security)}"
    return "changed its annotations" if b.annotations != a.annotations else "changed its signature"


def find_security_count_difference(before: int, after: int) -> dict | None:
    if before == after:
        return None
    return dict(file="", why=f"Security annotations outside endpoints {before} -> {after} over the patched files.")


def read_api_surface(path: str, blob: bytes | None) -> ApiSurface:
    if blob is None:
        return ApiSurface([], "", 0, 0)
    lines = decode(blob).split("\n")
    decl = find_type_decl_line(lines, path)
    class_block = read_annotation_block(lines, decl) if decl else ""
    class_paths = read_class_route_paths(class_block, path)
    class_security = tuple(SECURITY_ANNOTATION.findall(strip_literals(class_block, path)))
    endpoints, in_blocks = [], 0
    for fn in sorted(parse_file(path, blob).functions, key=lambda f: f.start):
        block = read_annotation_block(lines, fn.start)
        routes = read_method_routes(block, path)
        if not routes:
            continue
        own = tuple(SECURITY_ANNOTATION.findall(strip_literals(block, path)))
        in_blocks += len(own)
        rest = strip_route_annotations(block, path)
        name = fn.name.rsplit("::", 1)[-1]
        for verb, method_path in routes:
            for class_path in class_paths:
                endpoints.append(Endpoint((verb, join_route(class_path, method_path)), name, path, rest,
                                          read_signature(lines, fn.start), tuple(sorted(own + class_security))))
    security = sum(len(SECURITY_ANNOTATION.findall(strip_literals(ln, path))) for ln in lines if is_code_line(ln, path))
    return ApiSurface(endpoints, class_block, security, security - in_blocks - len(class_security))


def join_route(class_path: str, method_path: str) -> str:
    return "/".join(p.strip("/") for p in (class_path, method_path) if p.strip("/"))


def read_class_route_paths(class_block: str, path: str) -> list[str]:
    if is_typescript_path(path):
        m = TS_CONTROLLER.search(class_block)
        return [m.group(2)] if m else [""]
    m = next((m for m in JAVA_MAPPING.finditer(class_block) if m.group(1) == "Request"), None)
    return read_mapping_paths(m.group(2)) if m else [""]


def read_method_routes(block: str, path: str) -> list[tuple[str, str]]:
    """[(HTTP method, method path)] of the route annotations in one method's annotation block."""
    if is_typescript_path(path):
        out = []
        for m in TS_ROUTE.finditer(block):
            lit = re.match(r"\s*(['\"`])((?:(?!\1).)*)\1", m.group(2))
            out.append((m.group(1).upper(), lit.group(2) if lit else ""))
        return out
    out = []
    for m in JAVA_MAPPING.finditer(block):
        verb = m.group(1).upper()
        if verb == "REQUEST":
            rm = re.search(r"RequestMethod\.(\w+)", m.group(2) or "")
            verb = rm.group(1) if rm else "ANY"
        out += [(verb, p) for p in read_mapping_paths(m.group(2))]
    return out


def read_mapping_paths(args: str | None) -> list[str]:
    """Paths of a Spring mapping's arguments: positional or value= / path=, a single literal or a {..} list."""
    inner = (args or "").strip()[1:-1].strip()
    if not inner:
        return [""]
    named = re.search(r"\b(?:value|path)\s*=\s*(\{[^}]*\}|\"(?:[^\"\\]|\\.)*\")", inner)
    target = named.group(1) if named else inner if inner.startswith(("\"", "{")) else ""
    if target.startswith("{"):
        lits = STRING_LITERAL.findall(target[:target.index("}") + 1] if "}" in target else target)
    else:
        lits = STRING_LITERAL.findall(target)[:1]
    return [lit[1:-1] for lit in lits] or [""]


def strip_route_annotations(block: str, path: str) -> str:
    """The annotation block without its route annotation (the path may move to the class level of a new controller)."""
    pattern = TS_ROUTE if is_typescript_path(path) else JAVA_MAPPING
    return " ".join(pattern.sub("@Route", block).split())


def read_annotation_block(lines: list[str], start: int) -> str:
    """The annotation lines directly above 1-based line `start` (multi-line annotations included), normalised."""
    out, i = [], start - 2
    while i >= 0:
        s = lines[i].strip()
        if not s or s.endswith((";", "{", "}", "*/")) or s.startswith(("*", "/*", "//")):
            break
        out.append(s)
        i -= 1
    return " ".join(" ".join(reversed(out)).split())


def read_signature(lines: list[str], start: int) -> str:
    out = []
    for ln in lines[start - 1:start + 9]:
        out.append(ln.split("{", 1)[0].strip())
        if "{" in ln or ln.rstrip().endswith(";"):
            break
    return " ".join(" ".join(out).split())



# ------------------------------------------------------------------ G5 source compile

def check_source_compile(base: ProofBase, finding: dict, patch: Patch, compile_check=None, ts_check=None) -> Gate:
    """Java: pure-text import rule (always) + JDT before/after compile of the changed files and their dependents.
    TypeScript: tsc before/after type-check. A mixed patch runs both; it passes only when every language passed."""
    has_java = any(p.endswith(".java") for p in patch.changes)
    has_ts = any(is_typescript_path(p) for p in patch.changes)
    if not has_java and not has_ts:
        return Gate.make("G5", "not_applicable", "No Java or TypeScript file changed; nothing to compile.", {})
    unresolved = find_unresolved_type_refs(base, patch) if has_java else []
    if unresolved:
        u = unresolved[0]
        return Gate.make("G5", "failed", f"{Path(u['file']).name}:{u['line']} uses {u['type']} without importing it "
                         f"({len(unresolved)} unresolved type name(s)).", dict(import_rule="failed", unresolved=unresolved[:10]))
    results = []
    if has_java:
        results.append(("JDT", run_compile_check(base, patch, compile_check)))
    if has_ts:
        results.append(("tsc", run_ts_check(base, patch, ts_check)))
    return judge_compile_results(results, has_java)


def judge_compile_results(results: list[tuple[str, dict]], has_java: bool) -> Gate:
    """One gate from the per-language results: failed if any has new errors, passed only if all ran clean."""
    evidence = dict(import_rule="passed" if has_java else "not_applicable", tools=[tool for tool, _ in results],
                    new_errors=[e for _, r in results for e in (r.get("new_errors") or [])][:MAX_LISTED])
    for tool, r in results:
        evidence["jdt" if tool == "JDT" else "tsc"] = {k: v for k, v in r.items() if k != "new_errors"}
    for tool, r in results:
        new_errors = r.get("new_errors") or []
        if r.get("status") == "ok" and new_errors:
            e = new_errors[0]
            return Gate.make("G5", "failed", f"{tool}: {len(new_errors)} new compile error(s), first "
                             f"{Path(str(e.get('file'))).name}:{e.get('line')} {str(e.get('message'))[:120]}.", evidence)
    rule = "import rule passed; " if has_java else ""
    not_ok = [(tool, r) for tool, r in results if r.get("status") != "ok"]
    if not_ok:
        tool, r = not_ok[0]
        return Gate.make("G5", "not_run", f"{rule.capitalize()}{tool} {'compile' if tool == 'JDT' else 'type-check'} not run: "
                         f"{r.get('reason') or 'tool missing'}.", evidence)
    parts = [f"{tool} {'compiled' if tool == 'JDT' else 'type-checked'} {r.get('units_checked', 0)} unit(s) before and "
             f"after: 0 new errors ({r.get('errors_before', 0)} before, {r.get('errors_after', 0)} after, excused "
             f"{len(r.get('excused') or [])})" for tool, r in results]
    return Gate.make("G5", "passed", "; ".join(parts) + ("; import rule passed." if has_java else "."), evidence)


def run_compile_check(base: ProofBase, patch: Patch, compile_check=None) -> dict:
    if compile_check is None:
        try:
            from repojudge.integrations import jdt_check
        except ImportError:
            return dict(status="not_run", reason="integrations/jdt_check is not installed")
        compile_check = jdt_check.compile_before_and_after
    changed = {p: b for p, b in patch.changed_blobs().items() if not is_typescript_path(p)}
    return compile_check(base.repo, base.b_sha, changed, extra_units=list_dependent_units(base, patch, ".java"))


def run_ts_check(base: ProofBase, patch: Patch, ts_check=None) -> dict:
    if ts_check is None:
        try:
            from repojudge.integrations import tsc_check
            ts_check = tsc_check.compile_before_and_after_ts
        except (ImportError, AttributeError):
            return dict(status="not_run", reason="integrations/tsc_check is not installed")
    changed = {p: b for p, b in patch.changed_blobs().items() if not p.endswith(".java")}
    try:
        return ts_check(base.repo, base.b_sha, changed, extra_units=list_dependent_units(base, patch, TS_EXTS))
    except Exception as e:  # noqa: BLE001 - a broken checker must not crash the run; the gate stays not_run
        return dict(status="not_run", reason=f"tsc check crashed: {type(e).__name__}: {e}"[:200])


def list_dependent_units(base: ProofBase, patch: Patch, exts=".java") -> list[str]:
    """Files of the given language that import a changed file (file graph predecessors), capped."""
    g = base.snap.model.file_graph
    out = set()
    for path in patch.changes:
        if path in g:
            out.update(q for q in g.predecessors(path) if q.endswith(exts))
    return sorted(out - set(patch.changes))[:MAX_EXTRA_UNITS]


def find_unresolved_type_refs(base: ProofBase, patch: Patch) -> list[dict]:
    """Type names the patch newly relies on (new references, or references whose import it removed) that are neither
    imported, same-package, java.lang, a type parameter, nor declared in the file."""
    types_by_package = list_types_by_package(base, patch)
    out = []
    for change in java_changes(patch):
        if change.after is None:
            continue
        out += find_unresolved_in_file(change, types_by_package)
    return out


def list_types_by_package(base: ProofBase, patch: Patch) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for p, f in base.snap.files.items():
        if f.lang == "java":
            out.setdefault(f.package, set()).add(Path(p).stem)
    for change in java_changes(patch):
        if change.after is not None:
            out.setdefault(parse_file(change.path, change.after).package, set()).add(Path(change.path).stem)
    return out


def find_unresolved_in_file(change, types_by_package: dict[str, set[str]]) -> list[dict]:
    after_sf = parse_file(change.path, change.after)
    before_sf = parse_file(change.path, change.before) if change.before else None
    imported_after = {raw.rsplit(".", 1)[-1] for raw, _ in after_sf.imports}
    if any(raw.endswith("*") for raw, _ in after_sf.imports):
        return []          # a wildcard import can supply any name: the text rule cannot decide (JDT does)
    refs_after = dict(after_sf.type_refs)
    refs_before = {n for n, _ in before_sf.type_refs} if before_sf else set()
    imported_before = {raw.rsplit(".", 1)[-1] for raw, _ in before_sf.imports} if before_sf else set()
    candidates = (set(refs_after) - refs_before) | ((imported_before - imported_after) & set(refs_after))
    text = decode(change.after)
    code = "\n".join(strip_literals(ln) for ln in text.split("\n") if is_code_line(ln))
    same_package = types_by_package.get(after_sf.package, set())
    out = []
    for name in sorted(candidates):
        if name in imported_after or name in same_package or name in JAVA_LANG or is_declared_in(name, text) \
                or not is_bare_use(name, code):
            continue
        out.append(dict(file=change.path, line=refs_after[name], type=name))
    return out


def is_declared_in(name: str, text: str) -> bool:
    n = re.escape(name)
    type_param = rf"<\s*(?:\w+(?:\s+extends\s+[\w.<>?, &]+?)?\s*,\s*)*{n}(?:\s+extends\b|\s*[,>])"
    return bool(re.search(rf"\b(?:class|interface|enum|record)\s+{n}\b", text)              # a nested / own type
                or re.search(rf"\b(?:class|interface|record)\s+\w+\s*{type_param}", text)    # class type parameter
                or re.search(rf"(?:^|[\s(]){type_param}", text, re.M)                        # method type parameter
                or re.search(rf"[\w>\]]\s+{n}\s*(?:=|;|,|\))", text))                     # field / constant


def is_bare_use(name: str, code: str) -> bool:
    return bool(re.search(rf"(?<![\w.$]){re.escape(name)}\b", code))


# ------------------------------------------------------------------ G8 project build, G9 tests

def check_project_build(base: ProofBase, patch: Patch, env_finder=None, tree_compiler=None) -> Gate:
    """Compile the patched tree with the prepared build environment (Gradle / Maven in Docker)."""
    if env_finder is None or tree_compiler is None:
        try:
            from repojudge.integrations import build_check
        except ImportError:
            return Gate.make("G8", "not_run", "Project build not run: integrations/build_check is not installed.", {})
        env_finder, tree_compiler = env_finder or build_check.find_ready_build_env, tree_compiler or build_check.compile_patched_tree
    name = Path(base.repo).name
    if not any(p.endswith(".java") for p in patch.changes):
        return Gate.make("G8", "not_run", f"Project build not run: no build environment for {name} (TypeScript or "
                         "manifest-only patch).", {})
    env = env_finder(name, base.b_sha)
    if env is None:
        return Gate.make("G8", "not_run", f"Project build not run: no build environment for {name} (build environment "
                         "not prepared for this commit).", {})
    r = tree_compiler(env, patch.changed_blobs())
    evidence = dict(status=r.get("status"), seconds=r.get("seconds"), task=r.get("task"), jdk=r.get("jdk"),
                    gradle=r.get("gradle"), reason=r.get("reason"), errors=(r.get("errors") or [])[:MAX_LISTED])
    if r.get("status") == "passed":
        return Gate.make("G8", "passed", f"{r.get('task') or 'compile'} passed on the patched tree in "
                         f"{float(r.get('seconds') or 0):.0f} s (JDK {r.get('jdk') or '?'}).", evidence)
    if r.get("status") == "failed":
        errs = r.get("errors") or []
        first = f", first {Path(str(errs[0].get('file'))).name}:{errs[0].get('line')} {str(errs[0].get('message'))[:100]}" if errs else ""
        return Gate.make("G8", "failed", f"{r.get('task') or 'compile'} failed on the patched tree with {len(errs)} error(s){first}.",
                         evidence)
    return Gate.make("G8", "not_run", f"Project build not run: {r.get('reason') or 'unknown reason'}.", evidence)


def list_tests_not_run(base: ProofBase, finding: dict) -> Gate:
    subject = subject_file(finding) or ""
    stem = Path(subject).stem
    tests = sorted(p for p, r in base.snap.roles.items() if r == "test" and stem and stem in Path(p).name)
    return Gate.make("G9", "not_run", f"Tests not run: {TESTS_NOT_RUN_REASON}" +
                     (f" ({len(tests)} related test file(s) listed)." if tests else "."),
                     dict(related_tests=tests[:20], reason=TESTS_NOT_RUN_REASON))


def build_blocked_gate(gate_id: str, by: str) -> Gate:
    return Gate.make(gate_id, "not_run", f"Not run: blocked by {by}.", dict(blocked_by=by))
