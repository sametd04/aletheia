#!/usr/bin/env bash
# Prepare an offline Docker build environment for Fix Proof level L3 ("Project build (Gradle, JDK 25)").
#
#   scripts/prepare_build_env.sh <repo_name> <repo_path> <sha>
#
# What it does (idempotent; re-running refreshes the source tree and re-runs the baseline):
#   1. pulls the JDK image (default eclipse-temurin:25-jdk)
#   2. creates two named volumes: repojudge-<repo>-gradle (Gradle user home: wrapper + dependency cache)
#      and repojudge-<repo>-tree (the source tree of <sha>)
#   3. fills the tree volume from `git archive <sha>` (git objects only, never the working tree)
#   4. starts a long-running container repojudge-build-<repo> with both volumes mounted
#   5. runs the baseline compile of the server Java only (no npm / webapp): ./gradlew compileJava -x webapp
#   6. writes ~/hackatum-tools/buildenv/<repo>/READY.json and, if the baseline passed, disconnects the container
#      from the network so every per-patch build runs with --offline.
#
# Env: REPOJUDGE_TOOLS_DIR (default ~/hackatum-tools), REPOJUDGE_BUILD_IMAGE (default eclipse-temurin:25-jdk),
#      REPOJUDGE_BUILD_MEMORY (default 7g), REPOJUDGE_BUILD_CPUS (default 6), REPOJUDGE_BASELINE_TIMEOUT (s, default 2700).
set -euo pipefail

if [[ $# -ne 3 ]]; then
  echo "usage: $0 <repo_name> <repo_path> <sha>" >&2
  exit 2
fi
REPO=$1
REPO_PATH=$2
SHA=$(git -C "$REPO_PATH" rev-parse --verify "$3^{commit}")

TOOLS="${REPOJUDGE_TOOLS_DIR:-$HOME/hackatum-tools}"
ENV_DIR="$TOOLS/buildenv/$REPO"
IMAGE="${REPOJUDGE_BUILD_IMAGE:-eclipse-temurin:25-jdk}"
MEMORY="${REPOJUDGE_BUILD_MEMORY:-7g}"
CPUS="${REPOJUDGE_BUILD_CPUS:-6}"
BASELINE_TIMEOUT="${REPOJUDGE_BASELINE_TIMEOUT:-2700}"
CONTAINER="repojudge-build-$REPO"
GRADLE_VOL="repojudge-$REPO-gradle"
TREE_VOL="repojudge-$REPO-tree"
TASK="compileJava"
GRADLE_ARGS="compileJava -x webapp --console=plain"
READY="$ENV_DIR/READY.json"

say() { printf '[%s] %s\n' "$(date +%H:%M:%S)" "$*"; }

write_ready_json() {  # baseline seconds errors_file
  local baseline=$1 seconds=$2 errors_file=${3:-}
  local jdk gradle
  jdk=$(docker exec "$CONTAINER" java -version 2>&1 | head -1 || true)
  gradle=$(git -C "$REPO_PATH" show "$SHA:gradle/wrapper/gradle-wrapper.properties" 2>/dev/null \
    | sed -n 's/.*gradle-\([0-9.]*\)-.*/\1/p' | head -1)
  mkdir -p "$ENV_DIR"
  python3 - "$READY" "$REPO" "$SHA" "$CONTAINER" "$IMAGE" "$jdk" "$gradle" "$TASK" "$GRADLE_ARGS" \
    "$baseline" "$seconds" "$errors_file" "$TREE_VOL" "$GRADLE_VOL" "$(cd "$REPO_PATH" && pwd)" <<'PY'
import json, sys, time, os
(out, repo, sha, container, image, jdk, gradle, task, args, baseline, seconds, errors_file,
 tree_vol, gradle_vol, repo_path) = sys.argv[1:]
errors = []
if errors_file and os.path.exists(errors_file):
    errors = [l.rstrip("\n") for l in open(errors_file, encoding="utf-8", errors="replace") if l.strip()][:40]
doc = {"repo": repo, "repo_path": repo_path, "sha": sha, "container": container, "image": image, "jdk": jdk,
       "gradle": gradle, "task": task, "gradle_args": args.split(), "workdir": "/src",
       "volumes": {"tree": tree_vol, "gradle": gradle_vol},
       "baseline": baseline, "seconds": round(float(seconds), 1),
       "created": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
if errors:
    doc["errors"] = errors
tmp = out + ".tmp"
with open(tmp, "w", encoding="utf-8") as fh:
    json.dump(doc, fh, indent=2)
os.replace(tmp, out)
PY
  say "wrote $READY (baseline=$baseline, ${seconds}s)"
}

wait_for_docker() {
  local i
  for i in $(seq 1 36); do
    if docker info >/dev/null 2>&1; then return 0; fi
    sleep 5
  done
  echo "docker is not running (docker info failed for 3 minutes)" >&2
  exit 1
}

create_volumes() {
  docker volume create "$GRADLE_VOL" >/dev/null
  docker volume create "$TREE_VOL" >/dev/null
}

fill_tree_volume_from_git_archive() {
  say "exporting $SHA into volume $TREE_VOL (git archive)"
  git -C "$REPO_PATH" archive --format=tar "$SHA" \
    | docker run --rm -i -v "$TREE_VOL:/src" "$IMAGE" \
        sh -c 'find /src -mindepth 1 -maxdepth 1 -exec rm -rf {} + && tar -x -C /src && echo "$1" > /src/.repojudge-sha' sh "$SHA"
}

start_build_container() {
  docker rm -f "$CONTAINER" >/dev/null 2>&1 || true
  say "starting container $CONTAINER ($IMAGE, memory $MEMORY, cpus $CPUS)"
  docker run -d --init --name "$CONTAINER" \
    --memory "$MEMORY" --cpus "$CPUS" \
    -v "$GRADLE_VOL:/gradle" -v "$TREE_VOL:/src" -w /src \
    -e GRADLE_USER_HOME=/gradle -e CI=true \
    --label repojudge.repo="$REPO" --label repojudge.sha="$SHA" \
    "$IMAGE" sleep infinity >/dev/null
}

run_baseline_compile() {  # -> sets BASELINE_STATUS, BASELINE_SECONDS; log in $ENV_DIR/baseline.log
  local start end rc
  say "baseline: ./gradlew $GRADLE_ARGS (timeout ${BASELINE_TIMEOUT}s)"
  start=$(date +%s)
  set +e
  docker exec "$CONTAINER" timeout "$BASELINE_TIMEOUT" ./gradlew $GRADLE_ARGS > "$ENV_DIR/baseline.log" 2>&1
  rc=$?
  set -e
  end=$(date +%s)
  BASELINE_SECONDS=$((end - start))
  if [[ $rc -eq 0 ]]; then BASELINE_STATUS=passed; else BASELINE_STATUS=failed; fi
  say "baseline exit $rc after ${BASELINE_SECONDS}s"
  tail -5 "$ENV_DIR/baseline.log" || true
}

collect_baseline_errors() {
  grep -E "error:|FAILURE|What went wrong|> " "$ENV_DIR/baseline.log" | head -40 > "$ENV_DIR/baseline_errors.txt" || true
  if [[ $rc_timeout_check -eq 1 ]]; then echo "baseline timed out after ${BASELINE_TIMEOUT}s" >> "$ENV_DIR/baseline_errors.txt"; fi
}

disconnect_container_from_network() {
  local net
  for net in $(docker inspect -f '{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}' "$CONTAINER"); do
    docker network disconnect "$net" "$CONTAINER" && say "disconnected $CONTAINER from network $net"
  done
}

mkdir -p "$ENV_DIR"
rm -f "$READY" "$ENV_DIR/READY.json.broken" "$ENV_DIR/DIRTY.json"
wait_for_docker
say "pulling $IMAGE"
docker pull -q "$IMAGE"
create_volumes
fill_tree_volume_from_git_archive
start_build_container
run_baseline_compile
rc_timeout_check=0
if [[ $BASELINE_SECONDS -ge $BASELINE_TIMEOUT ]]; then rc_timeout_check=1; fi
if [[ $BASELINE_STATUS == passed ]]; then
  disconnect_container_from_network
  write_ready_json passed "$BASELINE_SECONDS"
else
  collect_baseline_errors
  write_ready_json failed "$BASELINE_SECONDS" "$ENV_DIR/baseline_errors.txt"
  exit 1
fi
