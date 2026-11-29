"""Fix Proof L3 (integrations/build_check.py): READY.json matching, javac error parsing, the docker command sequence
with a fake runner, and that the tree is always restored (and a failed restore is remembered). No Docker."""
import hashlib
import io
import json
import tarfile

import pytest

from repojudge.integrations import build_check as bc

SHA = "d8fc4519563de28366e80edd77d2020a2c7a5157"
P = "src/main/java/a/TeamResource.java"


def write_ready(baseline="passed", sha=SHA, **extra):
    d = bc.buildenv_dir("artemis")
    d.mkdir(parents=True, exist_ok=True)
    env = dict(repo="artemis", sha=sha, container="repojudge-build-artemis", image="eclipse-temurin:25-jdk",
               jdk='openjdk version "25.0.5.1" 2026-11-17 LTS', gradle="9.9.2", task="compileJava",
               gradle_args=["compileJava", "-x", "webapp", "--console=plain"], workdir="/src", baseline=baseline, **extra)
    (d / bc.READY_NAME).write_text(json.dumps(env))
    return env


def test_find_ready_build_env_matches_sha_and_baseline():
    assert bc.find_ready_build_env("artemis", SHA) is None
    write_ready()
    assert bc.find_ready_build_env("artemis", SHA)["container"] == "repojudge-build-artemis"
    assert bc.find_ready_build_env("artemis", SHA[:10])["repo_name"] == "artemis"
    assert bc.find_ready_build_env("artemis", "0" * 40) is None
    write_ready(baseline="failed")
    assert bc.find_ready_build_env("artemis", SHA) is None


GRADLE_FAIL = """> Task :compileJava
/src/src/main/java/a/TeamResource.java:103: error: cannot find symbol
    private final TeamService teamService;
                  ^
  symbol:   class TeamService
  location: class TeamResource
/src/src/main/java/a/TeamService.java:7: error: incompatible types: String cannot be converted to int
1 error

FAILURE: Build failed with an exception.
* What went wrong:
Execution failed for task ':compileJava'.
> Compilation failed; see the compiler output below.
/src/src/main/java/a/TeamResource.java:103: error: cannot find symbol
  symbol:   class TeamService
  location: class TeamResource
"""


def test_parse_javac_errors_with_details_and_dedupe():
    errors = bc.parse_javac_errors(GRADLE_FAIL)
    assert errors == [
        dict(file=P, line=103, message="cannot find symbol (symbol: class TeamService) (location: class TeamResource)"),
        dict(file="src/main/java/a/TeamService.java", line=7, message="incompatible types: String cannot be converted to int")]


class FakeDocker:
    """Records docker commands; keeps a dict as the container's tree; scripted Gradle exit code and output."""

    def __init__(self, tree, gradle=(0, "BUILD SUCCESSFUL"), fail_on=None):
        self.tree, self.gradle, self.fail_on, self.cmds = dict(tree), gradle, fail_on, []

    def __call__(self, cmd, stdin, timeout):
        self.cmds.append(cmd)
        argv = cmd[cmd.index("repojudge-build-artemis") + 1:]
        if self.fail_on and self.fail_on(argv, len(self.cmds)):
            return 1, "Error response from daemon: container is not running"
        if argv[0] == "tar":
            with tarfile.open(fileobj=io.BytesIO(stdin)) as tar:
                for m in tar.getmembers():
                    self.tree["/src/" + m.name] = tar.extractfile(m).read()
            return 0, ""
        if argv[0] == "rm":
            for p in argv[2:]:
                self.tree.pop(p, None)
            return 0, ""
        if argv[0] == "timeout":
            return self.gradle
        if argv[0] == "sh":
            return 0, "".join(f"{hashlib.sha1(self.tree[p]).hexdigest()}  {p}\n" if p in self.tree else f"ABSENT  {p}\n"
                              for p in argv[4:])
        raise AssertionError(argv)


@pytest.fixture
def repo(tmp_path):
    import subprocess
    r = tmp_path / "repo"
    (r / "src/main/java/a").mkdir(parents=True)
    (r / P).write_text("class TeamResource {}\n")
    subprocess.run(["git", "init", "-q", str(r)], check=True)
    subprocess.run(["git", "-C", str(r), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(r), "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "x"], check=True)
    sha = subprocess.run(["git", "-C", str(r), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    return r, sha


def env_for(repo):
    r, sha = repo
    return dict(write_ready(sha=sha, repo_path=str(r)), repo_name="artemis")


def test_patch_build_passes_and_tree_is_restored(repo):
    env = env_for(repo)
    original = (repo[0] / P).read_bytes()
    docker = FakeDocker({"/src/" + P: original})
    res = bc.compile_patched_tree(env, {P: b"class TeamResource { int x; }\n", "src/main/java/a/New.java": b"class New {}"},
                                  runner=docker)
    assert res["status"] == "passed" and res["restore"] == "ok" and res["jdk"] == "25.0.5.1"
    assert res["task"] == "./gradlew compileJava -x webapp --console=plain --offline"
    gradle = next(c for c in docker.cmds if "./gradlew" in c)
    assert gradle[:5] == ["docker", "exec", "-w", "/src", "repojudge-build-artemis"] and gradle[-1] == "--offline"
    assert docker.tree == {"/src/" + P: original}                                   # New.java removed again
    assert not (bc.buildenv_dir("artemis") / bc.DIRTY_NAME).exists()


def test_compile_errors_fail_and_still_restore(repo):
    env = env_for(repo)
    original = (repo[0] / P).read_bytes()
    docker = FakeDocker({"/src/" + P: original}, gradle=(1, GRADLE_FAIL))
    res = bc.compile_patched_tree(env, {P: b"broken"}, runner=docker)
    assert res["status"] == "failed" and len(res["errors"]) == 2 and res["restore"] == "ok"
    assert docker.tree["/src/" + P] == original


def test_gradle_infra_failure_and_timeout_are_not_run(repo):
    env = env_for(repo)
    original = (repo[0] / P).read_bytes()
    res = bc.compile_patched_tree(env, {P: b"x"}, runner=FakeDocker({"/src/" + P: original},
                                  gradle=(1, "* What went wrong:\nCould not resolve all dependencies (offline)\n")))
    assert res["status"] == "not_run" and "Could not resolve" in res["reason"]
    res = bc.compile_patched_tree(env, {P: b"x"}, runner=FakeDocker({"/src/" + P: original}, gradle=(124, "")))
    assert res["status"] == "not_run" and "timed out" in res["reason"]


def test_docker_failure_is_not_run_and_failed_restore_is_repaired_next_time(repo):
    env = env_for(repo)
    original = (repo[0] / P).read_bytes()
    # the patch is copied in, Gradle runs, then every docker call fails (daemon gone) -> restore fails
    flaky = FakeDocker({"/src/" + P: original}, fail_on=lambda argv, n: n > 2)
    res = bc.compile_patched_tree(env, {P: b"patched"}, runner=flaky)
    assert res["status"] == "passed" and res["restore"].startswith("restore failed")
    dirty = json.loads((bc.buildenv_dir("artemis") / bc.DIRTY_NAME).read_text())
    assert dirty["paths"] == [P] and flaky.tree["/src/" + P] == b"patched"
    healthy = FakeDocker(flaky.tree)                                                 # next build: repaired first
    res = bc.compile_patched_tree(env, {}, runner=healthy)
    assert res["status"] == "passed" and res["restore"] == "ok" and healthy.tree["/src/" + P] == original
    assert not (bc.buildenv_dir("artemis") / bc.DIRTY_NAME).exists()
    down = FakeDocker({"/src/" + P: original}, fail_on=lambda argv, n: True)
    assert bc.compile_patched_tree(env, {P: b"x"}, runner=down)["status"] == "not_run"


def test_unsafe_paths_never_reach_docker(repo):
    docker = FakeDocker({})
    res = bc.compile_patched_tree(env_for(repo), {"../etc/passwd": b"x"}, runner=docker)
    assert res["status"] == "not_run" and "unsafe path" in res["reason"] and docker.cmds == []
