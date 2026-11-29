"""Fix Proof level L2: source-level compile of a patch with Eclipse JDT (gate G5 "No new compile errors").

No build and no library jars: JDT resolves every type declared in the repo's own Java source roots (exported from git
at the base sha, never the working tree) and the JDK of the running VM. Library types (Spring, Jakarta, ...) stay
unresolved on BOTH sides, so the check compares error multisets, not error lists:

  before  the changed units as they are at `sha`, plus `extra_units` (e.g. callers), on the base source path
  after   the same units with the patch applied, on an overlay source path (overlay roots shadow the base roots;
          only changed files are written; a deleted file is shadowed by a stub that declares no type)
  new     multiset(after messages) - multiset(before messages), across ALL units (moved code carries its baseline
          errors with it, so a per-file or per-line comparison would blame the move itself)
  excused "X cannot be resolved (to a type)" / "The import a.b.X cannot be resolved" only when X is explicitly imported
          from a package that is not in the repo (no jars on the class path); "... refers to the missing type X" when
          no X.java exists in the repo; "undefined method/field" and "No exception of type X can be thrown" problems
          whose type has an unresolved library supertype (DiffCompile reports it; the member may be inherited).
  import  an unresolved library type that the unit does NOT import (explicitly, or by a wildcard from outside the repo)
          would also fail the real build; such errors get their own key (message + NOT_IMPORTED), so dropping a library
          import while the type is still used shows up as new errors instead of cancelling out.

Tool: scripts/jdt-check/DiffCompile.java compiled by `scripts/install_tools.sh jdtcheck` into
$REPOJUDGE_TOOLS_DIR/jdt-check/classes (JDT 3.40 from DesigniteJava.jar). Missing java/jar/tool, a crash or a
timeout -> status "not_run" with the reason, never "ok".
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import time
from collections import Counter
from pathlib import Path

from repojudge.integrations.external_tools import TMP, export_tree_with_git_archive, read_tool_version, run_command, \
    tools_dir

TOOL = "jdt-check"
HEAP = "-Xmx4g"
JAVA_PATHSPEC = (":(glob)**/*.java",)
PACKAGE = re.compile(rb"(?m)^\s*(?:@[\w.]+(?:\([^)]*\))?\s*)*package\s+([\w.]+)\s*;")
ANY_PACKAGE = re.compile(rb"(?m)^\s*package\s")
IMPORT = re.compile(r"(?m)^\s*import\s+(static\s+)?([\w.]+)(\.\*)?\s*;")
UNRESOLVED_TYPE = re.compile(r"^([\w$.]+) cannot be resolved(?: to a type)?$")
UNRESOLVED_IMPORT = re.compile(r"^The import ([\w$.]+) cannot be resolved$")
MISSING_TYPE = re.compile(r"refers to the missing type ([\w$.]+)$")
NOT_IMPORTED = " [library type used without an import]"
MAX_LISTED = 40


# ---------------------------------------------------------------- public entry points

def find_diff_compiler() -> Path | None:
    """The compiled class dir, or None when DiffCompile is not compiled, DesigniteJava.jar is missing or java is absent."""
    classes = tools_dir() / TOOL / "classes"
    if not (classes / "DiffCompile.class").exists() or not jdt_jar().exists() or not shutil.which("java"):
        return None
    return classes


def compile_before_and_after(repo: str, sha: str, changed: dict[str, bytes | None], extra_units: list[str],
                             timeout: float = 300) -> dict:
    """Compile the changed Java units (+ extra_units) before and after the patch; returns the contract dict."""
    t0 = time.time()
    classes = find_diff_compiler()
    if classes is None:
        return build_not_run_result("jdt-check not installed (needs java, DesigniteJava.jar and "
                                    "`scripts/install_tools.sh jdtcheck`)", t0)
    java_changed = {p: b for p, b in changed.items() if p.endswith(".java")}
    if not java_changed and not extra_units:
        return build_not_run_result("no Java unit changed", t0)
    try:
        base = export_java_tree_once(repo, sha)
        layout = read_or_detect_source_layout(base)
        with tempfile.TemporaryDirectory(prefix="repojudge-jdt-", dir=TMP) as work:
            overlay = Path(work) / "overlay"
            write_overlay_files(overlay, java_changed, base)
            request = build_request_lines(base, overlay, layout["roots"], java_changed, extra_units)
            raw = run_diff_compiler(classes, request, Path(work), timeout)
            sources = dict(before=read_before_sources(base, java_changed, extra_units),
                           after=read_after_sources(base, java_changed, extra_units))
    except DiffCompileError as e:
        return build_not_run_result(str(e), t0)
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError, KeyError) as e:
        return build_not_run_result(f"{type(e).__name__}: {str(e)[:200]}", t0)
    return build_result(raw, layout, sources, t0)


# ---------------------------------------------------------------- base tree export (once per sha) and layout

class DiffCompileError(RuntimeError):
    """The tool crashed, timed out or wrote no readable output."""


def jdt_jar() -> Path:
    return tools_dir() / "designite" / "DesigniteJava.jar"


def tree_cache_dir() -> Path:
    return tools_dir() / TOOL / "trees"


def export_java_tree_once(repo: str, sha: str) -> Path:
    """Java files of `sha` via `git archive` into <tools>/jdt-check/trees/<sha> (written to a temp dir, then renamed,
    so a half-written export is never used). Reused by every later call for the same sha."""
    dest = tree_cache_dir() / sha
    if (dest / ".complete").exists():
        return dest
    tree_cache_dir().mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=f".{sha[:10]}-", dir=tree_cache_dir()))
    try:
        export_tree_with_git_archive(repo, sha, tmp, JAVA_PATHSPEC)
        (tmp / ".complete").write_text(sha + "\n")
        if dest.exists():
            shutil.rmtree(dest, ignore_errors=True)
        tmp.rename(dest)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return dest


def read_or_detect_source_layout(base: Path) -> dict:
    """{"roots": [...relative], "packages": [...], "type_names": [...file stems]} cached in <base>/.layout.json. A root is a folder minus the package
    path of the files in it (first file per folder decides); files whose folder does not end in their package path
    (templates such as `package ${packageName};`) are ignored. Order: see rank_source_root."""
    cached = base / ".layout.json"
    if cached.exists():
        return json.loads(cached.read_text())
    roots, packages = set(), set()
    files = list(base.rglob("*.java"))
    for folder in sorted({p.parent for p in files}):
        pkg = read_package_of_folder(folder)
        root = root_of_folder(base, folder, pkg)
        if root is not None:
            roots.add(root)
            packages.add(pkg)
    layout = dict(roots=sorted(roots, key=rank_source_root), packages=sorted(packages),
                  type_names=sorted({p.stem for p in files}))
    cached.write_text(json.dumps(layout))
    return layout


def rank_source_root(root: str) -> tuple:
    """Lookup order: production roots (src/main/java first), then other roots (templates, scripts), then tests."""
    return ("/test/" in f"/{root}/", not f"/{root}".endswith("/src/main/java"), root)


def read_package_of_folder(folder: Path) -> str | None:
    """Package of the folder's first file; "" = default package; None = unreadable (template placeholder)."""
    for f in sorted(folder.glob("*.java")):
        head = f.read_bytes()[:8192]
        m = PACKAGE.search(head)
        if m:
            return m.group(1).decode()
        return None if ANY_PACKAGE.search(head) else ""
    return None


def root_of_folder(base: Path, folder: Path, pkg: str | None) -> str | None:
    if pkg is None:
        return None
    rel = folder.relative_to(base).as_posix()
    pkg_path = pkg.replace(".", "/")
    if not pkg_path:
        return rel if rel != "." else ""
    if rel == pkg_path:
        return ""
    return rel[:-len(pkg_path) - 1] if rel.endswith("/" + pkg_path) else None


# ---------------------------------------------------------------- overlay and request

def write_overlay_files(overlay: Path, java_changed: dict[str, bytes | None], base: Path) -> None:
    """After-versions of changed files; a deleted file becomes a stub with only its package line, so the base copy
    no longer supplies its types (JDT takes the first file named X.java on the source path)."""
    for path, after in java_changed.items():
        dest = overlay / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(after if after is not None else build_deleted_file_stub(base / path))


def build_deleted_file_stub(base_file: Path) -> bytes:
    m = PACKAGE.search(base_file.read_bytes()[:8192]) if base_file.exists() else None
    return (b"package " + m.group(1) + b";\n") if m else b"\n"


def build_request_lines(base: Path, overlay: Path, roots: list[str], java_changed: dict[str, bytes | None],
                        extra_units: list[str]) -> list[str]:
    """Tab-separated DiffCompile request: before = base roots + units at sha; after = overlay roots first, then the
    base roots, + the patched units (unchanged extra units are compiled from the base files on the after path)."""
    overlay_roots = [overlay / r for r in [*roots, *roots_of_new_files(java_changed, roots)]]
    for r in overlay_roots:
        r.mkdir(parents=True, exist_ok=True)
    after_roots = [*overlay_roots[:len(roots)], *(base / r for r in roots), *overlay_roots[len(roots):]]
    lines = [f"root\tbefore\t{base / r}" for r in roots] + [f"root\tafter\t{r}" for r in after_roots]
    units = list(dict.fromkeys([*java_changed, *(u for u in extra_units if u.endswith(".java"))]))
    for u in units:
        if (base / u).exists():
            lines.append(f"unit\tbefore\t{u}\t{base / u}")
        if u in java_changed and java_changed[u] is not None:
            lines.append(f"unit\tafter\t{u}\t{overlay / u}")
        elif u not in java_changed and (base / u).exists():
            lines.append(f"unit\tafter\t{u}\t{base / u}")
    return lines


def roots_of_new_files(java_changed: dict[str, bytes | None], roots: list[str]) -> list[str]:
    """Source roots for added files that are under no known root (a new module): folder minus package path."""
    extra = []
    for path, after in java_changed.items():
        if after is None or any(path.startswith(r + "/") or r == "" for r in roots):
            continue
        m = PACKAGE.search(after[:8192])
        folder = str(Path(path).parent.as_posix())
        pkg_path = m.group(1).decode().replace(".", "/") if m else ""
        if not pkg_path:
            extra.append(folder)
        elif folder.endswith(pkg_path):
            extra.append(folder[:-len(pkg_path)].rstrip("/"))
    return list(dict.fromkeys(extra))


def run_diff_compiler(classes: Path, request: list[str], work: Path, timeout: float) -> dict:
    req, out = work / "request.tsv", work / "out.json"
    req.write_text("\n".join(request) + "\n", encoding="utf-8")
    cmd = ["java", HEAP, "-cp", f"{classes}:{jdt_jar()}", "DiffCompile", "--request", str(req), "--out", str(out)]
    state, _ = run_command(cmd, timeout)
    if state != "ok":
        raise DiffCompileError(f"DiffCompile {state} (limit {timeout:.0f}s)" if state == "timed out" else f"DiffCompile {state}")
    try:
        return json.loads(out.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise DiffCompileError(f"DiffCompile wrote no readable output ({type(e).__name__})") from None


def read_before_sources(base: Path, java_changed: dict[str, bytes | None], extra_units: list[str]) -> dict[str, str]:
    """Text of every before-side unit (base files)."""
    return {u: (base / u).read_text(encoding="utf-8", errors="replace")
            for u in dict.fromkeys([*java_changed, *extra_units]) if (base / u).exists()}


def read_after_sources(base: Path, java_changed: dict[str, bytes | None], extra_units: list[str]) -> dict[str, str]:
    """Text of every after-side unit (for the import check of the excuse rule)."""
    out = {}
    for u in dict.fromkeys([*java_changed, *extra_units]):
        blob = java_changed.get(u) if u in java_changed else ((base / u).read_bytes() if (base / u).exists() else None)
        if blob is not None:
            out[u] = blob.decode("utf-8", "replace")
    return out


# ---------------------------------------------------------------- comparison

def build_result(raw: dict, layout: dict, sources: dict[str, dict[str, str]], t0: float) -> dict:
    repo = RepoNames(set(layout["packages"]), set(layout["type_names"]))
    before = list_errors(raw["sides"]["before"]["units"], sources["before"], repo)
    after = list_errors(raw["sides"]["after"]["units"], sources["after"], repo)
    surplus = subtract_error_multisets(after, before)
    new, excused = split_excused_errors(surplus, repo, sources["after"])
    units = set(raw["sides"]["before"]["units"]) | set(raw["sides"]["after"]["units"])
    return dict(status="ok", reason="", units_checked=len(units), errors_before=len(before), errors_after=len(after),
                new_errors=new[:MAX_LISTED], new_error_count=len(new), excused=excused[:MAX_LISTED],
                excused_count=len(excused), seconds=round(time.time() - t0, 1),
                jdt_seconds=dict(before=raw["sides"]["before"]["seconds"], after=raw["sides"]["after"]["seconds"]),
                tool_version=f"{read_tool_version(TOOL)} (JDT compliance {raw.get('compliance')})")


class RepoNames:
    """Packages declared in the repo's source roots and the simple names of its .java files."""

    def __init__(self, packages: set[str], type_names: set[str]):
        self.packages, self.type_names = packages, type_names


def list_errors(units: dict[str, list[dict]], sources: dict[str, str], repo: RepoNames) -> list[dict]:
    return [dict(file=name, line=p["line"], message=build_error_key(p["message"], sources.get(name, ""), repo),
                 id=p["id"], missing_hierarchy=bool(p.get("missing_hierarchy")))
            for name, problems in sorted(units.items()) for p in problems if p.get("error")]


def build_error_key(message: str, source: str, repo: RepoNames) -> str:
    """Normalised message; an unresolved library type the unit does not import gets the NOT_IMPORTED suffix."""
    msg = " ".join(message.split())
    m = UNRESOLVED_TYPE.match(msg)
    if m and is_library_type_used_without_import(m.group(1).split(".")[0], source, repo):
        return msg + NOT_IMPORTED
    return msg


def is_library_type_used_without_import(simple: str, source: str, repo: RepoNames) -> bool:
    """No X.java in the repo, no explicit import of X and no wildcard import from outside the repo that could supply
    it: the real compiler fails here too ("cannot find symbol")."""
    if not simple[:1].isupper() or simple in repo.type_names or find_explicit_import(simple, source):
        return False
    return not any(star and not static and not is_in_repo_package(name, repo.packages)
                   for static, name, star in IMPORT.findall(source))


def is_in_repo_package(name: str, repo_packages: set[str]) -> bool:
    return name in repo_packages or is_in_repo_name(name, repo_packages)


def subtract_error_multisets(after: list[dict], before: list[dict]) -> list[dict]:
    """After-errors whose message occurs more often after than before (the last occurrences are listed)."""
    extra = Counter(e["message"] for e in after) - Counter(e["message"] for e in before)
    surplus = []
    for e in reversed(after):
        if extra[e["message"]] > 0:
            extra[e["message"]] -= 1
            surplus.append(e)
    return list(reversed(surplus))


def split_excused_errors(errors: list[dict], repo: RepoNames, after_sources: dict[str, str]) \
        -> tuple[list[dict], list[dict]]:
    new, excused = [], []
    for e in errors:
        reason = find_excuse(e, repo, after_sources.get(e["file"], ""))
        entry = dict(file=e["file"], line=e["line"], message=e["message"])
        (excused if reason else new).append(dict(entry, reason=reason) if reason else entry)
    return new, excused


def find_excuse(error: dict, repo: RepoNames, source: str) -> str | None:
    """Why a new error is not the patch's fault (library types are absent on both sides), or None."""
    msg = error["message"]
    if msg.endswith(NOT_IMPORTED):
        return None
    m = UNRESOLVED_IMPORT.match(msg)
    if m and not is_in_repo_name(m.group(1), repo.packages):
        return f"library import {m.group(1)} (no jars on the class path)"
    m = UNRESOLVED_TYPE.match(msg)
    if m:
        imported = find_explicit_import(m.group(1).split(".")[0], source)
        if imported and not is_in_repo_name(imported, repo.packages):
            return f"{m.group(1)} is imported from library {imported.rsplit('.', 1)[0]} (no jars on the class path)"
    m = MISSING_TYPE.search(msg)
    if m and m.group(1).split(".")[-1] not in repo.type_names:
        return f"{m.group(1)} is a library type (no jars on the class path)"
    if error.get("missing_hierarchy"):
        return "member of a type whose supertype is a library type (no jars on the class path)"
    return None


def find_explicit_import(simple: str, source: str) -> str | None:
    for m in IMPORT.finditer(source):
        name, star = m.group(2), m.group(3)
        if not star and name.rsplit(".", 1)[-1] == simple:
            return name
    return None


def is_in_repo_name(qualified: str, repo_packages: set[str]) -> bool:
    """True when some prefix of the dotted name is a package declared in the repo's source roots."""
    parts = qualified.split(".")
    return any(".".join(parts[:i]) in repo_packages for i in range(1, len(parts)))


def build_not_run_result(reason: str, t0: float) -> dict:
    return dict(status="not_run", reason=reason, units_checked=0, errors_before=0, errors_after=0, new_errors=[],
                new_error_count=0, excused=[], excused_count=0, seconds=round(time.time() - t0, 1),
                tool_version=read_tool_version(TOOL) if (tools_dir() / TOOL / "VERSION").exists() else None)
