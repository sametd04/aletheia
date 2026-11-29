"""Fix Proof step "apply": turn the LLM's structured edits (edit JSON, see the Fix Proof contract) into new file bytes
and a git-style unified diff, deterministically.

The LLM never writes a diff. It names a method by name + B's start line, and this module finds the exact lizard span
(signature line through closing brace), so line arithmetic is ours, not the model's. Every failure raises
`EditError` with a precise message, because that message is fed back to the LLM for its retry.

Per file: span edits (replace / delete method) and member inserts are resolved against the ORIGINAL text, checked for
overlaps, then applied bottom-up so earlier line numbers stay valid; import edits come last. Line endings (LF / CRLF,
per line) and the trailing newline are preserved; output bytes are UTF-8.
`insert_maven_dependency` is the Tier 0 (pom.xml) edit: it does not go through `apply_edits`.

Languages: .java and .ts / .tsx (n8n). TypeScript differences: imports are full statements (`import { X } from './x';`),
added after the last import statement and removed by exact (whitespace / quote normalised) statement, by module
(`{"from": "./x"}`) or by one imported name (`{"from": "./x", "name": "X"}`); `add_members` picks the first class of
the file (or the one named by the optional edit field `class`) and also accepts `position: "module_end"` (append at the
end of the file, for module-level functions, interfaces, consts); a `const f = async (\n...) =>` span starts at its
`const` line even though lizard reports the line where the parameters close.
`replace_class_header` replaces a class declaration (Java class / interface / enum / record, TS class) from the line
with its keyword through its opening `{` (annotations / decorators above stay), e.g. to add `implements X`.
"""
from __future__ import annotations

import dataclasses

import difflib
import re
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from dataclasses import dataclass, field, replace

from repojudge.core.parse import Function, SourceFile, parse_file
from repojudge.judge.fix_proof_types import EDIT_OPS, EditError, FileChange, Patch

SPAN_OPS = ("replace_method", "delete_method")
CLASS_HEADER_OP = "replace_class_header"
LINE_CHANGE_OPS = SPAN_OPS + ("add_members", CLASS_HEADER_OP)
JAVA_CLASS_KEYWORDS = r"(?:class|interface|enum|record)"
TS_CLASS_KEYWORDS = r"(?:class|interface)"   # a TS interface header may gain `extends <NewContract>`
IMPORT_OPS = ("add_imports", "remove_imports")
MEMBER_POSITIONS = ("fields", "methods")
TS_MEMBER_POSITIONS = ("fields", "methods", "module_end")
TS_SUFFIXES = (".ts", ".tsx")
TS_IMPORT_START = re.compile(r"^\s*import(?=[\s{*'\"])")
TS_REEXPORT_START = re.compile(r"^\s*export\s+(?:type\s+)?(?:\*|\{)")    # `export * from './x'`, `export { a } from`
TS_DECLARATION = (r"^\s*(?:export\s+)?(?:default\s+)?(?:declare\s+)?(?:const|let|var|type|interface|enum|"
                  r"(?:abstract\s+)?class|(?:async\s+)?function\*?)\s+{name}(?![\w$])")
TS_IMPORT_SPEC = re.compile(r"""(?:\bfrom\s*|^\s*import\s*)(['"])([^'"\n]+)\1""")
TS_IMPORT_PARTS = re.compile(r"""^\s*import\s+(type\s+)?(.*?)\s*\bfrom\s*(['"])([^'"]+)\3\s*;?\s*$""", re.S)
TS_CLASS_DECL = re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:declare\s+)?(?:abstract\s+)?class\b\s*([A-Za-z_$][\w$]*)?")
MAX_IMPORT_LINES = 80
FIELD_DECLARATION = (r"^\s*(?:@[\w.]+(?:\([^)]*\))?\s+)*(?:(?:private|protected|public|static|final|transient|"
                     r"volatile)\s+)*[A-Za-z_$][\w$.]*(?:\s*<[^;=()]*>)?(?:\s*\[\s*\])*\s+{name}\s*(?:=|;|,)")
START_LINE_TOLERANCE = 2          # lines; only when exactly one method of that name exists
MAX_LISTED_METHODS = 40           # methods named in a "no such method" error
DEFAULT_INDENT_UNIT = "    "
IDENTIFIER = re.compile(r"[A-Za-z_$][\w$]*")
QUALIFIED_NAME = re.compile(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*(?:\.\*)?")
IMPORT_LINE = re.compile(r"^\s*import\s+(static\s+)?([A-Za-z_$][\w$.]*(?:\s*\.\s*\*)?)\s*;")
PACKAGE_LINE = re.compile(r"^\s*package\s+[\w.]+\s*;")
INLINE_ANNOTATIONS = re.compile(r"^((?:@[\w.]+(?:\([^()]*\))?\s+)+)")
XML_TOKEN = re.compile(r"<!--.*?-->|<!\[CDATA\[.*?\]\]>|<\?.*?\?>|<!DOCTYPE[^>]*>|<(/?)([A-Za-z_][\w.:-]*)([^>]*?)(/?)>", re.S)


# ---------------------------------------------------------------------------------------------------------------------
# Public API

def apply_edits(blobs: Mapping[str, bytes], edits: list[dict]) -> Patch:
    """Validate every edit, apply them per file, and return the Patch (changed files + git diff)."""
    created = list_created_files(edits)
    checked = [validate_edit(blobs, created, edit, i) for i, edit in enumerate(edits)]
    edits_by_file = group_edits_by_file(checked)
    changes = {path: FileChange(path, blobs.get(path), apply_file_edits(path, blobs.get(path), file_edits))
               for path, file_edits in sorted(edits_by_file.items())}
    changes = drop_unchanged_files(changes)
    return Patch(changes, build_unified_diff(changes))


def build_unified_diff(changes: dict[str, FileChange]) -> str:
    """git-style unified diff (`diff --git`, /dev/null for added or deleted files, 3 context lines), sorted by path."""
    return "".join(build_file_diff(changes[path]) for path in sorted(changes))


def insert_maven_dependency(pom: bytes, group_id: str, artifact_id: str, version: str | None = None,
                            scope: str | None = None) -> bytes:
    """Declare a dependency in the project's top-level <dependencies> (not <dependencyManagement> or a profile),
    matching the pom's indentation; creates the block when it is missing. Raises EditError if already declared."""
    text = decode_utf8(pom, "pom.xml")
    check_dependency_not_declared(text, group_id, artifact_id)
    unit, eol = detect_xml_indent_unit(text), detect_eol(text)
    block = find_project_dependencies(text)
    if block is None:
        return insert_new_dependencies_block(text, unit, eol, group_id, artifact_id, version, scope).encode("utf-8")
    return insert_into_dependencies_block(text, block, unit, eol, group_id, artifact_id, version, scope).encode("utf-8")


# ---------------------------------------------------------------------------------------------------------------------
# Edit validation

def list_created_files(edits: list[dict]) -> set[str]:
    return {normalise_path(e.get("file")) for e in edits if isinstance(e, dict) and e.get("op") == "create_file"
            and isinstance(e.get("file"), str) and is_safe_path(e["file"])}


def validate_edit(blobs: Mapping[str, bytes], created: set[str], edit: dict, index: int) -> dict:
    """Return a normalised copy of one edit (clean path, int start line, short method name, parsed imports)."""
    where = f"edit {index + 1}"
    if not isinstance(edit, dict):
        raise EditError(f"{where}: must be a JSON object, got {type(edit).__name__}", index)
    op = edit.get("op")
    if op not in EDIT_OPS:
        raise EditError(f"{where}: unknown op {op!r}; allowed: {', '.join(EDIT_OPS)}", index)
    path = validate_file_path(edit.get("file"), where, index)
    validate_file_presence(blobs, created, op, path, where, index)
    out = dict(edit, op=op, file=path, index=index)
    is_ts = is_typescript_path(path)
    if op in SPAN_OPS:
        out["method"] = validate_ts_method_name(edit.get("method"), where, index) if is_ts \
            else validate_method_name(edit.get("method"), where, index)
        out["start_line"] = validate_start_line(edit.get("start_line"), where, index)
    if op == "replace_method":
        out["new_source"] = validate_method_source(edit.get("new_source"), where, index, is_ts)
    if op == "add_members":
        out["position"] = validate_member_position(edit.get("position"), where, index, is_ts)
        out["source"] = validate_source_text(edit.get("source"), "source", where, index)
        out["class"] = validate_optional_class_name(edit.get("class"), where, index)
    if op in IMPORT_OPS:
        out["imports"] = validate_ts_import_list(edit.get("imports"), op, where, index) if is_ts \
            else validate_import_list(edit.get("imports"), where, index)
    if op == "create_file":
        out["source"] = validate_source_text(edit.get("source"), "source", where, index)
    if op == CLASS_HEADER_OP:
        out["class"] = validate_required_class_name(edit.get("class"), where, index)
        out["new_header"] = validate_class_header(edit.get("new_header"), out["class"], is_ts, where, index)
    return out


def validate_file_path(path, where: str, index: int) -> str:
    if not isinstance(path, str) or not path.strip():
        raise EditError(f"{where}: 'file' must be a repo-relative path string", index)
    if not is_safe_path(path):
        raise EditError(f"{where}: unsafe path {path!r} (no absolute paths, '..', backslashes or empty segments)", index)
    clean = normalise_path(path)
    if not clean.endswith(".java") and not is_typescript_path(clean):
        raise EditError(f"{where}: only .java files (or .ts / .tsx) can be edited, got {clean!r}", index)
    return clean


def is_typescript_path(path: str) -> bool:
    return path.endswith(TS_SUFFIXES)


def is_safe_path(path: str) -> bool:
    p = path.strip()
    if not p or p.startswith("/") or "\\" in p or "\0" in p or re.match(r"^[A-Za-z]:", p):
        return False
    parts = normalise_path(p).split("/")
    return all(part and part not in (".", "..") for part in parts)


def normalise_path(path: str) -> str:
    p = path.strip()
    while p.startswith("./"):
        p = p[2:]
    return p


def validate_file_presence(blobs: Mapping[str, bytes], created: set[str], op: str, path: str, where: str,
                           index: int) -> None:
    if op == "create_file":
        if path in blobs:
            raise EditError(f"{where}: create_file target {path} already exists; edit it instead", index)
        return
    if path not in blobs and path not in created:
        raise EditError(f"{where}: file {path} does not exist at this commit", index)


def validate_method_name(method, where: str, index: int) -> str:
    if not isinstance(method, str) or not method.strip():
        raise EditError(f"{where}: 'method' must be the method name, e.g. \"updateTeam\"", index)
    name = re.split(r"::|\.", method.strip().removesuffix("()"))[-1].strip()
    if not IDENTIFIER.fullmatch(name):
        raise EditError(f"{where}: 'method' {method!r} is not a Java method name", index)
    return name


def validate_ts_method_name(method, where: str, index: int) -> str:
    """'bar' | 'Foo::bar' | 'Foo.bar' | 'get bar' | 'bar()' -> 'bar' (lizard names getters 'get bar')."""
    if not isinstance(method, str) or not method.strip():
        raise EditError(f"{where}: 'method' must be the method or function name, e.g. \"execute\"", index)
    name = short_name(method.strip().removesuffix("()").strip())
    if not IDENTIFIER.fullmatch(name):
        raise EditError(f"{where}: 'method' {method!r} is not a TypeScript method or function name", index)
    return name


def validate_optional_class_name(name, where: str, index: int) -> str | None:
    if name is None:
        return None
    if not isinstance(name, str) or not IDENTIFIER.fullmatch(name.strip()):
        raise EditError(f"{where}: 'class' must be a class name, got {name!r}", index)
    return name.strip()


def validate_required_class_name(name, where: str, index: int) -> str:
    if name is None:
        raise EditError(f"{where}: 'class' must name the class whose header is replaced, e.g. \"UserService\"", index)
    return validate_optional_class_name(name, where, index)


def validate_class_header(header, class_name: str, is_ts: bool, where: str, index: int) -> str:
    """The new declaration: starts at the modifiers / keyword (not an annotation), names the same class, ends with '{'."""
    text = validate_source_text(header, "new_header", where, index).strip()
    marker, kept = ("a decorator", "decorators") if is_ts else ("an annotation", "annotations")
    if text.startswith("@"):
        raise EditError(f"{where}: new_header must start at the class declaration, not {marker} "
                        f"({kept} above the class stay in the file)", index)
    if not text.endswith("{"):
        raise EditError(f"{where}: new_header must end with the class body's opening '{{'", index)
    if not class_declaration_pattern(class_name, is_ts).search(text):
        kinds = "class / interface" if is_ts else "class / interface / enum / record"
        raise EditError(f"{where}: new_header must declare the same {kinds} {class_name!r}, "
                        f"got {text.splitlines()[0]!r}", index)
    return text


def class_declaration_pattern(class_name: str, is_ts: bool) -> re.Pattern:
    keywords = TS_CLASS_KEYWORDS if is_ts else JAVA_CLASS_KEYWORDS
    return re.compile(rf"(?<![\w$.]){keywords}\s+{re.escape(class_name)}(?![\w$])")


def validate_start_line(start_line, where: str, index: int) -> int:
    if isinstance(start_line, bool) or not isinstance(start_line, (int, str)) \
            or (isinstance(start_line, str) and not start_line.strip().isdigit()):
        raise EditError(f"{where}: 'start_line' must be a positive integer (the method's signature line)", index)
    n = int(start_line)
    if n < 1:
        raise EditError(f"{where}: 'start_line' must be >= 1, got {n}", index)
    return n


def validate_method_source(source, where: str, index: int, is_ts: bool = False) -> str:
    text = validate_source_text(source, "new_source", where, index)
    head = text.lstrip()
    marker, kept, doc = ("a decorator", "decorators", "JSDoc") if is_ts else ("an annotation", "annotations", "Javadoc")
    if head.startswith("@"):
        raise EditError(f"{where}: new_source must start at the method signature, not {marker} "
                        f"({kept} above the method stay in the file)", index)
    if head.startswith(("/*", "//")):
        raise EditError(f"{where}: new_source must start at the method signature, not a comment "
                        f"(the {doc} above the method stays in the file)", index)
    return text


def validate_source_text(source, name: str, where: str, index: int) -> str:
    if not isinstance(source, str) or not source.strip():
        raise EditError(f"{where}: '{name}' must be non-empty Java source text", index)
    return source


def validate_member_position(position, where: str, index: int, is_ts: bool = False) -> str:
    if is_ts and position not in TS_MEMBER_POSITIONS:
        raise EditError(f"{where}: 'position' must be \"fields\", \"methods\" or \"module_end\", got {position!r}",
                        index)
    if not is_ts and position not in MEMBER_POSITIONS:
        raise EditError(f"{where}: 'position' must be \"fields\" or \"methods\", got {position!r}", index)
    return position


def validate_import_list(imports, where: str, index: int) -> list[tuple[bool, str]]:
    if not isinstance(imports, list) or not imports:
        raise EditError(f"{where}: 'imports' must be a non-empty list of qualified names", index)
    return [parse_import_spec(spec, where, index) for spec in imports]


def parse_import_spec(spec, where: str, index: int) -> tuple[bool, str]:
    """'a.b.C' | 'import a.b.C;' | 'static a.b.C.m' -> (is_static, 'a.b.C')."""
    if not isinstance(spec, str):
        raise EditError(f"{where}: import {spec!r} must be a string", index)
    s = spec.strip().removesuffix(";").strip()
    s = re.sub(r"^import\s+", "", s)
    is_static = bool(re.match(r"static\s+", s))
    name = re.sub(r"\s+", "", re.sub(r"^static\s+", "", s))
    if not QUALIFIED_NAME.fullmatch(name) or "." not in name:
        raise EditError(f"{where}: {spec!r} is not a qualified Java import (e.g. \"java.util.List\")", index)
    return is_static, name


def validate_ts_import_list(imports, op: str, where: str, index: int) -> list[dict]:
    if not isinstance(imports, list) or not imports:
        raise EditError(f"{where}: 'imports' must be a non-empty list of import statements, "
                        "e.g. \"import { X } from './x';\"", index)
    return [parse_ts_import_spec(spec, op, where, index) for spec in imports]


def parse_ts_import_spec(spec, op: str, where: str, index: int) -> dict:
    """A full statement -> {kind: statement}; for remove_imports also {"from": m} -> {kind: module} and
    {"from": m, "name": n} -> {kind: name}."""
    if op == "remove_imports" and isinstance(spec, dict):
        module, name = spec.get("from") or spec.get("module"), spec.get("name")
        if not isinstance(module, str) or not module.strip() or (name is not None and not (
                isinstance(name, str) and IDENTIFIER.fullmatch(name.strip()))):
            raise EditError(f"{where}: import {spec!r} must be {{\"from\": \"./x\"}} or "
                            "{\"from\": \"./x\", \"name\": \"X\"}", index)
        if name is None:
            return {"kind": "module", "module": module.strip()}
        return {"kind": "name", "module": module.strip(), "name": name.strip()}
    if not isinstance(spec, str) or not TS_IMPORT_START.match(spec) or not TS_IMPORT_SPEC.search(spec.strip()):
        raise EditError(f"{where}: {spec!r} is not a full TypeScript import statement "
                        "(e.g. \"import { X } from './x';\")", index)
    return {"kind": "statement", "text": spec.strip(), "norm": normalise_ts_import(spec)}


def normalise_ts_import(statement: str) -> str:
    """Whitespace, quotes, trailing commas and the final ';' do not matter when comparing import statements."""
    s = re.sub(r"\s+", " ", statement.strip().replace('"', "'"))
    s = re.sub(r"\{\s*", "{ ", s)
    s = re.sub(r"\s*,?\s*\}", " }", s)
    return s.rstrip(";").rstrip() + ";"


def group_edits_by_file(edits: list[dict]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for edit in edits:
        out.setdefault(edit["file"], []).append(edit)
    return out


def drop_unchanged_files(changes: dict[str, FileChange]) -> dict[str, FileChange]:
    return {path: change for path, change in changes.items() if change.before != change.after}


# ---------------------------------------------------------------------------------------------------------------------
# File text as lines (each line keeps its own "\r", so CRLF and mixed files round-trip byte for byte)

@dataclass
class JavaText:
    lines: list[str]
    final_newline: bool
    crlf: bool

    def render(self) -> str:
        return "\n".join(self.lines) + ("\n" if self.final_newline else "")

    def to_file_lines(self, lines: list[str]) -> list[str]:
        return [ln + "\r" if self.crlf and ln else ln for ln in lines]


def read_java_text(data: bytes, path: str) -> JavaText:
    text = decode_utf8(data, path)
    lines = text.split("\n")
    final_newline = text.endswith("\n")
    if final_newline:
        lines.pop()
    crlf = sum(ln.endswith("\r") for ln in lines) * 2 > len(lines)
    return JavaText(lines, final_newline, crlf)


def decode_utf8(data: bytes, path: str) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise EditError(f"{path} is not valid UTF-8 ({exc.reason} at byte {exc.start})") from None


def split_source_lines(source: str) -> list[str]:
    """New source text -> lines without line endings and without leading / trailing blank lines."""
    lines = [ln.rstrip() for ln in source.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    return lines


def leading_whitespace(line: str) -> str:
    return line[:len(line) - len(line.lstrip(" \t"))]


def is_blank(line: str) -> bool:
    return not line.strip()


def reindent_lines(lines: list[str], indent: str) -> list[str]:
    """Shift a member's lines so its base level (the indent of its last line, e.g. the closing brace) becomes
    `indent`; a line less indented than the base (an LLM-stripped first line) is put at `indent`."""
    if not lines:
        return []
    base = leading_whitespace(next(ln for ln in reversed(lines) if not is_blank(ln)))
    out = []
    for ln in lines:
        if is_blank(ln):
            out.append("")
        elif ln.startswith(base):
            out.append(indent + ln[len(base):])
        else:
            out.append(indent + ln.lstrip(" \t"))
    return out


# ---------------------------------------------------------------------------------------------------------------------
# Java structure: a small lexer that skips comments, strings, char literals and text blocks

@dataclass
class JavaLayout:
    starts_in_code: list[bool]                 # line i begins outside any comment / string
    depth_at_start: list[int]                  # brace depth at the start of line i
    code_lines: list[str]                      # line i with comments and literal contents blanked
    class_open: int | None = None              # line of the first top-level type's opening brace
    class_close: int | None = None             # line of that type's closing brace
    member_semicolons: list[int] = field(default_factory=list)   # lines with ';' at class-body depth 1
    parens_at_start: list[int] = field(default_factory=list)     # open '(' count at the start of line i
    top_blocks: list[tuple[int, int]] = field(default_factory=list)   # (open line, close line) of depth-0 '{' blocks
    depth1_semicolons: list[int] = field(default_factory=list)   # every line with ';' at depth 1


class JavaScanner:
    """Character scanner: tracks comment / literal mode, brace and parenthesis depth, per line."""

    def __init__(self, text: JavaText, is_ts: bool = False):
        self.src = "\n".join(text.lines)
        n = len(text.lines)
        self.layout = JavaLayout([True] * n, [0] * n, [], parens_at_start=[0] * n)
        self.i, self.line, self.depth, self.parens, self.mode = 0, 0, 0, 0, "code"
        self.code: list[str] = []
        self.is_ts = is_ts
        self.template_depths: list[int] = []      # TS: brace depth at each open `${` of a template literal
        self.block_open_line: int | None = None

    def scan(self) -> JavaLayout:
        while self.i < len(self.src):
            if self.src[self.i] == "\n":
                self.start_next_line()
            elif self.mode == "code":
                self.scan_code()
            else:
                self.scan_inside_literal_or_comment()
        self.layout.code_lines.append("".join(self.code))
        return self.layout

    def start_next_line(self) -> None:
        self.layout.code_lines.append("".join(self.code))
        self.code = []
        self.line += 1
        if self.mode in ("string", "char", "line_comment"):   # these end at the line end
            self.mode = "code"
        if self.line < len(self.layout.starts_in_code):
            self.layout.starts_in_code[self.line] = self.mode == "code"
            self.layout.depth_at_start[self.line] = self.depth
            self.layout.parens_at_start[self.line] = self.parens
        self.i += 1

    def skip(self, n: int, mode: str, keep: str = "") -> None:
        self.code.append(keep or " " * n)
        self.i += n
        self.mode = mode

    def scan_code(self) -> None:
        src, i, ch = self.src, self.i, self.src[self.i]
        if src.startswith("//", i):
            return self.skip(2, "line_comment")
        if src.startswith("/*", i):
            return self.skip(2, "block_comment")
        if self.is_ts and ch == "`":
            return self.skip(1, "template", "`")
        if self.is_ts and ch == "}" and self.template_depths and self.depth - 1 == self.template_depths[-1]:
            self.template_depths.pop()
            self.depth -= 1
            return self.skip(1, "template")
        if not self.is_ts and src.startswith('"""', i):
            return self.skip(3, "text_block", '"""')
        if ch in "\"'":
            return self.skip(1, "string" if ch == '"' else "char", ch)
        self.track_structure(ch)
        self.skip(1, "code", ch)

    def track_structure(self, ch: str) -> None:
        lay = self.layout
        if ch == "(":
            self.parens += 1
        elif ch == ")":
            self.parens = max(0, self.parens - 1)
        elif ch == "{":
            if self.depth == 0 and self.parens == 0 and lay.class_open is None:
                lay.class_open = self.line
            if self.depth == 0 and self.parens == 0:
                self.block_open_line = self.line
            self.depth += 1
        elif ch == "}":
            self.depth = max(0, self.depth - 1)
            if self.depth == 0 and self.parens == 0 and lay.class_open is not None and lay.class_close is None:
                lay.class_close = self.line
            if self.depth == 0 and self.parens == 0 and self.block_open_line is not None:
                lay.top_blocks.append((self.block_open_line, self.line))
                self.block_open_line = None
        elif ch == ";" and self.depth == 1:
            lay.depth1_semicolons.append(self.line)
            if lay.class_close is None:
                lay.member_semicolons.append(self.line)

    def scan_inside_literal_or_comment(self) -> None:
        src, i, ch, mode = self.src, self.i, self.src[self.i], self.mode
        if mode == "line_comment":
            return self.skip(1, mode)
        if mode == "block_comment":
            return self.skip(2, "code") if src.startswith("*/", i) else self.skip(1, mode)
        if ch == "\\" and i + 1 < len(src) and src[i + 1] != "\n":
            return self.skip(2, mode)
        if mode == "text_block" and src.startswith('"""', i):
            return self.skip(3, "code", '"""')
        if mode == "template" and src.startswith("${", i):
            self.template_depths.append(self.depth)
            self.depth += 1
            return self.skip(2, "code")
        if mode == "template" and ch == "`":
            return self.skip(1, "code", "`")
        if (mode == "string" and ch == '"') or (mode == "char" and ch == "'"):
            return self.skip(1, "code", ch)
        self.skip(1, mode)


def scan_java_layout(text: JavaText, is_ts: bool = False) -> JavaLayout:
    return JavaScanner(text, is_ts).scan()


def select_ts_class(text: JavaText, layout: JavaLayout, class_name: str | None) -> JavaLayout | None:
    """Layout copy whose class fields describe the first top-level class (or the class named `class_name`);
    None when there is no such class."""
    for i, code in enumerate(layout.code_lines):
        if layout.depth_at_start[i] != 0 or not layout.starts_in_code[i]:
            continue
        m = TS_CLASS_DECL.match(code)
        if not m or (class_name is not None and m.group(1) != class_name):
            continue
        block = next(((o, c) for o, c in layout.top_blocks if o >= i), None)
        if block is None:
            return None
        semis = [ln for ln in layout.depth1_semicolons if block[0] <= ln < block[1]]
        return replace(layout, class_open=block[0], class_close=block[1], member_semicolons=semis)
    return None


# ---------------------------------------------------------------------------------------------------------------------
# Applying one file's edits

@dataclass(frozen=True)
class LineChange:
    index: int                 # edit index (0-based)
    start: int                 # first replaced line (0-based); for an insert: insert before this line
    end: int                   # exclusive end; == start for an insert
    new_lines: tuple[str, ...]
    label: str

    def is_insert(self) -> bool:
        return self.start == self.end


def apply_file_edits(path: str, before: bytes | None, edits: list[dict]) -> bytes:
    """One file: create it if asked, resolve span / member edits on the original text, apply them bottom-up,
    then apply import edits."""
    text, edits = read_or_create_file_text(path, before, edits)
    source_file = parse_file(path, text.render().encode("utf-8"))
    is_ts = is_typescript_path(path)
    layout = scan_java_layout(text, is_ts)
    plan = plan_ts_line_change if is_ts else plan_line_change
    changes = [plan(text, source_file, layout, edit) for edit in edits if edit["op"] in LINE_CHANGE_OPS]
    changes = trim_deletions_sharing_blank_lines(text, changes)
    check_no_overlapping_changes(changes, path)
    apply_line_changes_bottom_up(text, changes)
    import_edits = [edit for edit in edits if edit["op"] in IMPORT_OPS]
    if is_ts:
        apply_ts_import_edits(text, path, import_edits)
    else:
        apply_import_edits(text, path, import_edits)
    return text.render().encode("utf-8")


def read_or_create_file_text(path: str, before: bytes | None, edits: list[dict]) -> tuple[JavaText, list[dict]]:
    creates = [edit for edit in edits if edit["op"] == "create_file"]
    if len(creates) > 1:
        raise EditError(f"edit {creates[1]['index'] + 1}: {path} is created twice", creates[1]["index"])
    if not creates:
        return read_java_text(before or b"", path), edits
    source = creates[0]["source"]
    text = JavaText(split_source_lines(source), True, "\r\n" in source)
    text.lines = text.to_file_lines(text.lines)
    return text, [edit for edit in edits if edit["op"] != "create_file"]


def plan_line_change(text: JavaText, source_file: SourceFile, layout: JavaLayout, edit: dict) -> LineChange:
    if edit["op"] == CLASS_HEADER_OP:
        return plan_replace_class_header(text, layout, edit, is_ts=False)
    if edit["op"] == "replace_method":
        return plan_replace_method(text, source_file, edit, layout)
    if edit["op"] == "delete_method":
        return plan_delete_method(text, source_file, layout, edit)
    return plan_insert_members(text, source_file, layout, edit)


def plan_replace_method(text: JavaText, source_file: SourceFile, edit: dict, layout: JavaLayout | None = None) \
        -> LineChange:
    field_span = find_field_span_if_no_method(text, source_file, layout, edit)
    if field_span is not None:
        return plan_replace_field(text, edit, field_span)
    fn = find_method_span(source_file, edit["method"], edit["start_line"], edit["index"])
    first = text.lines[fn.start - 1]
    indent = leading_whitespace(first)
    new_lines = reindent_lines(split_source_lines(edit["new_source"]), indent)
    new_lines = keep_inline_annotations(first, new_lines, indent)
    return LineChange(edit["index"], fn.start - 1, fn.end, tuple(text.to_file_lines(new_lines)),
                      f"replace_method {edit['method']} (lines {fn.start}-{fn.end})")


def keep_inline_annotations(signature_line: str, new_lines: list[str], indent: str) -> list[str]:
    """`@Override public void f() {` on one line: the annotations are part of the span, so keep them."""
    m = INLINE_ANNOTATIONS.match(signature_line.strip())
    if not m or not new_lines:
        return new_lines
    return [indent + m.group(1) + new_lines[0].lstrip(" \t")] + new_lines[1:]


def plan_delete_method(text: JavaText, source_file: SourceFile, layout: JavaLayout, edit: dict) -> LineChange:
    field_span = find_field_span_if_no_method(text, source_file, layout, edit)
    if field_span is not None:
        return plan_delete_field(text, layout, edit, field_span)
    fn = find_method_span(source_file, edit["method"], edit["start_line"], edit["index"])
    start = find_leading_block_start(text.lines, layout, fn.start - 1)
    start, end = include_one_blank_line(text.lines, start, fn.end)
    return LineChange(edit["index"], start, end, (), f"delete_method {edit['method']} (lines {start + 1}-{end})")


def find_field_span_if_no_method(text: JavaText, source_file: SourceFile, layout: JavaLayout | None,
                                 edit: dict) -> tuple[int, int] | None:
    """Java: when no method / constructor has the edit's name, the field of that name declared at (or within
    START_LINE_TOLERANCE of) start_line, as (first line, exclusive end) 0-based through its ';'. None otherwise."""
    if layout is None or any(short_name(fn.name) == edit["method"] for fn in source_file.functions):
        return None
    candidates = list_field_declarations(text, source_file, layout, edit["method"])
    near = [c for c in candidates if abs(c[0] + 1 - edit["start_line"]) <= START_LINE_TOLERANCE]
    picked = near[0] if near else (candidates[0] if len(candidates) == 1 else None)
    return picked


def list_field_declarations(text: JavaText, source_file: SourceFile, layout: JavaLayout,
                            name: str) -> list[tuple[int, int]]:
    """Field declarations of `name` at class-body depth (outside every method), each through its ';'."""
    if layout.class_open is None or layout.class_close is None:
        return []
    pattern = re.compile(FIELD_DECLARATION.format(name=re.escape(name)))
    in_method = [(fn.start - 1, fn.end - 1) for fn in source_file.functions]
    found = []
    for i, line in enumerate(text.lines):
        if not (layout.class_open < i < layout.class_close) or any(a <= i <= b for a, b in in_method):
            continue
        if layout.starts_in_code[i] and layout.depth_at_start[i] == 1 and pattern.match(line):
            end = next((ln for ln in layout.member_semicolons if ln >= i), None)
            if end is not None:
                found.append((i, end + 1))
    return found


def plan_replace_field(text: JavaText, edit: dict, span: tuple[int, int]) -> LineChange:
    start, end = span
    indent = leading_whitespace(text.lines[start])
    new_lines = reindent_lines(split_source_lines(edit["new_source"]), indent)
    return LineChange(edit["index"], start, end, tuple(text.to_file_lines(new_lines)),
                      f"replace field {edit['method']} (lines {start + 1}-{end})")


def plan_delete_field(text: JavaText, layout: JavaLayout, edit: dict, span: tuple[int, int]) -> LineChange:
    start = find_leading_block_start(text.lines, layout, span[0])
    start, end = include_one_blank_line(text.lines, start, span[1])
    return LineChange(edit["index"], start, end, (), f"delete field {edit['method']} (lines {start + 1}-{end})")


def find_method_span(source_file: SourceFile, method: str, start_line: int, edit_index: int | None = None,
                     statement_start=None) -> Function:
    """The lizard function named `method` starting at `start_line` (signature line). ±2 lines are tolerated only
    when exactly one method of that name exists. Constructors are named like their class. `statement_start(fn)`
    (TS) gives a second accepted start line (the `const` line of a multi-line arrow function)."""
    named = [fn for fn in source_file.functions if short_name(fn.name) == method]
    exact = [fn for fn in named if fn.start == start_line
             or (statement_start is not None and statement_start(fn) == start_line)]
    if exact:
        return exact[0]
    if len(named) == 1 and abs(named[0].start - start_line) <= START_LINE_TOLERANCE:
        return named[0]
    raise EditError(describe_missing_method(source_file, method, start_line, named, edit_index), edit_index)


def short_name(lizard_name: str) -> str:
    """'Foo::bar' | 'Foo.bar' | 'get bar' (lizard's TS getter name) -> 'bar'."""
    tail = lizard_name.rsplit("::", 1)[-1].rsplit(".", 1)[-1]
    return tail.split()[-1] if tail.split() else tail


def describe_missing_method(source_file: SourceFile, method: str, start_line: int, named: list[Function],
                            edit_index: int | None) -> str:
    where = f"edit {edit_index + 1}: " if edit_index is not None else ""
    name = source_file.path.rsplit("/", 1)[-1]
    head = f"{where}no method '{method}' starting near line {start_line} in {name}"
    if named:
        return head + f"; '{method}' starts at line(s) {', '.join(str(fn.start) for fn in named)}"
    listed = [f"{short_name(fn.name)}@{fn.start}" for fn in source_file.functions]
    more = f", ... ({len(listed) - MAX_LISTED_METHODS} more)" if len(listed) > MAX_LISTED_METHODS else ""
    return head + f"; methods there: {', '.join(listed[:MAX_LISTED_METHODS]) or '(none)'}{more}"


def find_leading_block_start(lines: list[str], layout: JavaLayout, signature: int) -> int:
    """First line of the Javadoc / comment / annotation block directly above the signature (0-based). Lines of a
    multi-line annotation count only when its '@' line is found above them; a code line ending in ';', '{' or '}'
    (the previous member) stops the scan."""
    top, i = signature, signature - 1
    while i >= 0:
        raw, code = lines[i].strip(), layout.code_lines[i].strip()
        if not raw:
            break
        if not code:                                   # comment-only line: jump to the comment's first line
            opening = find_comment_opening_line(layout, i)
            if layout.code_lines[opening].strip():
                break                                  # the comment trails a code line (`int x; /* ... */`)
            top, i = opening, opening - 1
            continue
        if code.startswith("@"):
            top = i
        elif code.endswith((";", "{", "}")):
            break
        i -= 1
    return top


def find_comment_opening_line(layout: JavaLayout, line: int) -> int:
    """The line where the comment covering `line` starts (the nearest line at or above it that begins in code)."""
    j = line
    while j > 0 and not layout.starts_in_code[j]:
        j -= 1
    return j


def include_one_blank_line(lines: list[str], start: int, end: int) -> tuple[int, int]:
    if start > 0 and is_blank(lines[start - 1]):
        return start - 1, end
    if end < len(lines) and is_blank(lines[end]):
        return start, end + 1
    return start, end


def plan_insert_members(text: JavaText, source_file: SourceFile, layout: JavaLayout, edit: dict) -> LineChange:
    check_has_class_body(layout, edit)
    indent = find_member_indent(text, layout)
    members = reindent_lines(split_source_lines(edit["source"]), indent)
    if edit["position"] == "fields":
        at, block = place_after_last_field(text.lines, source_file, layout, members)
    else:
        at, block = place_before_class_close(text.lines, layout, members)
    return LineChange(edit["index"], at, at, tuple(text.to_file_lines(block)),
                      f"add_members {edit['position']} (before line {at + 1})")


def check_has_class_body(layout: JavaLayout, edit: dict) -> None:
    where = f"edit {edit['index'] + 1}"
    if layout.class_open is None or layout.class_close is None:
        raise EditError(f"{where}: no top-level class body found in {edit['file']}", edit["index"])
    if layout.class_open == layout.class_close:
        raise EditError(f"{where}: the class body of {edit['file']} is on one line; replace the file content "
                        "with create_file in a new file instead", edit["index"])


def find_member_indent(text: JavaText, layout: JavaLayout) -> str:
    for i in range(layout.class_open + 1, layout.class_close):
        if layout.starts_in_code[i] and layout.depth_at_start[i] == 1 and not is_blank(text.lines[i]):
            return leading_whitespace(text.lines[i])
    outer = leading_whitespace(text.lines[layout.class_open])
    uses_tabs = any(ln.startswith("\t") for ln in text.lines)
    return outer + ("\t" if uses_tabs else DEFAULT_INDENT_UNIT)


def place_after_last_field(lines: list[str], source_file: SourceFile, layout: JavaLayout,
                           members: list[str]) -> tuple[int, list[str]]:
    first_method = min((fn.start - 1 for fn in source_file.functions
                        if layout.class_open < fn.start - 1 < layout.class_close), default=layout.class_close)
    first_member = find_leading_block_start(lines, layout, first_method) if first_method < layout.class_close \
        else first_method
    fields = [ln for ln in layout.member_semicolons if layout.class_open < ln < first_member]
    if fields:
        at = fields[-1] + 1
        return at, [""] + members + ([] if at >= len(lines) or is_blank(lines[at]) else [""])
    at = layout.class_open + 1
    if at < len(lines) and is_blank(lines[at]):
        at += 1
    return at, members + ([] if at >= len(lines) or is_blank(lines[at]) else [""])


def place_before_class_close(lines: list[str], layout: JavaLayout, members: list[str]) -> tuple[int, list[str]]:
    at = layout.class_close
    previous = lines[at - 1] if at > 0 else ""
    needs_gap = at - 1 != layout.class_open and not is_blank(previous)
    return at, ([""] if needs_gap else []) + members


def plan_replace_class_header(text: JavaText, layout: JavaLayout, edit: dict, is_ts: bool) -> LineChange:
    """Replace the named class's declaration (keyword line through the opening '{'); annotations on lines above
    stay, inline ones on the keyword line are kept, and a comment after the '{' is kept."""
    start, end, brace_col = find_class_header_span(layout, edit, is_ts)
    first = text.lines[start]
    indent = leading_whitespace(first)
    new_lines = reindent_header_lines(split_source_lines(edit["new_header"]), indent)
    new_lines = keep_inline_annotations(first, new_lines, indent)
    tail = text.lines[end - 1].rstrip("\r")[brace_col + 1:].rstrip()
    if tail:
        new_lines[-1] += tail
    return LineChange(edit["index"], start, end, tuple(text.to_file_lines(new_lines)),
                      f"replace_class_header {edit['class']} (lines {start + 1}-{end})")


def find_class_header_span(layout: JavaLayout, edit: dict, is_ts: bool) -> tuple[int, int, int]:
    """(keyword line 0-based, exclusive end line, column of the opening '{') of the first declaration of the class."""
    where = f"edit {edit['index'] + 1}"
    pattern = class_declaration_pattern(edit["class"], is_ts)
    for i, code in enumerate(layout.code_lines):
        m = pattern.search(code)
        if m:
            return locate_class_body_brace(layout, i, m.end(), edit, where)
    kinds = "class / interface" if is_ts else "class / interface / enum / record"
    raise EditError(f"{where}: no {kinds} {edit['class']!r} declared in {edit['file']}", edit["index"])


def locate_class_body_brace(layout: JavaLayout, line: int, col: int, edit: dict, where: str) -> tuple[int, int, int]:
    """The first '{' at or after (line, col), outside comments / strings; code after it on that line is an error."""
    for j in range(line, len(layout.code_lines)):
        code = layout.code_lines[j]
        brace = code.find("{", col if j == line else 0)
        if brace < 0:
            continue
        if code[brace + 1:].strip():
            raise EditError(f"{where}: the class body of {edit['class']} starts on its header line "
                            f"{j + 1}; this edit needs the '{{' to end the header line", edit["index"])
        return line, j + 1, brace
    raise EditError(f"{where}: no opening '{{' after the declaration of {edit['class']}", edit["index"])


def reindent_header_lines(lines: list[str], indent: str) -> list[str]:
    """Put the header's first line at `indent` and keep continuation lines relative to it."""
    base = leading_whitespace(lines[0])
    return [indent + (ln[len(base):] if ln.startswith(base) else ln.lstrip(" \t")) if not is_blank(ln) else ""
            for ln in lines]


def trim_deletions_sharing_blank_lines(text: JavaText, changes: list[LineChange]) -> list[LineChange]:
    """Two deletions of neighbouring members both claim the blank line between them: the later one gives it up.
    Only an overlap of blank lines is trimmed; any other overlap stays an error."""
    out = list(changes)
    deletions = sorted((c for c in out if not c.new_lines and not c.is_insert()), key=lambda c: (c.start, c.end))
    for a, b in zip(deletions, deletions[1:]):
        if b.start < a.end < b.end and all(is_blank(ln) for ln in text.lines[b.start:a.end]):
            out[out.index(b)] = dataclasses.replace(b, start=a.end)
    return out


def check_no_overlapping_changes(changes: list[LineChange], path: str) -> None:
    ordered = sorted(changes, key=lambda c: (c.start, c.end, c.index))
    for a_i, a in enumerate(ordered):
        for b in ordered[a_i + 1:]:
            if are_overlapping(a, b):
                first, second = sorted((a, b), key=lambda c: c.index)
                name = path.rsplit("/", 1)[-1]
                raise EditError(f"edit {second.index + 1} overlaps edit {first.index + 1} in {name}: "
                                f"{second.label} vs {first.label}; merge them into one edit", second.index)


def are_overlapping(a: LineChange, b: LineChange) -> bool:
    if a.is_insert() and b.is_insert():
        return False
    if a.is_insert():
        return b.start < a.start < b.end
    if b.is_insert():
        return a.start < b.start < a.end
    return a.start < b.end and b.start < a.end


def apply_line_changes_bottom_up(text: JavaText, changes: list[LineChange]) -> None:
    """Highest line first; at the same line a span goes before an insert, and later inserts go first so the
    inserted blocks end up in edit order."""
    for change in sorted(changes, key=lambda c: (c.start, not c.is_insert(), c.index), reverse=True):
        text.lines[change.start:change.end] = list(change.new_lines)


# ---------------------------------------------------------------------------------------------------------------------
# Imports

@dataclass(frozen=True)
class ImportLine:
    line: int
    is_static: bool
    name: str


def apply_import_edits(text: JavaText, path: str, edits: list[dict]) -> None:
    for edit in edits:
        for is_static, name in edit["imports"]:
            if edit["op"] == "add_imports":
                add_import(text, is_static, name)
            else:
                remove_import(text, path, is_static, name, edit["index"])


def find_import_lines(text: JavaText) -> list[ImportLine]:
    layout = scan_java_layout(text)
    out = []
    for i, ln in enumerate(text.lines):
        if not (layout.starts_in_code[i] and layout.depth_at_start[i] == 0):
            continue
        m = IMPORT_LINE.match(ln)
        if m:
            out.append(ImportLine(i, bool(m.group(1)), re.sub(r"\s+", "", m.group(2))))
    return out


def render_import(text: JavaText, is_static: bool, name: str) -> str:
    return text.to_file_lines([f"import {'static ' if is_static else ''}{name};"])[0]


def add_import(text: JavaText, is_static: bool, name: str) -> None:
    """Insert in sorted position inside the best-matching import group; duplicates are skipped."""
    imports = find_import_lines(text)
    if any(imp.is_static == is_static and imp.name == name for imp in imports):
        return
    line = render_import(text, is_static, name)
    same_kind = [imp for imp in imports if imp.is_static == is_static]
    if same_kind:
        group = pick_import_group(split_import_groups(same_kind), name)
        at = next((imp.line for imp in group if imp.name > name), group[-1].line + 1)
        text.lines[at:at] = [line]
    elif imports:
        insert_import_group_beside_other_kind(text, imports, is_static, line)
    else:
        insert_first_import(text, line)


def split_import_groups(imports: list[ImportLine]) -> list[list[ImportLine]]:
    """Runs of import lines on consecutive lines (the file's blank-line separated groups)."""
    groups: list[list[ImportLine]] = []
    for imp in imports:
        if groups and imp.line == groups[-1][-1].line + 1:
            groups[-1].append(imp)
        else:
            groups.append([imp])
    return groups


def pick_import_group(groups: list[list[ImportLine]], name: str) -> list[ImportLine]:
    """The group sharing the longest package prefix with `name`; without any shared prefix, the last group that
    sorts before it (else the first group)."""
    def shared_segments(group):
        return max(count_shared_segments(imp.name, name) for imp in group)
    best = max(groups, key=shared_segments)
    if shared_segments(best) > 0:
        return best
    before = [g for g in groups if g[0].name < name]
    return before[-1] if before else groups[0]


def count_shared_segments(a: str, b: str) -> int:
    n = 0
    for x, y in zip(a.split(".")[:-1], b.split(".")[:-1]):
        if x != y:
            break
        n += 1
    return n


def insert_import_group_beside_other_kind(text: JavaText, imports: list[ImportLine], is_static: bool,
                                          line: str) -> None:
    if is_static:                                         # static imports come first
        at = imports[0].line
        text.lines[at:at] = [line, ""]
    else:
        at = imports[-1].line + 1
        text.lines[at:at] = ["", line]


def insert_first_import(text: JavaText, line: str) -> None:
    package = next((i for i, ln in enumerate(text.lines) if PACKAGE_LINE.match(ln)), None)
    if package is None:
        text.lines[0:0] = [line, ""]
        return
    at = package + 1
    after = [] if at < len(text.lines) and is_blank(text.lines[at]) else [""]
    text.lines[at:at] = ["", line] + after


def remove_import(text: JavaText, path: str, is_static: bool, name: str, edit_index: int) -> None:
    """Remove an exact import line; error if absent. A name given without `static` also matches the one static
    import of that exact name (and vice versa): the line is unambiguous. An emptied group also loses one blank line."""
    imports = find_import_lines(text)
    match = next((imp for imp in imports if imp.is_static == is_static and imp.name == name), None)
    if match is None:
        other = [imp for imp in imports if imp.name == name]
        match = other[0] if len(other) == 1 else None
    if match is None:
        spec = f"static {name}" if is_static else name
        raise EditError(f"edit {edit_index + 1}: import '{spec}' is not in {path.rsplit('/', 1)[-1]}", edit_index)
    i = match.line
    del text.lines[i]
    if 0 < i < len(text.lines) and is_blank(text.lines[i - 1]) and is_blank(text.lines[i]):
        del text.lines[i]


# ---------------------------------------------------------------------------------------------------------------------
# TypeScript (.ts / .tsx): spans, members, imports

def plan_ts_line_change(text: JavaText, source_file: SourceFile, layout: JavaLayout, edit: dict) -> LineChange:
    if edit["op"] == CLASS_HEADER_OP:
        return plan_replace_class_header(text, layout, edit, is_ts=True)
    if edit["op"] == "replace_method":
        return plan_ts_replace_method(text, source_file, layout, edit)
    if edit["op"] == "delete_method":
        return plan_ts_delete_method(text, source_file, layout, edit)
    if edit["position"] == "module_end":
        return plan_append_at_module_end(text, edit)
    return plan_insert_members(text, source_file, select_ts_class_or_fail(text, layout, edit), edit)


def find_ts_function_span(source_file: SourceFile, layout: JavaLayout, edit: dict,
                          text: JavaText | None = None) -> tuple[int, int]:
    """(first line 0-based, exclusive end) of the named function, starting at its statement's first line; when no
    function has that name, the top-level declaration (const / type / interface / enum / class) of that name."""
    def statement_start(fn: Function) -> int:
        return find_ts_statement_start(layout, fn.start - 1) + 1
    if text is not None and not any(short_name(fn.name) == edit["method"] for fn in source_file.functions):
        span = find_ts_declaration_span(text, layout, edit)
        if span is not None:
            return span
    fn = find_method_span(source_file, edit["method"], edit["start_line"], edit["index"], statement_start)
    return statement_start(fn) - 1, fn.end


def find_ts_declaration_span(text: JavaText, layout: JavaLayout, edit: dict) -> tuple[int, int] | None:
    """A module-level `export const|type|interface|enum|class NAME` at (or within START_LINE_TOLERANCE of) start_line,
    or the only one of that name: (first line, exclusive end) through the end of its statement."""
    pattern = re.compile(TS_DECLARATION.format(name=re.escape(edit["method"])))
    starts = [i for i, ln in enumerate(text.lines)
              if layout.starts_in_code[i] and layout.depth_at_start[i] == 0 and pattern.match(ln)]
    near = [i for i in starts if abs(i + 1 - edit["start_line"]) <= START_LINE_TOLERANCE]
    start = near[0] if near else (starts[0] if len(starts) == 1 else None)
    return None if start is None else (start, find_ts_statement_end(text, layout, start))


def find_ts_statement_end(text: JavaText, layout: JavaLayout, start: int) -> int:
    """Exclusive end of the top-level statement starting at `start`: the first line after which brace and paren depth
    are back to 0 and the line ends the statement (';' or '}', or a blank line / end of file follows)."""
    n = len(text.lines)
    for j in range(start, n):
        nxt = j + 1
        if nxt < n and (layout.depth_at_start[nxt] > 0 or layout.parens_at_start[nxt] > 0):
            continue
        code = layout.code_lines[j].rstrip()
        if nxt >= n or code.endswith((";", "}")) or is_blank(text.lines[nxt]):
            return nxt
    return n


def find_ts_statement_start(layout: JavaLayout, line: int) -> int:
    """lizard starts `const f = async (\n a,\n) => {` at the `) =>` line: walk up while the line starts inside '('."""
    while line > 0 and layout.parens_at_start[line] > 0:
        line -= 1
    return line


def plan_ts_replace_method(text: JavaText, source_file: SourceFile, layout: JavaLayout, edit: dict) -> LineChange:
    start, end = find_ts_function_span(source_file, layout, edit, text)
    first = text.lines[start]
    indent = leading_whitespace(first)
    new_lines = reindent_lines(split_source_lines(edit["new_source"]), indent)
    new_lines = keep_inline_annotations(first, new_lines, indent)
    return LineChange(edit["index"], start, end, tuple(text.to_file_lines(new_lines)),
                      f"replace_method {edit['method']} (lines {start + 1}-{end})")


def plan_ts_delete_method(text: JavaText, source_file: SourceFile, layout: JavaLayout, edit: dict) -> LineChange:
    signature, end = find_ts_function_span(source_file, layout, edit, text)
    start = find_leading_block_start(text.lines, layout, signature)
    start, end = include_one_blank_line(text.lines, start, end)
    return LineChange(edit["index"], start, end, (), f"delete_method {edit['method']} (lines {start + 1}-{end})")


def select_ts_class_or_fail(text: JavaText, layout: JavaLayout, edit: dict) -> JavaLayout:
    chosen = select_ts_class(text, layout, edit.get("class"))
    if chosen is None:
        which = f"class {edit['class']}" if edit.get("class") else "class"
        raise EditError(f"edit {edit['index'] + 1}: no top-level {which} found in {edit['file']}; use position "
                        "\"module_end\" for module-level code", edit["index"])
    return chosen


def plan_append_at_module_end(text: JavaText, edit: dict) -> LineChange:
    """Module-level code goes after the last non-blank line, one blank line apart."""
    members = reindent_lines(split_source_lines(edit["source"]), "")
    at = len(text.lines)
    while at > 0 and is_blank(text.lines[at - 1]):
        at -= 1
    block = ([""] if at > 0 else []) + members
    return LineChange(edit["index"], at, at, tuple(text.to_file_lines(block)), f"add_members module_end (line {at + 1})")


@dataclass(frozen=True)
class TsImport:
    start: int             # first line (0-based)
    end: int               # exclusive
    statement: str         # the statement's text, lines joined with "\n"
    module: str | None     # the module specifier ('./x'); None for `import x = require(...)`

    def norm(self) -> str:
        return normalise_ts_import(self.statement)


def find_ts_import_statements(text: JavaText, start_pattern: re.Pattern = TS_IMPORT_START) -> list[TsImport]:
    """Top-level `import ...` statements (multi-line ones included), in file order; with TS_REEXPORT_START the
    `export ... from '...'` re-exports instead."""
    layout = scan_java_layout(text, True)
    out, i = [], 0
    while i < len(text.lines):
        if layout.starts_in_code[i] and layout.depth_at_start[i] == 0 and start_pattern.match(text.lines[i]):
            stmt = read_ts_import_at(text, layout, i)
            out.append(stmt)
            i = stmt.end
            continue
        i += 1
    return out


def read_ts_import_at(text: JavaText, layout: JavaLayout, start: int) -> TsImport:
    last = min(len(text.lines), start + MAX_IMPORT_LINES)
    for j in range(start, last):
        joined = "\n".join(ln.rstrip("\r") for ln in text.lines[start:j + 1])
        spec = TS_IMPORT_SPEC.search(joined)
        if spec or layout.code_lines[j].rstrip().endswith(";"):
            return TsImport(start, j + 1, joined, spec.group(2) if spec else None)
    return TsImport(start, start + 1, text.lines[start].rstrip("\r"), None)


def apply_ts_import_edits(text: JavaText, path: str, edits: list[dict]) -> None:
    for edit in edits:
        for spec in edit["imports"]:
            if edit["op"] == "add_imports":
                add_ts_import(text, spec)
            else:
                remove_ts_import(text, path, spec, edit["index"])


def add_ts_import(text: JavaText, spec: dict) -> None:
    """After the last import statement (given order kept); an exact duplicate is skipped."""
    imports = find_ts_import_statements(text)
    if any(imp.norm() == spec["norm"] for imp in imports):
        return
    lines = split_source_lines(spec["text"])
    if not lines[-1].rstrip().endswith(";"):
        lines[-1] = lines[-1].rstrip() + ";"
    lines = text.to_file_lines(lines)
    if imports:
        at = imports[-1].end
        text.lines[at:at] = lines
        return
    after = [] if not text.lines or is_blank(text.lines[0]) else [""]
    text.lines[0:0] = lines + after


def remove_ts_import(text: JavaText, path: str, spec: dict, edit_index: int) -> None:
    imports = find_ts_import_statements(text)
    if spec["kind"] == "statement":
        hits = [imp for imp in imports if imp.norm() == spec["norm"]]
    else:
        hits = [imp for imp in imports if imp.module == spec["module"]]
    if spec["kind"] == "name":
        hits = [imp for imp in hits if spec["name"] in list_ts_imported_names(imp)]
    if not hits and spec["kind"] == "module":
        hits = [imp for imp in find_ts_import_statements(text, TS_REEXPORT_START) if imp.module == spec["module"]
                and TS_IMPORT_SPEC.search(imp.statement)]       # a barrel's `export * from './x'` is its import
    if not hits:
        raise EditError(f"edit {edit_index + 1}: import {describe_ts_import_spec(spec)} is not in "
                        f"{path.rsplit('/', 1)[-1]}", edit_index)
    for imp in reversed(hits):
        if spec["kind"] == "name" and len(list_ts_imported_names(imp)) > 1:
            remove_name_from_ts_import(text, imp, spec["name"])
        else:
            delete_ts_import_lines(text, imp)


def describe_ts_import_spec(spec: dict) -> str:
    if spec["kind"] == "statement":
        return f"'{spec['text']}'"
    if spec["kind"] == "module":
        return f"from '{spec['module']}'"
    return f"'{spec['name']}' from '{spec['module']}'"


def split_ts_import_clause(statement: str) -> tuple[str, str | None, list[str]] | None:
    """`import type D, { a, b as c } from './x'` -> ('type ', 'D', ['a', 'b as c']); None if not `... from`."""
    m = TS_IMPORT_PARTS.match(statement)
    if not m:
        return None
    clause = m.group(2).strip()
    named: list[str] = []
    braces = re.search(r"\{(.*)\}", clause, re.S)
    if braces:
        named = [part.strip() for part in braces.group(1).split(",") if part.strip()]
        clause = (clause[:braces.start()] + clause[braces.end():]).strip().strip(",").strip()
    return (m.group(1) or ""), (clause or None), named


def ts_specifier_names(specifier: str) -> set[str]:
    """'type X as Y' -> {'X', 'Y'}; '* as ns' -> {'ns'}."""
    words = [w for w in re.split(r"\s+", specifier.strip()) if w not in ("type", "as", "*")]
    return set(words)


def list_ts_imported_names(imp: TsImport) -> list[str]:
    parts = split_ts_import_clause(imp.statement)
    if parts is None:
        return []
    _, default, named = parts
    names = sorted(ts_specifier_names(default)) if default else []
    return names + [n for spec in named for n in sorted(ts_specifier_names(spec))]


def remove_name_from_ts_import(text: JavaText, imp: TsImport, name: str) -> None:
    """A specifier on its own line is deleted; otherwise the statement is rewritten on one line."""
    own_line = re.compile(rf"\s*(?:type\s+)?{re.escape(name)}(?:\s+as\s+[\w$]+)?\s*,?\s*|\s*(?:type\s+)?[\w$]+"
                          rf"\s+as\s+{re.escape(name)}\s*,?\s*")
    for k in range(imp.start + 1, imp.end - 1):
        if own_line.fullmatch(text.lines[k].rstrip("\r")):
            del text.lines[k]
            return
    type_kw, default, named = split_ts_import_clause(imp.statement)
    if default and name in ts_specifier_names(default):
        default = None
    named = [spec for spec in named if name not in ts_specifier_names(spec)]
    quote = "'" if "'" in imp.statement else '"'
    clause = ", ".join(([default] if default else []) + (["{ " + ", ".join(named) + " }"] if named else []))
    line = f"import {type_kw}{clause} from {quote}{imp.module}{quote};"
    indent = leading_whitespace(text.lines[imp.start])
    text.lines[imp.start:imp.end] = text.to_file_lines([indent + line])


def delete_ts_import_lines(text: JavaText, imp: TsImport) -> None:
    del text.lines[imp.start:imp.end]
    i = imp.start
    if 0 < i < len(text.lines) and is_blank(text.lines[i - 1]) and is_blank(text.lines[i]):
        del text.lines[i]


# ---------------------------------------------------------------------------------------------------------------------
# Unified diff (git format)

def build_file_diff(change: FileChange) -> str:
    before, after = diff_lines(change.before), diff_lines(change.after)
    if before == after:
        return ""
    a_name = "/dev/null" if change.before is None else f"a/{change.path}"
    b_name = "/dev/null" if change.after is None else f"b/{change.path}"
    header = [f"diff --git a/{change.path} b/{change.path}\n"]
    if change.before is None:
        header.append("new file mode 100644\n")
    elif change.after is None:
        header.append("deleted file mode 100644\n")
    body = difflib.unified_diff(before, after, a_name, b_name, n=3, lineterm="\n")
    return "".join(header) + "".join(mark_missing_newline(line) for line in body)


def diff_lines(data: bytes | None) -> list[str]:
    """Lines split on '\\n' only (like git), each keeping its line ending."""
    if not data:
        return []
    text = data.decode("utf-8", "replace")
    parts = text.split("\n")
    lines = [p + "\n" for p in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def mark_missing_newline(line: str) -> str:
    return line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"


# ---------------------------------------------------------------------------------------------------------------------
# Maven (Tier 0)

@dataclass(frozen=True)
class XmlBlock:
    open_start: int
    open_end: int
    close_start: int | None        # None: self-closing <dependencies/>


def detect_eol(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


def detect_xml_indent_unit(text: str) -> str:
    m = re.search(r"\n([ \t]+)<", text)
    return m.group(1) if m else DEFAULT_INDENT_UNIT


def check_dependency_not_declared(text: str, group_id: str, artifact_id: str) -> None:
    try:
        root = ET.fromstring(text.encode("utf-8"))
    except ET.ParseError as exc:
        raise EditError(f"pom.xml is not well-formed XML ({exc})") from None
    for el in root.iter():
        if isinstance(el.tag, str) and "}" in el.tag:
            el.tag = el.tag.split("}", 1)[1]
    for dep in root.findall("./dependencies/dependency"):
        aid, gid = (dep.findtext("artifactId") or "").strip(), (dep.findtext("groupId") or "").strip()
        if aid == artifact_id and (gid == group_id or gid.startswith("${")):
            raise EditError(f"pom.xml already declares {group_id}:{artifact_id}")


def find_project_dependencies(text: str) -> XmlBlock | None:
    """The <dependencies> element that is a direct child of <project>."""
    stack: list[str] = []
    found: tuple[int, int] | None = None
    for m in XML_TOKEN.finditer(text):
        if m.group(2) is None:
            continue
        closing, name, self_closing = m.group(1) == "/", local_name(m.group(2)), m.group(4) == "/"
        if closing:
            if found and name == "dependencies" and stack == ["project", "dependencies"]:
                return XmlBlock(found[0], found[1], m.start())
            if stack and stack[-1] == name:
                stack.pop()
            continue
        if name == "dependencies" and stack == ["project"]:
            if self_closing:
                return XmlBlock(m.start(), m.end(), None)
            found = (m.start(), m.end())
        if not self_closing:
            stack.append(name)
    return None


def find_project_child_tag(text: str, child: str, closing: bool) -> int | None:
    stack: list[str] = []
    for m in XML_TOKEN.finditer(text):
        if m.group(2) is None:
            continue
        is_close, name, self_closing = m.group(1) == "/", local_name(m.group(2)), m.group(4) == "/"
        if is_close:
            if closing and name == child and len(stack) == 1 and child == "project":
                return m.start()
            if stack and stack[-1] == name:
                stack.pop()
            continue
        if not closing and name == child and stack == ["project"]:
            return m.start()
        if not self_closing:
            stack.append(name)
    return None


def local_name(tag: str) -> str:
    return tag.split(":", 1)[-1]


def build_dependency_lines(indent: str, unit: str, group_id: str, artifact_id: str, version: str | None,
                           scope: str | None) -> list[str]:
    child = indent + unit
    lines = [f"{indent}<dependency>", f"{child}<groupId>{xml_escape(group_id)}</groupId>",
             f"{child}<artifactId>{xml_escape(artifact_id)}</artifactId>"]
    if version:
        lines.append(f"{child}<version>{xml_escape(version)}</version>")
    if scope:
        lines.append(f"{child}<scope>{xml_escape(scope)}</scope>")
    return lines + [f"{indent}</dependency>"]


def xml_escape(value: str) -> str:
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def line_start(text: str, pos: int) -> int:
    return text.rfind("\n", 0, pos) + 1


def insert_into_dependencies_block(text: str, block: XmlBlock, unit: str, eol: str, group_id: str, artifact_id: str,
                                   version: str | None, scope: str | None) -> str:
    open_line = line_start(text, block.open_start)
    outer = leading_whitespace(text[open_line:block.open_start])
    dep = build_dependency_lines(outer + unit, unit, group_id, artifact_id, version, scope)
    if block.close_start is None:                         # <dependencies/> -> open + close pair
        lines = [f"{outer}<dependencies>"] + dep + [f"{outer}</dependencies>"]
        return text[:open_line] + eol.join(lines) + text[block.open_end:]
    close_line = line_start(text, block.close_start)
    if text[close_line:block.close_start].strip():        # </dependencies> shares its line with other content
        return text[:block.close_start] + eol + eol.join(dep) + eol + outer + text[block.close_start:]
    return text[:close_line] + eol.join(dep) + eol + text[close_line:]


def insert_new_dependencies_block(text: str, unit: str, eol: str, group_id: str, artifact_id: str,
                                  version: str | None, scope: str | None) -> str:
    """No top-level <dependencies>: add one before the top-level <build>, else before </project>."""
    at = find_project_child_tag(text, "build", closing=False)
    if at is None:
        at = find_project_child_tag(text, "project", closing=True)
    if at is None:
        raise EditError("pom.xml has no <project> element")
    lines = [f"{unit}<dependencies>"] + build_dependency_lines(unit * 2, unit, group_id, artifact_id, version, scope) \
        + [f"{unit}</dependencies>"]
    start = line_start(text, at)
    if text[start:at].strip():
        return text[:at] + eol + eol.join(lines) + eol + text[at:]
    return text[:start] + eol.join(lines) + eol + text[start:]
