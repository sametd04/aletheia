"""Fix Proof level L2 for TypeScript: type-check a patch with the official `tsc` (gate G5 "No new compile errors").

No install and no node_modules: tsc sees the repo's own TypeScript sources (exported from git at the base sha, never
the working tree) and nothing else. npm packages stay unresolved on BOTH sides, so the check compares error multisets:

  before  the changed files as they are at `sha` (+ `extra_units`, e.g. importers), in the exported tree
  after   the same files in a hard-linked copy of that tree with the patch written over it (deleted files removed)
  program a generated tsconfig per owning package tsconfig: its compilerOptions (extends chain resolved inside the
          repo, `paths` made absolute), `files` = only the changed files + extra_units, noEmit, skipLibCheck,
          allowJs false, types [] (no @types without node_modules)
  key     (TS code, message) with the tree paths and line/column numbers taken out; the file is NOT in the key, so
          moved code carries its baseline errors with it
  new     multiset(after) - multiset(before)
  excused TS2307 "Cannot find module 'x'" when x is a non-relative specifier that no `paths` entry maps into the repo
          (an npm package: absent on both sides)

Tool: the `typescript` npm package installed by `scripts/install_tools.sh tsc` into $REPOJUDGE_TOOLS_DIR/tsc.
Missing node/tsc, a crash or a timeout -> status "not_run" with the reason, never "ok".
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
from collections import Counter
from pathlib import Path

from repojudge.integrations.external_tools import export_tree_with_git_archive, read_tool_version, tools_dir

TOOL = "tsc"
TS_SUFFIXES = (".ts", ".tsx", ".mts", ".cts")
EXPORT_PATTERNS = ("*.ts", "*.tsx", "*.mts", "*.cts", "tsconfig*.json", "package.json")
DIAGNOSTIC = re.compile(r"^(?P<file>.+?)\((?P<line>\d+),(?P<col>\d+)\): error (?P<code>TS\d+): (?P<msg>.*)$")
GLOBAL_DIAGNOSTIC = re.compile(r"^error (?P<code>TS\d+): (?P<msg>.*)$")
MISSING_MODULE = re.compile(r"^Cannot find module '([^']+)'")
LINE_COL = re.compile(r"\(\d+,\d+\)|:\d+:\d+")
DROPPED_OPTIONS = ("composite", "incremental", "tsBuildInfoFile", "outDir", "outFile", "rootDir", "rootDirs",
                   "declaration", "declarationMap", "declarationDir", "emitDeclarationOnly", "sourceMap",
                   "inlineSourceMap", "plugins", "baseUrl", "paths", "typeRoots", "types", "noEmit", "allowJs",
                   "checkJs", "skipLibCheck", "build")
FORCED_OPTIONS = dict(noEmit=True, skipLibCheck=True, allowJs=False, types=[], incremental=False, composite=False)
MAX_LISTED = 40
MAX_EXTENDS = 10


# ---------------------------------------------------------------- public entry points

def find_tsc() -> Path | None:
    """The installed tsc launcher, or None when it or node is missing."""
    tsc = tools_dir() / TOOL / "node_modules" / ".bin" / "tsc"
    return tsc if tsc.exists() and shutil.which("node") else None


def compile_before_and_after_ts(repo: str, sha: str, changed: dict[str, bytes | None], extra_units: list[str],
                                timeout: float = 300) -> dict:
    """Type-check the changed TS files (+ extra_units) before and after the patch; same dict as jdt_check."""
    t0 = time.time()
    tsc = find_tsc()
    if tsc is None:
        return build_not_run_result("tsc not installed (needs node and `scripts/install_tools.sh tsc`)", t0)
    ts_changed = {p: b for p, b in changed.items() if is_ts_file(p)}
    if not ts_changed:
        return build_not_run_result("no TypeScript file changed", t0)
    try:
        base = export_ts_tree_once(repo, sha)
        units = list(dict.fromkeys([*ts_changed, *(u for u in extra_units if is_ts_file(u))]))
        work_root = tools_dir() / TOOL / "work"
        work_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="run-", dir=work_root) as work:
            after = build_after_tree(base, Path(work) / "after", ts_changed)
            before_raw = check_tree(tsc, base, units, Path(work) / "cfg-before", timeout)
            after_raw = check_tree(tsc, after, units, Path(work) / "cfg-after", timeout)
            path_prefixes = read_path_alias_prefixes(base, units)
    except TscError as e:
        return build_not_run_result(str(e), t0)
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError, KeyError) as e:
        return build_not_run_result(f"{type(e).__name__}: {str(e)[:200]}", t0)
    return build_result(before_raw, after_raw, units, path_prefixes, t0)


def is_ts_file(path: str) -> bool:
    return path.endswith(TS_SUFFIXES)


# ---------------------------------------------------------------- base tree export (once per sha) and after tree

class TscError(RuntimeError):
    """tsc crashed, timed out or wrote no readable output."""


def tree_cache_dir() -> Path:
    return tools_dir() / TOOL / "trees"


def export_ts_tree_once(repo: str, sha: str) -> Path:
    """TS sources, tsconfigs and package.json files of `sha` via `git archive` into <tools>/tsc/trees/<sha> (temp dir,
    then rename: a half-written export is never used). Reused by every later call for the same sha."""
    dest = tree_cache_dir() / sha
    if (dest / ".complete").exists():
        return dest
    tree_cache_dir().mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=f".{sha[:10]}-", dir=tree_cache_dir()))
    try:
        export_tree_with_git_archive(repo, sha, tmp, list_matching_pathspecs(repo, sha))
        (tmp / ".complete").write_text(sha + "\n")
        if dest.exists():
            shutil.rmtree(dest, ignore_errors=True)
        tmp.rename(dest)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return dest


def list_matching_pathspecs(repo: str, sha: str) -> tuple[str, ...]:
    """Glob pathspecs for the export patterns that match at least one file (git archive fails on a pathspec that
    matches nothing, e.g. *.tsx in a backend-only repo)."""
    names = subprocess.run(["git", "-C", repo, "ls-tree", "-r", "--name-only", sha], capture_output=True, check=True,
                           encoding="utf-8", errors="replace").stdout.splitlines()
    basenames = {n.rsplit("/", 1)[-1] for n in names}
    specs = tuple(f":(glob)**/{p}" for p in EXPORT_PATTERNS if any(fnmatch.fnmatchcase(b, p) for b in basenames))
    if not specs:
        raise TscError(f"no TypeScript sources at {sha[:10]}")
    return specs


def build_after_tree(base: Path, after: Path, ts_changed: dict[str, bytes | None]) -> Path:
    """Hard-linked copy of the base tree (cheap, same file system), then the patch: changed files are unlinked and
    written fresh (the cached base files are never touched), deleted files are removed."""
    shutil.copytree(base, after, copy_function=link_or_copy_file, symlinks=True)
    for path, blob in ts_changed.items():
        dest = after / path
        if dest.exists() or dest.is_symlink():
            dest.unlink()
        if blob is not None:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(blob)
    return after


def link_or_copy_file(src: str, dst: str) -> None:
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


# ---------------------------------------------------------------- generated tsconfig per owning package

def check_tree(tsc: Path, tree: Path, units: list[str], cfg_dir: Path, timeout: float) -> list[dict]:
    """Errors of one side: one tsc run per owning package tsconfig, over the units that exist on this side."""
    cfg_dir.mkdir(parents=True, exist_ok=True)
    errors = []
    for i, (config, files) in enumerate(sorted(group_units_by_tsconfig(tree, units).items(), key=lambda kv: str(kv[0]))):
        generated = write_generated_tsconfig(tree, config, files, cfg_dir / f"tsconfig.{i}.json")
        errors += run_tsc(tsc, generated, tree, timeout)
    return errors


def group_units_by_tsconfig(tree: Path, units: list[str]) -> dict[Path | None, list[str]]:
    groups: dict[Path | None, list[str]] = {}
    for u in units:
        if (tree / u).is_file():
            groups.setdefault(find_owning_tsconfig(tree, u), []).append(u)
    return groups


def find_owning_tsconfig(tree: Path, unit: str) -> Path | None:
    """Nearest tsconfig.json above the file (inside the tree), or None."""
    folder = (tree / unit).parent
    while True:
        if (folder / "tsconfig.json").is_file():
            return folder / "tsconfig.json"
        if folder == tree or tree not in folder.parents:
            return None
        folder = folder.parent


def write_generated_tsconfig(tree: Path, config: Path | None, files: list[str], dest: Path) -> Path:
    options = read_merged_compiler_options(tree, config) if config else {}
    options = {k: v for k, v in options.items() if k not in DROPPED_OPTIONS and k != "_paths"}
    options.update(FORCED_OPTIONS)
    paths = read_merged_compiler_options(tree, config).get("_paths") if config else None
    if paths:
        options["paths"] = paths
    dest.write_text(json.dumps(dict(compilerOptions=options, files=[str(tree / f) for f in files]), indent=1))
    return dest


def read_merged_compiler_options(tree: Path, config: Path, depth: int = 0) -> dict:
    """compilerOptions of `config` merged over its extends chain (relative paths or workspace packages in the tree;
    an unresolvable parent is skipped). `paths` are made absolute (relative to baseUrl or the defining config) and
    kept under the key "_paths"."""
    data = read_jsonc(config)
    merged: dict = {}
    if depth < MAX_EXTENDS:
        for parent in list_extends(data.get("extends")):
            parent_path = resolve_extends(tree, config.parent, parent)
            if parent_path is not None:
                merged.update(read_merged_compiler_options(tree, parent_path, depth + 1))
    own = dict(data.get("compilerOptions") or {})
    if own.get("paths") or own.get("baseUrl"):
        merged["_paths"] = build_absolute_paths(config.parent, own)
    merged.update({k: v for k, v in own.items() if k not in ("paths", "baseUrl")})
    return merged


def list_extends(value) -> list[str]:
    if isinstance(value, str):
        return [value]
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def resolve_extends(tree: Path, folder: Path, spec: str) -> Path | None:
    if spec.startswith("."):
        candidates = [folder / spec]
    else:
        name, _, rest = split_package_specifier(spec)
        pkg = find_workspace_package(tree, name)
        candidates = [pkg / rest] if pkg is not None and rest else []
    for c in candidates:
        for p in (c, Path(str(c) + ".json"), c / "tsconfig.json"):
            if p.is_file():
                return p
    return None


def split_package_specifier(spec: str) -> tuple[str, str, str]:
    parts = spec.split("/")
    n = 2 if spec.startswith("@") else 1
    return "/".join(parts[:n]), "/", "/".join(parts[n:])


def find_workspace_package(tree: Path, name: str) -> Path | None:
    """Folder of the package.json in the tree whose "name" is `name` (index cached in the tree)."""
    index_file = tree / ".packages.json"
    if index_file.exists():
        index = json.loads(index_file.read_text())
    else:
        index = build_workspace_package_index(tree)
        try:
            index_file.write_text(json.dumps(index))
        except OSError:
            pass
    rel = index.get(name)
    return tree / rel if rel is not None else None


def build_workspace_package_index(tree: Path) -> dict[str, str]:
    index = {}
    for pj in sorted(tree.rglob("package.json")):
        try:
            name = json.loads(pj.read_text(encoding="utf-8")).get("name")
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(name, str):
            index.setdefault(name, pj.parent.relative_to(tree).as_posix())
    return index


def build_absolute_paths(folder: Path, options: dict) -> dict[str, list[str]]:
    """`paths` with absolute targets; a bare baseUrl becomes {"*": [baseUrl/*]} (TS 7 has no baseUrl)."""
    base = (folder / options["baseUrl"]) if isinstance(options.get("baseUrl"), str) else folder
    paths = options.get("paths") or ({"*": ["*"]} if options.get("baseUrl") else {})
    return {k: [os.path.normpath(base / t) for t in v if isinstance(t, str)]
            for k, v in paths.items() if isinstance(v, list)}


def read_jsonc(path: Path) -> dict:
    """A tsconfig (JSON with comments and trailing commas); {} when unreadable."""
    try:
        obj = json.loads(strip_json_comments(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}
    return obj if isinstance(obj, dict) else {}


def strip_json_comments(text: str) -> str:
    out, i, n, in_str = [], 0, len(text), False
    while i < n:
        c = text[i]
        if in_str:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 1
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
            out.append(c)
        elif text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
            continue
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        else:
            out.append(c)
        i += 1
    return re.sub(r",(\s*[}\]])", r"\1", "".join(out))


# ---------------------------------------------------------------- running tsc and reading its output

def run_tsc(tsc: Path, config: Path, tree: Path, timeout: float) -> list[dict]:
    cmd = [str(tsc), "-p", str(config), "--pretty", "false"]
    p = subprocess.Popen(cmd, cwd=str(tree), stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
                         encoding="utf-8", errors="replace")
    try:
        out, err = p.communicate(timeout=max(1.0, timeout))
    except subprocess.TimeoutExpired:
        os.killpg(p.pid, signal.SIGKILL)
        p.communicate()
        raise TscError(f"tsc timed out (limit {timeout:.0f}s)") from None
    if p.returncode not in (0, 1, 2):
        raise TscError(f"tsc failed (exit {p.returncode}: {(err or out).strip()[-160:]})")
    return parse_tsc_output(out, tree)


def parse_tsc_output(text: str, tree: Path) -> list[dict]:
    """[{file, line, code, message}] from `--pretty false` output; indented continuation lines join the message;
    file paths are made tree-relative and the tree prefix is taken out of messages."""
    errors: list[dict] = []
    for line in text.splitlines():
        m = DIAGNOSTIC.match(line) or GLOBAL_DIAGNOSTIC.match(line)
        if m:
            g = m.groupdict()
            errors.append(dict(file=relative_to_tree(g.get("file") or "", tree), line=int(g.get("line") or 0),
                               code=g["code"], message=strip_tree_prefix(g["msg"], tree)))
        elif errors and line[:1].isspace() and line.strip():
            errors[-1]["message"] += " " + strip_tree_prefix(line.strip(), tree)
    return errors


def relative_to_tree(file: str, tree: Path) -> str:
    if not file:
        return ""
    p = Path(file)
    if not p.is_absolute():
        p = tree / p
    try:
        return Path(os.path.normpath(p)).relative_to(tree).as_posix()
    except ValueError:
        return file


def strip_tree_prefix(message: str, tree: Path) -> str:
    return message.replace(str(tree) + "/", "").replace(str(tree), "")


def read_path_alias_prefixes(tree: Path, units: list[str]) -> list[str]:
    """Prefixes of the `paths` aliases of the owning tsconfigs (e.g. "@/"): such specifiers point into the repo."""
    prefixes = set()
    for config in {find_owning_tsconfig(tree, u) for u in units if (tree / u).is_file()} - {None}:
        for key in (read_merged_compiler_options(tree, config).get("_paths") or {}):
            prefixes.add(key.split("*")[0])
    return sorted(prefixes)


# ---------------------------------------------------------------- comparison

def build_result(before: list[dict], after: list[dict], units: list[str], alias_prefixes: list[str], t0: float) -> dict:
    surplus = subtract_error_multisets(after, before)
    new, excused = split_excused_errors(surplus, alias_prefixes)
    return dict(status="ok", reason="", units_checked=len(units), errors_before=len(before), errors_after=len(after),
                new_errors=new[:MAX_LISTED], new_error_count=len(new), excused=excused[:MAX_LISTED],
                excused_count=len(excused), seconds=round(time.time() - t0, 1),
                tool_version=read_tool_version(TOOL) or "tsc")


def build_error_key(error: dict) -> tuple[str, str]:
    """(code, message) without line/column numbers and extra spaces."""
    return error["code"], " ".join(LINE_COL.sub("", error["message"]).split())


def subtract_error_multisets(after: list[dict], before: list[dict]) -> list[dict]:
    """After-errors whose key occurs more often after than before (the last occurrences are listed)."""
    extra = Counter(build_error_key(e) for e in after) - Counter(build_error_key(e) for e in before)
    surplus = []
    for e in reversed(after):
        k = build_error_key(e)
        if extra[k] > 0:
            extra[k] -= 1
            surplus.append(e)
    return list(reversed(surplus))


def split_excused_errors(errors: list[dict], alias_prefixes: list[str]) -> tuple[list[dict], list[dict]]:
    new, excused = [], []
    for e in errors:
        entry = dict(file=e["file"], line=e["line"], message=f"{e['code']}: {e['message']}")
        reason = find_excuse(e, alias_prefixes)
        (excused if reason else new).append(dict(entry, reason=reason) if reason else entry)
    return new, excused


def find_excuse(error: dict, alias_prefixes: list[str]) -> str | None:
    """Why a new error is not the patch's fault (npm packages are absent on both sides), or None."""
    m = MISSING_MODULE.match(error["message"])
    if error["code"] == "TS2307" and m and is_npm_specifier(m.group(1), alias_prefixes):
        return f"npm package {m.group(1)} (no node_modules)"
    return None


def is_npm_specifier(spec: str, alias_prefixes: list[str]) -> bool:
    if spec.startswith((".", "/")):
        return False
    return not any(p and spec.startswith(p) for p in alias_prefixes)


def build_not_run_result(reason: str, t0: float) -> dict:
    return dict(status="not_run", reason=reason, units_checked=0, errors_before=0, errors_after=0, new_errors=[],
                new_error_count=0, excused=[], excused_count=0, seconds=round(time.time() - t0, 1),
                tool_version=read_tool_version(TOOL) if (tools_dir() / TOOL / "VERSION").exists() else None)
