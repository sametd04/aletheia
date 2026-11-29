"""Fix Proof level L3: compile a patched tree with the project's own build (Gradle, JDK 25) in a prepared Docker container.

`scripts/prepare_build_env.sh <repo> <repo_path> <sha>` builds the environment once: a long-running container
`repojudge-build-<repo>` with the tree of <sha> (from `git archive`) in a volume, a warm Gradle cache, a passing
baseline compile and no network. It writes $REPOJUDGE_TOOLS_DIR/buildenv/<repo>/READY.json.

Per patch (`compile_patched_tree`), one build at a time (lock file next to READY.json):
  1. copy the changed files into the container's tree (tar over `docker exec -i`), delete deleted ones
  2. run the incremental compile offline: ./gradlew <task> -x webapp --offline
  3. parse javac errors (`path:line: error: message`)
  4. ALWAYS restore the original files (git show <sha>:<path> when READY.json names the repo, else the copies read
     from the container before patching) and verify every restored file by sha1. A failed restore (docker hiccup) is
     recorded in DIRTY.json and repaired before the next build; without a repo path to read the originals from, the
     environment is retired instead (READY.json -> READY.json.broken), so no build ever runs on a dirty tree.
Any docker failure -> status "not_run" with the reason (never "passed").
"""
from __future__ import annotations

import base64
import fcntl
import hashlib
import io
import json
import re
import subprocess
import tarfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable

from repojudge.integrations.external_tools import tools_dir

READY_NAME = "READY.json"
DIRTY_NAME = "DIRTY.json"
LOCK_NAME = "build.lock"
WORKDIR = "/src"
JAVAC_ERROR = re.compile(r"^(?P<path>[^\s:][^:]*\.java):(?P<line>\d+): error: (?P<message>.+)$")
DETAIL = re.compile(r"^\s+(symbol|location|required|found|reason):\s+(.+)$")
TIMEOUT_EXIT = 124            # coreutils `timeout` inside the container
MAX_ERRORS = 40
DOCKER_TIMEOUT = 60

Runner = Callable[[list[str], "bytes | None", float], tuple[int, str]]


def run_subprocess(cmd: list[str], stdin: bytes | None, timeout: float) -> tuple[int, str]:
    """(exit code, stdout+stderr text). A timeout is exit TIMEOUT_EXIT; a missing docker binary is exit 127."""
    try:
        p = subprocess.run(cmd, input=stdin, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return TIMEOUT_EXIT, f"timed out after {timeout:.0f}s"
    except FileNotFoundError:
        return 127, f"{cmd[0]} not found"
    return p.returncode, (p.stdout + p.stderr).decode("utf-8", "replace")


# ---------------------------------------------------------------- public entry points

def buildenv_dir(repo_name: str) -> Path:
    return tools_dir() / "buildenv" / repo_name


def find_ready_build_env(repo_name: str, sha: str) -> dict | None:
    """READY.json of the repo when it is for this sha and its baseline compile passed; else None."""
    try:
        env = json.loads((buildenv_dir(repo_name) / READY_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(env, dict) or env.get("baseline") != "passed" or not is_same_sha(env.get("sha"), sha):
        return None
    return dict(env, repo_name=repo_name)


def compile_patched_tree(env: dict, changed: dict[str, bytes | None], timeout: float = 300,
                         runner: Runner = run_subprocess) -> dict:
    """Compile the env's tree with `changed` applied; the tree is restored afterwards. Returns the contract dict."""
    t0 = time.time()
    bad = find_unsafe_paths(changed)
    if bad:
        return build_result("not_run", env, t0, reason=f"unsafe path in patch: {bad[0]}")
    try:
        with hold_build_lock(env, timeout):
            return compile_with_restore(env, changed, timeout, runner, t0)
    except TimeoutError as e:
        return build_result("not_run", env, t0, reason=str(e))
    except DockerError as e:
        return build_result("not_run", env, t0, reason=str(e))


# ---------------------------------------------------------------- one build

class DockerError(RuntimeError):
    """A docker command failed (daemon down, container gone, copy failed)."""


def compile_with_restore(env: dict, changed: dict[str, bytes | None], timeout: float, runner: Runner, t0: float) -> dict:
    dirty = read_dirty_paths(env)
    originals = read_original_files(env, sorted(set(changed) | set(dirty)), runner)
    try:
        repair_files_left_dirty(env, {p: originals[p] for p in dirty}, runner)
        write_files_into_container(env, changed, runner)
        code, output = run_incremental_compile(env, timeout, runner)
    finally:
        restore = restore_original_files(env, originals, runner)
        record_restore_outcome(env, originals, restore)
    result = judge_compile_output(env, code, output, t0)
    result["restore"] = restore
    return result


def read_dirty_paths(env: dict) -> list[str]:
    try:
        return list(json.loads((buildenv_dir(env["repo_name"]) / DIRTY_NAME).read_text()).get("paths") or [])
    except (OSError, ValueError, KeyError, AttributeError):
        return []


def repair_files_left_dirty(env: dict, originals: dict[str, bytes | None], runner: Runner) -> None:
    if not originals:
        return
    write_files_into_container(env, originals, runner)
    check = verify_files_by_sha1(env, originals, runner)
    if check != "ok":
        raise DockerError(f"tree left dirty by an earlier build could not be repaired ({check})")


def record_restore_outcome(env: dict, originals: dict[str, bytes | None], restore: str) -> None:
    """ok -> forget DIRTY.json; failed -> remember the paths (repaired next time) or retire the env (no repo path)."""
    if not env.get("repo_name"):
        return
    dirty = buildenv_dir(env["repo_name"]) / DIRTY_NAME
    if restore == "ok":
        dirty.unlink(missing_ok=True)
    elif env.get("repo_path"):
        dirty.write_text(json.dumps(dict(paths=sorted(originals), reason=restore)))
    else:
        retire_build_env(env)


def read_original_files(env: dict, paths: list[str], runner: Runner) -> dict[str, bytes | None]:
    """Content at the env's sha per path (None = the file does not exist there)."""
    repo_path = env.get("repo_path")
    if repo_path:
        return {p: read_blob_from_git(repo_path, env["sha"], p) for p in paths}
    return {p: read_file_from_container(env, p, runner) for p in paths}


def read_blob_from_git(repo_path: str, sha: str, path: str) -> bytes | None:
    p = subprocess.run(["git", "-C", repo_path, "show", f"{sha}:{path}"], capture_output=True)
    return p.stdout if p.returncode == 0 else None


def read_file_from_container(env: dict, path: str, runner: Runner) -> bytes | None:
    """Base64 through the text channel keeps the bytes exact."""
    code, out = runner(build_exec_command(env, ["sh", "-c", 'test -f "$1" && base64 "$1" || echo __MISSING__',
                                                "sh", container_path(path)]), None, DOCKER_TIMEOUT)
    if code != 0:
        raise DockerError(f"docker exec failed while reading {path}: {out.strip()[-200:]}")
    if out.strip() == "__MISSING__":
        return None
    return base64.b64decode("".join(out.split()))


def write_files_into_container(env: dict, files: dict[str, bytes | None], runner: Runner) -> None:
    """Present files arrive as one tar stream; absent ones (None) are deleted."""
    present = {p: b for p, b in files.items() if b is not None}
    if present:
        code, out = runner(build_exec_command(env, ["tar", "-x", "-C", WORKDIR], interactive=True),
                           build_tar_stream(present), DOCKER_TIMEOUT)
        if code != 0:
            raise DockerError(f"copy into container failed: {out.strip()[-200:]}")
    absent = [container_path(p) for p, b in files.items() if b is None]
    if absent:
        code, out = runner(build_exec_command(env, ["rm", "-f", *absent]), None, DOCKER_TIMEOUT)
        if code != 0:
            raise DockerError(f"delete in container failed: {out.strip()[-200:]}")


def build_tar_stream(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for path, blob in sorted(files.items()):
            info = tarfile.TarInfo(path)
            info.size, info.mode, info.mtime = len(blob), 0o644, int(time.time())
            tar.addfile(info, io.BytesIO(blob))
    return buf.getvalue()


def run_incremental_compile(env: dict, timeout: float, runner: Runner) -> tuple[int, str]:
    cmd = build_exec_command(env, ["timeout", str(int(timeout)), "./gradlew", *build_gradle_args(env)])
    return runner(cmd, None, timeout + 30)


def build_gradle_args(env: dict) -> list[str]:
    args = list(env.get("gradle_args") or [env.get("task") or "compileJava", "-x", "webapp", "--console=plain"])
    return args if "--offline" in args else [*args, "--offline"]


def build_exec_command(env: dict, argv: list[str], interactive: bool = False) -> list[str]:
    return ["docker", "exec", *(["-i"] if interactive else []), "-w", env.get("workdir") or WORKDIR,
            env["container"], *argv]


def restore_original_files(env: dict, originals: dict[str, bytes | None], runner: Runner) -> str:
    """'ok' when every file is back at its original content (sha1 checked inside the container), else the reason."""
    try:
        write_files_into_container(env, originals, runner)
        return verify_files_by_sha1(env, originals, runner)
    except DockerError as e:
        return f"restore failed: {e}"


def verify_files_by_sha1(env: dict, originals: dict[str, bytes | None], runner: Runner) -> str:
    paths = sorted(originals)
    script = 'for f in "$@"; do if [ -e "$f" ]; then sha1sum "$f"; else echo "ABSENT  $f"; fi; done'
    code, out = runner(build_exec_command(env, ["sh", "-c", script, "sh", *map(container_path, paths)]), None,
                       DOCKER_TIMEOUT)
    if code != 0:
        return f"restore check failed: {out.strip()[-200:]}"
    got = parse_sha1sum_output(out)
    for p in paths:
        want = hashlib.sha1(originals[p]).hexdigest() if originals[p] is not None else "ABSENT"
        if got.get(container_path(p)) != want:
            return f"restore check failed: {p} is {got.get(container_path(p))}, want {want}"
    return "ok"


def parse_sha1sum_output(out: str) -> dict[str, str]:
    rows = {}
    for line in out.splitlines():
        digest, _, path = line.partition("  ")
        if path:
            rows[path.strip()] = digest.strip()
    return rows


def retire_build_env(env: dict) -> None:
    ready = buildenv_dir(env["repo_name"]) / READY_NAME if env.get("repo_name") else None
    if ready is not None and ready.exists():
        ready.replace(ready.with_name(READY_NAME + ".broken"))


# ---------------------------------------------------------------- output

def judge_compile_output(env: dict, code: int, output: str, t0: float) -> dict:
    errors = parse_javac_errors(output)
    if code == 0:
        return build_result("passed", env, t0)
    if code == TIMEOUT_EXIT:
        return build_result("not_run", env, t0, reason="Gradle compile timed out")
    if errors or "Compilation failed" in output:
        return build_result("failed", env, t0, reason=f"{len(errors)} compile error(s)", errors=errors[:MAX_ERRORS])
    return build_result("not_run", env, t0, reason="Gradle failed before compiling: " + summarize_failure(output))


def parse_javac_errors(output: str) -> list[dict]:
    """javac lines `path:line: error: message` (+ symbol/location details); paths relative to the tree."""
    errors: list[dict] = []
    for line in output.splitlines():
        m = JAVAC_ERROR.match(line.strip())
        if m:
            errors.append(dict(file=relative_to_tree(m["path"]), line=int(m["line"]), message=m["message"].strip()))
            continue
        d = DETAIL.match(line)
        if d and errors:
            errors[-1]["message"] += f" ({d[1]}: {d[2].strip()})"
    return dedupe_errors(errors)


def dedupe_errors(errors: list[dict]) -> list[dict]:
    """Gradle repeats the compiler output in its failure summary: keep the first of each (file, line, message)."""
    seen, out = set(), []
    for e in errors:
        key = (e["file"], e["line"], e["message"])
        if key not in seen:
            seen.add(key)
            out.append(e)
    return out


def summarize_failure(output: str) -> str:
    lines = [l.strip() for l in output.splitlines() if l.strip()]
    for i, l in enumerate(lines):
        if l.startswith("* What went wrong"):
            return " ".join(lines[i + 1:i + 3])[:240]
    return (lines[-1] if lines else "no output")[:240]


def build_result(status: str, env: dict, t0: float, reason: str = "", errors: list | None = None) -> dict:
    return dict(status=status, reason=reason, seconds=round(time.time() - t0, 1), errors=errors or [],
                task=" ".join(["./gradlew", *build_gradle_args(env)]) if env.get("container") else env.get("task"),
                jdk=read_jdk_version(env.get("jdk")), gradle=env.get("gradle"))


def read_jdk_version(raw: str | None) -> str | None:
    """'openjdk version "25.0.5.1" 2026-11-17 LTS' (READY.json, `java -version`) -> '25.0.5.1'."""
    m = re.search(r'version "([^"]+)"', raw or "")
    return m.group(1) if m else raw


# ---------------------------------------------------------------- small helpers

def is_same_sha(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return False
    n = min(len(a), len(b))
    return n >= 7 and a[:n] == b[:n]


def find_unsafe_paths(changed: dict) -> list[str]:
    return [p for p in changed if not p or p.startswith("/") or ".." in Path(p).parts or "\\" in p]


def container_path(path: str) -> str:
    return f"{WORKDIR}/{path}"


def relative_to_tree(path: str) -> str:
    return path[len(WORKDIR) + 1:] if path.startswith(WORKDIR + "/") else path


@contextmanager
def hold_build_lock(env: dict, timeout: float):
    """One build per environment at a time (flock on buildenv/<repo>/build.lock); waits up to `timeout` seconds."""
    path = buildenv_dir(env.get("repo_name") or env.get("repo") or "unknown") / LOCK_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as fh:
        wait_for_lock(fh, path, timeout)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def wait_for_lock(fh, path: Path, timeout: float) -> None:
    deadline = time.time() + timeout
    while True:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.time() >= deadline:
                raise TimeoutError(f"another build held {path} for {timeout:.0f}s") from None
            time.sleep(0.5)
