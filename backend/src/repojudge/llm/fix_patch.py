"""Fix Proof, the LLM part: ask for a code patch (as structured edits) for ONE design finding, read the answer strictly.

Input: the packet from judge/fix_proof.build_patch_packet (plain dict; `llm` imports nothing outside llm/). The model
answers with edits in the contract's schema (replace_method, delete_method, add_members, add_imports, remove_imports,
create_file); judge/patch_apply applies them and the Fix Proof gates (L1 structural, L2 JDT compile, L3 Gradle build)
decide. This module never judges a patch itself: it only builds the prompt, calls (with cache, ledger and budget, like
llm/fix_plan.py), and checks the reply's SHAPE (parse_edits). On a rejected attempt, build_retry_feedback turns the
failed gate into the next prompt. Without a key only fix_proof_plan.json (exact prompts + estimated cost) is written.
"""
from __future__ import annotations

import functools
import hashlib
import json
import re
import time
from pathlib import Path

from repojudge.llm import client as llm_client

MAX_TOKENS = 32000          # whole method bodies (+ thinking tokens count toward it); 16000 cut FileResource
LARGE_MAX_TOKENS = 32000    # split / extract strategies write whole new classes or modules
EFFORT = "medium"
TIMEOUT_S = 300
EST_OUTPUT_TOKENS = 4000    # cost preview only: a typical edit set for one controller
LARGE_EST_OUTPUT_TOKENS = 10000
STRATEGIES = ("move_method", "split_controller", "extract_class", "extract_interface", "split_module",
              "declare_dependency")
LARGE_STRATEGIES = frozenset({"split_controller", "extract_class", "extract_interface", "split_module"})
TS_SUFFIXES = (".ts", ".tsx", ".mts", ".cts")
RELATED_SOURCE_KEYS = ("source", "numbered_source")
PLAN_MODELS = ("claude-sonnet-5-5", "claude-haiku-5-5")
MAX_EDITS = 80
EVIDENCE_LINES = 20          # retry feedback: lines of gate evidence per failed gate
EVIDENCE_LINE_CHARS = 600
G1_EVIDENCE_CHARS = 3000     # the full EditError (with the methods / fields available and their lines)
G5_ERRORS = 10               # first new compile errors shown on a retry
RAW_REPLY_SUFFIX = ".raw.txt"
NO_EDITS = "the AI returned no edits"
JSON_ONLY_LINE = "Answer with ONE JSON object only, no prose, no code fences:\n"
FORMAT_RULE = (
    "Answer in exactly this format and nothing else (no prose before or after, no markdown fences): first ONE JSON "
    "object; inside it every code text (`new_source`, `source`, `new_header`) is only a placeholder string "
    "\"@@BLOCK n@@\" (n = 1, 2, 3, ...). After the JSON object write every block, verbatim and unescaped, as\n"
    "<<<BLOCK n\n<the code>\nBLOCK n>>>\n"
    "replace_method and delete_method also work on a FIELD: name the field and its declaration line; replace_method "
    "then replaces the whole field declaration (through its ';'), delete_method removes it.\n"
    "The JSON object:\n")
BLOCK_PATTERN = re.compile(r"<<<BLOCK (\d+)[ \t]*\r?\n(.*?)\r?\n?[ \t]*BLOCK \1>>>", re.S)
BLOCK_OPEN = re.compile(r"<<<BLOCK (\d+)")
PLACEHOLDER = re.compile(r"^\s*@@BLOCK (\d+)@@\s*$")
SOURCE_KEYS = ("subject_source", "target_service_source")
EDIT_FIELDS = {
    "replace_method": {"op", "file", "method", "start_line", "new_source"},
    "delete_method": {"op", "file", "method", "start_line"},
    "add_members": {"op", "file", "position", "source"},
    "add_imports": {"op", "file", "imports"},
    "remove_imports": {"op", "file", "imports"},
    "create_file": {"op", "file", "source"},
    "replace_class_header": {"op", "file", "class", "new_header"},
}
OPTIONAL_FIELDS = {"add_members": {"class"}}
TS_MEMBER_POSITIONS = ("fields", "methods", "module_end")
IMPORT_NAME = re.compile(r"^(static\s+)?[A-Za-z_$][\w$]*(\.[A-Za-z_$][\w$]*)*(\.\*)?$")
TS_IMPORT_STATEMENT = re.compile(
    r"^import\s+(?:type\s+)?(?:[\w$]+\s*,?\s*)?(?:\{[^{}]*\}|\*\s+as\s+[\w$]+)?\s*from\s*(['\"])[^'\"\n]+\1\s*;?$"
    r"|^import\s+(['\"])[^'\"\n]+\2\s*;?$", re.S)
METHOD_NAME = re.compile(r"^[A-Za-z_$][\w$]*$")

SYSTEM = (
    "You are a senior Java / Spring engineer doing a Move Method refactoring on a real code base. You get ONE design "
    "finding (a controller that is too complex: its WMC, the sum of its methods' cyclomatic complexity, is above the "
    "bar), the numbered source of the controller and of its target service at commit B, and the methods to move. "
    "Move the business logic out of the controller's endpoints into the service so that the controller's WMC drops to "
    "at most `wmc_must_reach` from the packet, without changing what the application does.\n"
    "Answer with ONE JSON object only, no prose, no code fences:\n"
    '{"summary": "one sentence", "edits": [...], "moved": [{"from": "Controller.method", "to": "Service.method"}]}\n'
    "Edit operations (line numbers are the numbered lines you were shown, commit B):\n"
    '  {"op": "replace_method", "file": F, "method": NAME, "start_line": N, "new_source": "<signature line .. closing '
    'brace>"}  replaces the method from its signature line (N) through its closing brace; annotations above it stay. '
    "A constructor is a method named like its class.\n"
    '  {"op": "delete_method", "file": F, "method": NAME, "start_line": N}  removes the method with its Javadoc and '
    "annotations.\n"
    '  {"op": "add_members", "file": F, "position": "fields" | "methods", "source": "<java members>"}  fields go after '
    "the last field, methods before the class's final brace.\n"
    '  {"op": "add_imports", "file": F, "imports": ["a.b.Type"]}   {"op": "remove_imports", "file": F, "imports": [..]}\n'
    '  {"op": "create_file", "file": F, "source": "package ...;\\n..."}\n'
    "Rules (every patch is machine-checked; breaking one rejects it):\n"
    "1. Keep every endpoint's signature and annotations exactly (name, parameters, parameter annotations, return "
    "type): only replace endpoint bodies. new_source starts at the signature line, never with an annotation ('@').\n"
    "2. The controller keeps the HTTP concerns: ResponseEntity, HttpHeaders, HeaderUtil, exceptions that map to an HTTP "
    "status, request/response DTO handling, authorization checks that decide the HTTP answer.\n"
    "3. The service gets the business logic. It must not import web or HTTP types (ResponseEntity, HttpStatus, "
    "HttpHeaders, servlet, web.bind.annotation) and must not use fully qualified names to avoid imports; return "
    "domain values or DTOs.\n"
    "4. Keep every validation, check, exception and message string verbatim; move code, never drop it.\n"
    "5. Inject missing collaborators through the existing constructor: replace the constructor with replace_method "
    "and add the field with add_members position fields.\n"
    "6. Import every type you use with add_imports (in the file that uses it). Remove imports and private helpers that "
    "become unused in the controller (remove_imports, delete_method).\n"
    "7. No new annotations except @Override; no @SuppressWarnings, NOSONAR or NOPMD.\n"
    "8. Do not touch tests, build files, resources or CI configuration. Edit only `allowed_files`, plus at most one new "
    "file inside `allowed_new_dir`.\n"
    "9. Edits on one file must not overlap. Every edit names the file it changes.\n"
    "Goal: after your edits the controller's WMC is <= wmc_must_reach and everything still compiles."
)


# ---------------------------------------------------------------- strategy- and language-aware system prompt
# SYSTEM above is the v1 prompt (Java Move Method for a brain controller); build_system returns it unchanged for that
# case, so v1 prompts and cache keys stay byte-for-byte the same. Every other case gets CORE + language + strategy.

LANGUAGE_NAMES = dict(java="Java / Spring", typescript="TypeScript / Node.js")

CORE_INTRO = (
    "You are a senior {language} engineer doing ONE behaviour-preserving refactoring on a real code base. You get ONE "
    "design finding, the strategy to apply (`strategy` in the packet, with a paragraph on how), the numbered sources "
    "of the files involved at commit B (subject, target and `related` files) and the success criteria. Apply the "
    "strategy so that every success criterion in the packet holds after your edits, without changing what the "
    "application does.\n"
    "Answer with ONE JSON object only, no prose, no code fences:\n"
    '{{"summary": "one sentence", "edits": [...], "moved": [{{"from": "Old.member", "to": "New.member"}}]}}\n'
    "Edit operations (line numbers are the numbered lines you were shown, commit B):\n"
    '  {{"op": "replace_method", "file": F, "method": NAME, "start_line": N, "new_source": "<signature line .. closing '
    'brace>"}}  replaces the method from its signature line (N) through its closing brace; annotations / decorators '
    "above it stay. A constructor is a method named like its class{ctor_note}.\n"
    '  {{"op": "delete_method", "file": F, "method": NAME, "start_line": N}}  removes the method with its doc comment '
    "and annotations / decorators.\n"
    '  {{"op": "add_members", "file": F, "position": "fields" | "methods", "source": "<members>"}}  fields go after '
    "the last field, methods before the class's final brace.\n"
    "{members_note}"
    "  {imports_ops}\n"
    '  {{"op": "create_file", "file": F, "source": "<the whole new file>"}}\n'
)

CORE_RULES = (
    "Rules (every patch is machine-checked; breaking one rejects it):\n"
    "1. Behaviour stays identical: keep every validation, check, thrown error, log line and message string verbatim; "
    "move code, never drop or rewrite logic.\n"
    "2. Keep every endpoint's and every public member's signature and annotations / decorators exactly (name, "
    "parameters, parameter annotations, return type, route path, HTTP method, auth / permission annotations). "
    "new_source starts at the signature line, never with an annotation ('@').\n"
    "3. Moving a member means: add it in the new place (add_members or create_file) AND delete it from the old place "
    "(delete_method). Never leave two copies; update every caller shown to you.\n"
    "4. Import every type or symbol you use, in the file that uses it (add_imports); never use fully qualified names "
    "to avoid an import. Remove imports, fields and private helpers that become unused (remove_imports, "
    "delete_method).\n"
    "5. No suppressions: no @SuppressWarnings, NOSONAR, NOPMD, @ts-ignore, @ts-expect-error, eslint-disable, and no "
    "new `any` or casts to silence the compiler. New annotations / decorators only on a NEW class or its members and "
    "only those the strategy needs (copied from the class you split), plus @Override.\n"
    "6. Do not touch tests, build files, resources or CI configuration. Edit only `allowed_files`; create new files "
    "only at the paths in `allowed_new_files` (or inside `allowed_new_dir` when the packet gives one).\n"
    "7. Edits on one file must not overlap. Every edit names the file it changes.\n"
    "8. Everything must still compile ({compiler}) and the finding must be gone on re-analysis: meet "
    "`success_criteria` (or `wmc_must_reach`) from the packet.\n"
)

LANGUAGE_RULES = dict(
    java=(
        "Java: one top-level type per new file, file name = type name, package line matching the folder. "
        "Inject collaborators through the constructor (Spring constructor injection): replace the constructor with "
        "replace_method and add the final field with add_members position fields. Imports are qualified names.\n"),
    typescript=(
        "TypeScript: imports are FULL statements, exactly as they appear in the file, e.g. "
        "\"import { X } from './x';\" or \"import type { Y } from '@/y';\"; remove_imports names the whole statement "
        "as written in the source. Use the repo's style for module specifiers (relative paths without file "
        "extension, or the path aliases you see in the sources); `import type` for type-only use. A new module "
        "exports what others import (`export class`, `export function`, `export interface`, `export type`). "
        "replace_method / delete_method work on class methods, module-level functions and module-level declarations "
        "(export const / type / interface / enum NAME, through the end of the statement) by name. remove_imports with "
        "{\"from\": \"./x\"} also removes a barrel's re-export `export * from './x'` / `export { a } from './x'`; "
        "add a new re-export with add_members position module_end. Keep decorators "
        "(@RestController('/path'), @Get('/x'), @GlobalScope(...), @Service(), ...) exactly. With dependency "
        "injection (@Service() / Container), a new class gets @Service() and receives its dependencies as "
        "constructor parameters (`private readonly x: X`), like the existing classes.\n"),
)

COMPILERS = dict(java="Eclipse JDT, source level", typescript="tsc --noEmit")

STRATEGY_RULES = dict(
    move_method=(
        "Strategy move_method: move the business logic out of the subject's methods into the target (target_service "
        "/ target_service_file in the packet) so the subject's metric drops below the bar. The subject keeps the HTTP "
        "concerns (response objects, status codes, headers, errors that map to an HTTP status, request / response DTO "
        "handling, authorization checks that decide the HTTP answer); the target gets the business logic and must not "
        "import web or HTTP types (Java: ResponseEntity, HttpStatus, HttpHeaders, servlet, web.bind.annotation; TS: "
        "express Request / Response). It returns domain values or DTOs. Inject the target into the subject if it is "
        "not injected yet.\n"),
    split_controller=(
        "Strategy split_controller: move groups of endpoints (route groups named in the packet; otherwise endpoints "
        "that share a path prefix or a sub-resource) into NEW controller classes, one create_file per new class. Each "
        "moved endpoint keeps its exact signature, annotations / decorators, path and HTTP method, and its body "
        "unchanged. Copy the class-level routing annotations of the old controller to each new one (Java: "
        "@RestController, @RequestMapping(\"...\") with the same base path, @Profile / @Lazy / security annotations "
        "on the class; TS: @RestController('/same-base') and the class-level decorators), so every URL stays the "
        "same. Each new controller injects ONLY the services its endpoints use. Delete every moved endpoint (and the "
        "private helpers only it used, moved along) from the old controller, then remove the old controller's "
        "constructor parameters, fields and imports that became unused. Never change an endpoint's behaviour.\n"),
    extract_class=(
        "Strategy extract_class: move the methods named in the packet, plus the fields only they use, into a NEW "
        "class (create_file at the given path). The old class keeps its public API: each moved public method stays "
        "in the old class as a one-line delegation to the new class (same signature), private moved methods are "
        "deleted. The old class gets an instance of the new class through its constructor (dependency injection: "
        "register the new class like its siblings, e.g. @Service / @Component in Java, @Service() in TS) or creates "
        "it in a field initializer when the class is not injected. The new class receives the collaborators the "
        "moved code needs through its own constructor. Move code verbatim.\n"),
    extract_interface=(
        "Strategy extract_interface: create a NEW interface (Java `public interface`, TS `export interface`) at the "
        "given path that declares exactly the methods / members the listed dependents use from the subject "
        "(signatures copied from the subject, nothing more). Make the subject implement it with ONE edit "
        "{\"op\": \"replace_class_header\", \"file\": F, \"class\": \"<Subject>\", \"new_header\": \"public class "
        "<Subject> extends A implements B, <Interface> {\"}: new_header is the whole declaration from the modifiers "
        "through the opening '{' (Java: keep the existing modifiers, generics, `extends` and `implements` and add "
        "`<Interface>` to `implements`; TS: `export class <Subject> implements <Interface> {`, keeping `export`, "
        "`abstract`, `extends` and existing `implements`); annotations / decorators above the class stay and are not "
        "part of new_header. Import the interface in the subject's file when it lives in another package / module. "
        "Then change ONLY the "
        "listed dependents: their declared types (fields, parameters, variables, return types) and their imports go "
        "from the subject to the interface. Keep dependency injection working: Spring injects the single "
        "implementation by interface type; with TS @Service() / Container a constructor parameter is the runtime "
        "token, so keep injected constructor parameters typed as the concrete class and use the interface for the "
        "other declarations. Never change behaviour.\n"),
    split_module=(
        "Strategy split_module (TypeScript): move the function / constant groups named in the packet into NEW "
        "modules (create_file at the given paths), each exporting what it holds and importing what it needs. Delete "
        "the moved functions from the old module and RE-EXPORT them from the old path (e.g. \"export { a, b } from "
        "'./new-module';\" in an add_members position methods edit, or as part of a new file), so every existing "
        "import of the old module keeps working unchanged. Do not change the moved code.\n"),
    declare_dependency=(
        "Strategy declare_dependency: the code depends on a module that its manifest (pom.xml / package.json) does "
        "not declare. When the manifest is in allowed_files the fix is a manifest change described in the packet; "
        "otherwise route the use through a module the manifest already declares (named in the packet), changing only "
        "the imports and the calls that need them. Never edit lock files.\n"),
)


def read_strategy_name(packet: dict) -> str:
    """The packet's strategy id (a string, or {"name"/"id": ...}); v1 packets without one are move_method."""
    value = packet.get("strategy")
    if isinstance(value, dict):
        value = value.get("name") or value.get("id")
    return value if isinstance(value, str) and value in STRATEGIES else "move_method"


def read_language(packet: dict) -> str:
    """"java" or "typescript": the packet's `language`, else the subject file's extension."""
    value = str(packet.get("language") or packet.get("lang") or "").lower()
    if value in ("ts", "typescript", "tsx"):
        return "typescript"
    if value == "java":
        return "java"
    return "typescript" if is_ts_path(packet.get("subject_file") or "") else "java"


def is_ts_path(path: str) -> bool:
    return isinstance(path, str) and path.endswith(TS_SUFFIXES)


def is_v1_packet(packet: dict) -> bool:
    """Java Move Method on a brain controller: the v1 prompt, unchanged."""
    return (read_strategy_name(packet) == "move_method" and read_language(packet) == "java"
            and packet.get("kind") in (None, "brain_controller"))


def build_system(packet: dict) -> str:
    """The system prompt for this packet: v1 SYSTEM, or core rules + language block + strategy block."""
    if is_v1_packet(packet):
        return use_block_format(SYSTEM)
    language = read_language(packet)
    return use_block_format("".join([build_core_intro(language), CORE_RULES.format(compiler=COMPILERS[language]),
                                     LANGUAGE_RULES[language], STRATEGY_RULES[read_strategy_name(packet)]]))


def use_block_format(system: str) -> str:
    """Code travels in <<<BLOCK n ... BLOCK n>>> sections after the JSON: Java / TS source inside JSON strings (quotes,
    backslashes, newlines) was the cause of "model reply is not a JSON object"."""
    return system.replace(JSON_ONLY_LINE, FORMAT_RULE)


def build_core_intro(language: str) -> str:
    if language == "typescript":
        imports_ops = ('{"op": "add_imports", "file": F, "imports": ["import { X } from \'./x\';"]}   '
                       '{"op": "remove_imports", "file": F, "imports": ["<the import statement as written>" | '
                       '{"from": "./x"} | {"from": "./x", "name": "X"}]}')
        ctor_note = " (TS: `constructor`); NAME may also be 'Class.method' or 'get name'"
        members_note = ('  add_members also takes "position": "module_end" (module-level code appended at the end of '
                        'the file: functions, constants, re-exports) and an optional "class": "Name" (default: the '
                        'first class in the file).\n')
    else:
        imports_ops = ('{"op": "add_imports", "file": F, "imports": ["a.b.Type"]}   '
                       '{"op": "remove_imports", "file": F, "imports": [..]}')
        ctor_note = "; NAME may also be 'Class.method'"
        members_note = '  add_members takes an optional "class": "Name" (default: the first class in the file).\n'
    return CORE_INTRO.format(language=LANGUAGE_NAMES[language], imports_ops=imports_ops, ctor_note=ctor_note,
                             members_note=members_note)


def read_max_tokens(packet: dict) -> int:
    return LARGE_MAX_TOKENS if read_strategy_name(packet) in LARGE_STRATEGIES else MAX_TOKENS


def read_est_output_tokens(packet: dict) -> int:
    return LARGE_EST_OUTPUT_TOKENS if read_strategy_name(packet) in LARGE_STRATEGIES else EST_OUTPUT_TOKENS



# ---------------------------------------------------------------- prompt

def build_user_message(packet: dict, feedback: dict | None) -> str:
    """The packet as compact JSON (sources taken out) + the numbered sources; on a retry, the rejection."""
    parts = ["Finding packet (JSON):", json.dumps(strip_sources(packet), sort_keys=True, separators=(",", ":"))]
    parts += render_numbered_sources(packet)
    if feedback:
        parts.append(render_retry_feedback(feedback))
    parts.append("Return the JSON object now.")
    return "\n\n".join(parts)


def strip_sources(packet: dict) -> dict:
    """The packet without source texts; `related` keeps its entries minus their source (v1 packets: unchanged)."""
    out = {k: v for k, v in packet.items() if k not in SOURCE_KEYS}
    if "related" in out:
        out["related"] = [strip_related_source(r) for r in list_related(packet)]
    return out


def strip_related_source(entry: dict) -> dict:
    return {k: v for k, v in entry.items() if k not in RELATED_SOURCE_KEYS}


def list_related(packet: dict) -> list[dict]:
    """`related` as [{file, source, ...}]: accepts a list of dicts (file/path + source/numbered_source) or a
    {path: source} mapping."""
    value = packet.get("related")
    if isinstance(value, dict):
        return [dict(file=k, source=v) for k, v in value.items()]
    if not isinstance(value, list):
        return []
    return [dict(r, file=r.get("file") or r.get("path")) for r in value if isinstance(r, dict)]


def render_numbered_sources(packet: dict) -> list[str]:
    files = dict(subject_source=packet.get("subject_file"), target_service_source=packet.get("target_service_file"))
    parts = [f"Numbered source of {files[k] or k} at commit B:\n{packet[k]}"
             for k in SOURCE_KEYS if isinstance(packet.get(k), str) and packet[k]]
    return parts + render_related_sources(packet)


def render_related_sources(packet: dict) -> list[str]:
    parts = []
    for r in list_related(packet):
        source = next((r[k] for k in RELATED_SOURCE_KEYS if isinstance(r.get(k), str) and r[k]), None)
        if source:
            parts.append(f"Numbered source of {r.get('file') or 'related file'} at commit B (related):\n{source}")
    return parts


def render_retry_feedback(feedback: dict) -> str:
    if feedback.get("kind") == "no_answer":
        return render_no_answer_feedback(feedback)
    parts = [render_gate_feedback(feedback)]
    parts += [render_gate_feedback(g, also=True) for g in feedback.get("more_gates") or []]
    parts.append(f"Your previous edits: {json.dumps(feedback.get('edits') or [], separators=(',', ':'))}\n"
                 "Return a corrected complete edit set (all edits again, not only the changes).")
    return "\n".join(parts)


def render_gate_feedback(gate: dict, also: bool = False) -> str:
    evidence = "\n".join(gate.get("evidence_lines") or []) or "(none)"
    head = "It also failed gate" if also else "Your previous edits were rejected by gate"
    return f"{head} {gate.get('gate_id')} {gate.get('gate_name')}: {gate.get('summary')}.\nEvidence:\n{evidence}"


def render_no_answer_feedback(feedback: dict) -> str:
    """The previous reply gave no usable edits: say why and what to do instead."""
    problem, error = feedback.get("problem"), feedback.get("error") or ""
    if problem == "truncated":
        return (f"Your previous reply was cut off at the output limit ({error}). Be concise: only the edits, no "
                "comments, no explanations, no unchanged code; keep the summary to one short sentence.")
    if problem == "no_edits":
        return (f"Your previous reply contained no edits (your summary: {feedback.get('summary') or '-'}). The "
                "strategy is possible with the edit operations given (replace_method / delete_method also work on "
                "fields and constructors; every numbered line shown is editable). Return the edits now. Only if the "
                "refactoring is truly impossible, return \"edits\": [] with a summary that starts with "
                "\"impossible:\" and gives the precise reason.")
    return (f"Your previous reply could not be read ({error}). Follow the answer format exactly: the JSON object "
            "first, every code text as \"@@BLOCK n@@\", then the <<<BLOCK n ... BLOCK n>>> sections.")


def build_retry_feedback(edits: list[dict], gate_json: dict, more_gates: list[dict] | None = None) -> dict:
    """What the next attempt is told: the failed gate (and any other failed gate) with its full evidence, and the
    rejected edits."""
    return dict(build_gate_feedback(gate_json), edits=list(edits or []),
                more_gates=[build_gate_feedback(g) for g in more_gates or []])


def build_gate_feedback(gate_json: dict) -> dict:
    return dict(gate_id=gate_json.get("id"), gate_name=gate_json.get("name"), summary=gate_json.get("summary", ""),
                evidence_lines=render_gate_evidence(gate_json.get("id"), gate_json.get("evidence") or {}))


def build_no_answer_feedback(problem: str | None, error: str | None, summary: str = "") -> dict:
    """Feedback after an attempt without usable edits (cut at max_tokens, unreadable reply, no edits)."""
    return dict(kind="no_answer", problem=problem, error=(error or "")[:300], summary=(summary or "")[:500])


def classify_no_answer(error: str | None, has_reply: bool) -> str | None:
    """"truncated" | "unreadable" | "no_edits" for a retryable answer problem; None for no key / budget / network."""
    text = (error or "").lower()
    if "max_tokens" in text or "cut off" in text:
        return "truncated"
    if "not readable" in text or "not a json" in text or "edit " in text or "edits must" in text:
        return "unreadable"
    if has_reply and (not error or error == NO_EDITS):
        return "no_edits"
    return None


def render_gate_evidence(gate_id: str | None, evidence) -> list[str]:
    """Gate evidence for the retry prompt: G1 the full EditError, G5 the first new compile errors, every other gate
    its evidence keys (metric numbers, what is still found, offending lines)."""
    if not isinstance(evidence, dict):
        return [str(evidence)[:EVIDENCE_LINE_CHARS]]
    if gate_id == "G1" and evidence.get("error"):
        return [f"error: {str(evidence['error'])[:G1_EVIDENCE_CHARS]}"]
    if gate_id in ("G5", "G8"):
        return render_compile_evidence(evidence)
    return render_evidence_lines(evidence)


def render_compile_evidence(evidence: dict) -> list[str]:
    """unresolved type names + the first G5_ERRORS new compile errors as file:line message."""
    lines = [f"unresolved: {u.get('file', '').rsplit('/', 1)[-1]}:{u.get('line')} uses {u.get('type')} without "
             f"importing it" for u in evidence.get("unresolved") or [] if isinstance(u, dict)][:G5_ERRORS]
    nested = [evidence] + [v for v in evidence.values() if isinstance(v, dict)]
    errors = [e for d in nested for k in ("new_errors", "errors") for e in d.get(k) or [] if isinstance(e, dict)]
    lines += [f"error: {e.get('file')}:{e.get('line')} {e.get('message')}"[:EVIDENCE_LINE_CHARS]
              for e in errors[:G5_ERRORS]]
    return lines or render_evidence_lines({k: v for k, v in evidence.items() if k != "excused"})


def render_evidence_lines(evidence) -> list[str]:
    """Gate evidence (a dict of lists / values) as lines, one per item."""
    if not isinstance(evidence, dict):
        return [str(evidence)[:EVIDENCE_LINE_CHARS]]
    lines = []
    for key, value in evidence.items():
        items = value if isinstance(value, list) else [value]
        for item in items:
            text = item if isinstance(item, str) else json.dumps(item, sort_keys=True, separators=(",", ":"))
            lines.append(f"{key}: {text}"[:EVIDENCE_LINE_CHARS])
    return lines[:EVIDENCE_LINES]


def prompt_sha(system: str, user: str) -> str:
    return hashlib.sha256((system + user).encode()).hexdigest()[:16]


def cache_key(cfg, system: str, user: str) -> str:
    """Prompt hash + provider + model: switching model never serves another model's edits."""
    who = f"{getattr(cfg, 'provider', '')}|{getattr(cfg, 'model', '')}"
    return hashlib.sha256((who + "\n" + system + user).encode()).hexdigest()[:16]


# ---------------------------------------------------------------- call (cache, ledger, budget)

def default_call(cfg, system: str, user: str, max_tokens: int = MAX_TOKENS) -> tuple[dict, dict]:
    """Raw reply text -> parse_reply_text; an unreadable reply is an InvalidSampleError carrying usage and text."""
    text, u = llm_client.complete_text(cfg, system, user, max_tokens=max_tokens, effort=EFFORT, timeout=TIMEOUT_S)
    try:
        return parse_reply_text(text), u
    except ValueError as e:
        raise llm_client.InvalidSampleError(f"model reply is not readable: {e}", u, text) from None


def bind_call_options(call, packet: dict):
    """The default call gets the strategy's answer budget; an injected call (tests, replay) is used as it is."""
    if call is default_call:
        return functools.partial(default_call, max_tokens=read_max_tokens(packet))
    return call


def request_edits(packet: dict, feedback: dict | None, usage, cache_dir: Path, call=default_call) -> tuple[dict | None, dict]:
    """(reply or None, meta {prompt_sha, cache_hit, error, usage{input_tokens, output_tokens, usd}, ms, model})."""
    system, user = build_system(packet), build_user_message(packet, feedback)
    sha, fid = prompt_sha(system, user), packet.get("finding_id")
    meta = build_meta(sha, usage)
    if not usage.is_calling_enabled():
        return None, dict(meta, error=usage.status())
    path = Path(cache_dir) / f"{cache_key(usage.cfg, system, user)}.json"
    cached = read_cache(path)
    if cached is not None:
        usage.add_cache_hit(fid, None, sha)
        return cached, dict(meta, cache_hit=True)
    if not usage.can_spend():
        return None, dict(meta, error=f"LLM budget reached (${usage.spent_usd():.2f} of ${usage.budget_usd})")
    return call_and_cache(bind_call_options(call, packet), usage, system, user, path, fid, meta)


def build_meta(sha: str, usage) -> dict:
    return dict(prompt_sha=sha, cache_hit=False, error=None, ms=0, model=getattr(usage, "model", None),
                usage=dict(input_tokens=0, output_tokens=0, usd=0.0))


def call_and_cache(call, usage, system: str, user: str, path: Path, fid: str | None, meta: dict) \
        -> tuple[dict | None, dict]:
    t0 = time.time()
    try:
        reply, u = call(usage.cfg, system, user)
    except Exception as e:  # noqa: BLE001 - a failed call is a "no answer" attempt, never a crash
        billed = getattr(e, "usage", None)
        usage.add_error(fid, None, meta["prompt_sha"], str(e), billed)
        write_raw_reply(path, getattr(e, "text", "") or "")
        return None, dict(meta, error=str(e)[:300], ms=elapsed_ms(t0), usage=build_usage_row(usage, billed),
                          problem=classify_no_answer(str(e), False))
    usage.add(u, fid, None, meta["prompt_sha"], elapsed_ms(t0))
    write_cache_atomically(path, reply)
    return reply, dict(meta, ms=elapsed_ms(t0), usage=build_usage_row(usage, u))


def build_usage_row(usage, u: dict | None) -> dict:
    tin = int((u or {}).get("input_tokens") or (u or {}).get("prompt_tokens") or 0)
    tout = int((u or {}).get("output_tokens") or (u or {}).get("completion_tokens") or 0)
    return dict(input_tokens=tin, output_tokens=tout, usd=(usage.cost(tin, tout) or 0.0) if u else 0.0)


def elapsed_ms(t0: float) -> int:
    return int((time.time() - t0) * 1000)


def write_raw_reply(path: Path, text: str) -> None:
    """<key>.raw.txt next to the cache entry: the reply text of a failed parse / cut answer (never the key)."""
    if not text:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.with_suffix(RAW_REPLY_SUFFIX).write_text(text, encoding="utf-8")


# ---------------------------------------------------------------- reply text -> object (blocks + tolerant JSON)

def parse_reply_text(text: str) -> dict:
    """The JSON object (code fences and preamble ignored, raw newlines in strings tolerated) with every "@@BLOCK n@@"
    placeholder replaced by its <<<BLOCK n ... BLOCK n>>> section. Raises ValueError with the precise problem."""
    blocks = read_blocks(text)
    head = text[:m.start()] if (m := BLOCK_OPEN.search(text)) else text
    obj = read_outermost_json_object(head)
    if not isinstance(obj, dict):
        raise ValueError("no complete JSON object found" + (" (reply cut off)" if is_cut_off(head) else ""))
    return fill_block_placeholders(obj, blocks)


def read_blocks(text: str) -> dict[int, str]:
    blocks = {int(n): body for n, body in BLOCK_PATTERN.findall(text)}
    opened = {int(n) for n in BLOCK_OPEN.findall(text)}
    missing = sorted(opened - set(blocks))
    if missing:
        raise ValueError(f"BLOCK {missing[0]} is not closed with 'BLOCK {missing[0]}>>>' (reply cut off?)")
    return blocks


def read_outermost_json_object(text: str):
    """The first balanced {...} (a string-aware brace scan), parsed with strict=False; None if there is none."""
    text = re.sub(r"```(?:json)?", "", text)
    start = text.find("{")
    while start >= 0:
        end = find_matching_brace(text, start)
        if end is None:
            return None
        try:
            return json.loads(text[start:end + 1], strict=False)
        except ValueError:
            start = text.find("{", start + 1)
    return None


def find_matching_brace(text: str, start: int) -> int | None:
    """Index of the '}' closing the '{' at `start` (braces inside JSON strings ignored), None if never closed."""
    depth, in_string, escaped = 0, False, False
    for i in range(start, len(text)):
        ch = text[i]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i
    return None


def is_cut_off(text: str) -> bool:
    start = text.find("{")
    return start >= 0 and find_matching_brace(text, start) is None


def fill_block_placeholders(value, blocks: dict[int, str]):
    if isinstance(value, dict):
        return {k: fill_block_placeholders(v, blocks) for k, v in value.items()}
    if isinstance(value, list):
        return [fill_block_placeholders(v, blocks) for v in value]
    if isinstance(value, str) and (m := PLACEHOLDER.match(value)):
        n = int(m.group(1))
        if n not in blocks:
            raise ValueError(f"placeholder @@BLOCK {n}@@ has no <<<BLOCK {n} section")
        return blocks[n]
    return value


def read_cache(path: Path) -> dict | None:
    """Cached reply, or None when missing or corrupt (a corrupt file is a cache miss, never a crash)."""
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return obj if isinstance(obj, dict) else None


def write_cache_atomically(path: Path, reply) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(reply, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


# ---------------------------------------------------------------- reply shape (strict)

def parse_edits(reply) -> tuple[list[dict], str, list[dict], list[str]]:
    """(valid edits, summary, moved, schema errors). An edit with a wrong type, an unknown op or an unknown field is
    dropped and named in the errors; the valid ones are kept in order (the gates judge the result)."""
    if not isinstance(reply, dict):
        return [], "", [], ["reply is not a JSON object"]
    errors = [f"unknown top-level field {k!r}" for k in sorted(set(reply) - {"summary", "edits", "moved"})]
    summary = read_summary(reply.get("summary"), errors)
    edits = read_edit_list(reply.get("edits"), errors)
    moved = read_moved_list(reply.get("moved"), errors)
    return edits, summary, moved, errors


def read_summary(value, errors: list[str]) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        errors.append("summary must be a string")
        return ""
    return value.strip()[:500]


def read_edit_list(value, errors: list[str]) -> list[dict]:
    if not isinstance(value, list):
        errors.append("edits must be a list")
        return []
    if len(value) > MAX_EDITS:
        errors.append(f"too many edits ({len(value)} > {MAX_EDITS}); only the first {MAX_EDITS} were read")
    edits = []
    for i, edit in enumerate(value[:MAX_EDITS]):
        problems = check_edit(edit)
        if problems:
            errors.extend(f"edit {i}: {p}" for p in problems)
        else:
            edits.append(dict(edit))
    return edits


def check_edit(edit) -> list[str]:
    """Schema problems of one edit ([] = valid)."""
    if not isinstance(edit, dict):
        return ["not an object"]
    op = edit.get("op")
    if op not in EDIT_FIELDS:
        return [f"unknown op {op!r}"]
    problems = [f"unknown field {k!r} for {op}" for k in sorted(set(edit) - EDIT_FIELDS[op] - OPTIONAL_FIELDS.get(op, set()))]
    problems += [f"missing field {k!r} for {op}" for k in sorted(EDIT_FIELDS[op] - set(edit))]
    if problems:
        return problems
    return check_edit_values(op, edit)


def check_edit_values(op: str, edit: dict) -> list[str]:
    problems = check_file_field(edit["file"])
    is_ts = is_ts_path(edit["file"])
    if "method" in edit:
        problems += check_method_name(edit["method"], is_ts)
    if "start_line" in edit and not is_positive_int(edit["start_line"]):
        problems.append("start_line must be a positive integer")
    if op == "replace_method":
        problems += check_new_source(edit["new_source"])
    if op == "add_members":
        problems += check_member_position(edit["position"], is_ts)
    if op == "add_members" and edit.get("class") is not None and not (
            isinstance(edit["class"], str) and METHOD_NAME.match(edit["class"].strip())):
        problems.append("class must be a class name")
    if op == "replace_class_header":
        problems += check_class_header(edit["class"], edit["new_header"])
    if op in ("add_members", "create_file") and not is_non_empty_string(edit["source"]):
        problems.append("source must be a non-empty string")
    if op in ("add_imports", "remove_imports"):
        problems += check_ts_import_list(edit["imports"], op) if is_ts else check_import_list(edit["imports"])
    return problems


def check_class_header(class_name, header) -> list[str]:
    """Types only (patch_apply checks that the header names the same class and ends with '{')."""
    problems = [] if isinstance(class_name, str) and METHOD_NAME.match(class_name.strip()) \
        else ["class must be a class name"]
    if not is_non_empty_string(header):
        problems.append("new_header must be a non-empty string")
    elif header.lstrip().startswith("@"):
        problems.append("new_header must start at the class declaration, not an annotation / decorator")
    return problems


def check_method_name(value, is_ts: bool) -> list[str]:
    """An identifier, optionally as 'Class.method', 'Class::method' or 'name()'; TS also 'get x' (patch_apply reads
    the same shapes)."""
    if not isinstance(value, str):
        return ["method must be a string"]
    name = re.split(r"::|\.", value.strip().removesuffix("()"))[-1].strip()
    if is_ts:
        name = re.sub(r"^(get|set|static|async)\s+", "", name)
    return [] if METHOD_NAME.match(name) else [f"method must be a {'TypeScript' if is_ts else 'Java'} identifier"]


def check_member_position(value, is_ts: bool) -> list[str]:
    allowed = TS_MEMBER_POSITIONS if is_ts else ("fields", "methods")
    return [] if value in allowed else ["position must be " + " or ".join(repr(a) for a in allowed)]


def check_file_field(value) -> list[str]:
    if not is_non_empty_string(value):
        return ["file must be a non-empty string"]
    if value.startswith("/") or ".." in value.split("/") or "\\" in value:
        return ["file must be a repo-relative path"]
    return []


def check_new_source(value) -> list[str]:
    if not is_non_empty_string(value):
        return ["new_source must be a non-empty string"]
    if value.lstrip().startswith("@"):
        return ["new_source must start at the signature line, not with an annotation"]
    return []


def check_import_list(value) -> list[str]:
    if not isinstance(value, list) or not value:
        return ["imports must be a non-empty list of strings"]
    bad = [v for v in value if not (isinstance(v, str) and IMPORT_NAME.match(v.strip()))]
    return [f"invalid import name {b!r}" for b in bad[:3]]


def check_ts_import_list(value, op: str) -> list[str]:
    """TS imports are full statements ("import { X } from './x';"); remove_imports also takes {"from", "name"?}."""
    if not isinstance(value, list) or not value:
        return ["imports must be a non-empty list of import statements"]
    bad = [v for v in value if not is_ts_import_spec(v, op)]
    return [f"invalid import statement {b!r}" for b in bad[:3]]


def is_ts_import_spec(value, op: str) -> bool:
    if isinstance(value, str):
        return bool(TS_IMPORT_STATEMENT.match(value.strip()))
    return (op == "remove_imports" and isinstance(value, dict) and set(value) <= {"from", "module", "name"}
            and any(is_non_empty_string(value.get(k)) for k in ("from", "module")))


def read_moved_list(value, errors: list[str]) -> list[dict]:
    if value is None:
        return []
    if not isinstance(value, list):
        errors.append("moved must be a list")
        return []
    moved = []
    for i, m in enumerate(value):
        if isinstance(m, dict) and set(m) == {"from", "to"} and all(is_non_empty_string(m[k]) for k in ("from", "to")):
            moved.append(dict(m))
        else:
            errors.append(f"moved {i}: must be {{\"from\": str, \"to\": str}}")
    return moved


def is_positive_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v > 0


def is_non_empty_string(v) -> bool:
    return isinstance(v, str) and bool(v.strip())


# ---------------------------------------------------------------- cost preview (no key needed)

def build_cost_plan(packets: list[dict], out: Path, model: str | None) -> dict:
    """Writes <out>/fix_proof_plan.json: the exact first-attempt prompts and their estimated cost. No network."""
    llm_packets = [p for p in packets if is_llm_packet(p)]
    prompts = [build_plan_prompt(p) for p in llm_packets]
    tin = sum(p["est_tokens_in"] for p in prompts)
    tout = sum(p["est_tokens_out"] for p in prompts)
    models = tuple(dict.fromkeys([m for m in (model, *PLAN_MODELS) if m]))
    plan = dict(model=model, calls=len(prompts), est_tokens_in=tin, est_tokens_out=tout,
                est_usd={m: llm_client.cost_usd(m, tin, tout) for m in models},
                heuristic=f"input = ceil(chars / {llm_client.CHARS_PER_TOKEN}); output = {EST_OUTPUT_TOKENS} per call "
                          f"({LARGE_EST_OUTPUT_TOKENS} for split / extract strategies); "
                          "first attempt only (a retry costs about the same again, plus the rejected edits)",
                call_options=dict(max_tokens=MAX_TOKENS, large_max_tokens=LARGE_MAX_TOKENS,
                                  large_strategies=sorted(LARGE_STRATEGIES), effort=EFFORT, timeout_s=TIMEOUT_S),
                deterministic=[p.get("finding_id") for p in packets if not is_llm_packet(p)],
                system=use_block_format(SYSTEM), prompts=prompts)
    Path(out).mkdir(parents=True, exist_ok=True)
    (Path(out) / "fix_proof_plan.json").write_text(json.dumps(plan, indent=1, sort_keys=True), encoding="utf-8")
    return plan


def is_llm_packet(packet: dict) -> bool:
    """Manifest fixes (rule_divergence) are written deterministically: no prompt."""
    return packet.get("kind") != "rule_divergence" and "fix" not in packet


def build_plan_prompt(packet: dict) -> dict:
    system, user = build_system(packet), build_user_message(packet, None)
    prompt = dict(finding=packet.get("finding_id"), title=packet.get("title"), prompt_sha=prompt_sha(system, user),
                  strategy=read_strategy_name(packet), language=read_language(packet),
                  est_tokens_in=llm_client.estimate_tokens(system + user), est_tokens_out=read_est_output_tokens(packet),
                  user=user)
    return prompt if system == use_block_format(SYSTEM) else dict(prompt, system=system)
