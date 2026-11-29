#!/usr/bin/env bash
# Install the 4 optional external detectors used by `repojudge judge --precision precise`.
# Idempotent: a tool that is already installed with the pinned version and checksum is skipped.
# Only official sources: GitHub releases of each project (checksums verified), DesigniteJava from its
# GitHub repo at a pinned commit plus our patch (scripts/patches/designitejava.patch).
#   REPOJUDGE_TOOLS_DIR   install root (default ~/hackatum-tools); the adapters read the same variable.
# Needs: curl, unzip, shasum, git, java >= 17 (21 tested), mvn (only to build DesigniteJava).
#   scripts/install_tools.sh callgraph   only (re)compile our call-graph extractor (needs DesigniteJava.jar: JDT inside).
#   scripts/install_tools.sh jdtcheck    only (re)compile the Fix Proof source-level compiler (scripts/jdt-check, same JDT).
#   scripts/install_tools.sh tsc         only install the official TypeScript compiler (npm `typescript`, Fix Proof G5 for TS).
set -euo pipefail

TOOLS="${REPOJUDGE_TOOLS_DIR:-$HOME/hackatum-tools}"
HERE="$(cd "$(dirname "$0")" && pwd)"

RMINER_VERSION=3.2.0
RMINER_URL="https://github.com/tsantalis/RefactoringMiner/releases/download/${RMINER_VERSION}/RefactoringMiner-${RMINER_VERSION}.zip"
RMINER_SHA256=2c96ab4d2a4af5fd2b0e8b42d0ddde41ccc2e5971e3e0c3a38f95acc85e2c081   # published by GitHub (asset digest)

ARCADE_VERSION=v1.2.0
ARCADE_URL="https://github.com/usc-softarch/arcade_core/releases/download/${ARCADE_VERSION}/ARCADE_Core.jar"
ARCADE_SHA256=188b1bf44e7082a946d7317b5d26b7e7f13c893c4afaf09794332d7aaa189ef8   # no digest published (2022 asset); pinned on first download

ARCHLINT_VERSION=v0.17.1
DESIGNITE_REPO=https://github.com/tushartushar/DesigniteJava.git
DESIGNITE_COMMIT=3321c56970d509323f72fbb8c50ca7683cda8fa1                          # master on 2025-03-21 (pom 1.1.2)
DESIGNITE_PATCH="$HERE/patches/designitejava.patch"

TSC_VERSION=7.0.2                                                                   # the version n8n pins (catalog)

say() { printf '%s\n' "$*"; }
sha256_of() { shasum -a 256 "$1" | cut -d' ' -f1; }

download_verified() {  # url dest sha256
  local url=$1 dest=$2 want=$3
  if [[ -f "$dest" && "$(sha256_of "$dest")" == "$want" ]]; then
    say "  $(basename "$dest"): already downloaded, checksum ok"
    return
  fi
  say "  downloading $url"
  # -C - resumes a partial .part file from an earlier, interrupted run
  curl -fsSL --retry 5 --retry-all-errors -C - -o "$dest.part" "$url"
  local got
  got=$(sha256_of "$dest.part")
  if [[ "$got" != "$want" ]]; then
    rm -f "$dest.part"
    say "  CHECKSUM MISMATCH for $url: got $got, want $want" >&2
    exit 1
  fi
  mv "$dest.part" "$dest"
  say "  checksum ok ($want)"
}

install_refactoringminer() {
  say "RefactoringMiner $RMINER_VERSION"
  local d="$TOOLS/refactoringminer"
  mkdir -p "$d"
  download_verified "$RMINER_URL" "$d/RefactoringMiner-$RMINER_VERSION.zip" "$RMINER_SHA256"
  if [[ ! -x "$d/RefactoringMiner-$RMINER_VERSION/bin/RefactoringMiner" ]]; then
    unzip -q -o "$d/RefactoringMiner-$RMINER_VERSION.zip" -d "$d"
  fi
  ln -sfn "RefactoringMiner-$RMINER_VERSION" "$d/current"
  printf 'RefactoringMiner %s sha256=%s\n' "$RMINER_VERSION" "$RMINER_SHA256" > "$d/VERSION"
}

install_arcade() {
  say "ARCADE Core $ARCADE_VERSION"
  local d="$TOOLS/arcade"
  mkdir -p "$d"
  download_verified "$ARCADE_URL" "$d/ARCADE_Core.jar" "$ARCADE_SHA256"
  printf 'ARCADE Core %s sha256=%s\n' "$ARCADE_VERSION" "$ARCADE_SHA256" > "$d/VERSION"
}

archlint_asset() {
  case "$(uname -s)-$(uname -m)" in
    Darwin-arm64) echo "archlint-darwin-arm64 fbb7d3d160d9267cce299c76be40175f970adc61f2b2b1f6f63759ef4aa546dd" ;;
    Darwin-x86_64) echo "archlint-darwin-x64 7ed679cb7f511974daf896dd4cc1efdf230f0e339c3518d19f09f4b9e553d37d" ;;
    Linux-aarch64|Linux-arm64) echo "archlint-linux-arm64 f2956f500df0b44a345a556f077ae1f6348e6a9a51bd189478d375474d2e0903" ;;
    Linux-x86_64) echo "archlint-linux-x64 c0e8776d12a185439e2c65c2508504133fb9a7969d27c97b12011208dd767837" ;;
    *) echo "" ;;
  esac
}

install_archlint() {
  say "archlint $ARCHLINT_VERSION"
  local d="$TOOLS/archlint" asset name sha
  asset=$(archlint_asset)
  if [[ -z "$asset" ]]; then
    say "  no official binary for $(uname -s)-$(uname -m); skipped"
    return
  fi
  read -r name sha <<<"$asset"
  mkdir -p "$d"
  download_verified "https://github.com/archlinter/archlint/releases/download/$ARCHLINT_VERSION/$name" "$d/$name" "$sha"
  chmod +x "$d/$name"
  ln -sfn "$name" "$d/archlint"
  printf 'archlint %s (%s) sha256=%s\n' "$ARCHLINT_VERSION" "$name" "$sha" > "$d/VERSION"
}

install_designite() {
  say "DesigniteJava @ ${DESIGNITE_COMMIT:0:10} + patch (JDT 3.40, TCC/ATFD columns)"
  local d="$TOOLS/designite" patch_sha stamp
  patch_sha=$(sha256_of "$DESIGNITE_PATCH")
  stamp="$DESIGNITE_COMMIT $patch_sha"
  mkdir -p "$d"
  if [[ -f "$d/DesigniteJava.jar" && -f "$d/BUILD" && "$(cat "$d/BUILD")" == "$stamp" ]]; then
    say "  already built from this commit and patch"
  else
    [[ -d "$d/src/.git" ]] || git clone -q "$DESIGNITE_REPO" "$d/src"
    git -C "$d/src" fetch -q origin
    git -C "$d/src" checkout -q --detach "$DESIGNITE_COMMIT"
    git -C "$d/src" reset -q --hard
    git -C "$d/src" clean -qfd
    [[ "$(git -C "$d/src" rev-parse HEAD)" == "$DESIGNITE_COMMIT" ]] || { say "  wrong commit" >&2; exit 1; }
    git -C "$d/src" apply "$DESIGNITE_PATCH"
    (cd "$d/src" && mvn -q -DskipTests package)
    cp "$d/src/target/DesigniteJava.jar" "$d/DesigniteJava.jar"
    printf '%s' "$stamp" > "$d/BUILD"
  fi
  printf 'DesigniteJava 1.1.2 commit=%s patch_sha256=%s jar_sha256=%s\n' "$DESIGNITE_COMMIT" "$patch_sha" \
    "$(sha256_of "$d/DesigniteJava.jar")" > "$d/VERSION"
}

install_callgraph() {
  say "callgraph extractor (scripts/callgraph/CallGraph.java on the JDT inside DesigniteJava.jar)"
  local d="$TOOLS/callgraph" jar="$TOOLS/designite/DesigniteJava.jar" src="$HERE/callgraph/CallGraph.java" stamp
  if [[ ! -f "$jar" ]]; then
    say "  DesigniteJava.jar missing: install designite first; skipped"
    return
  fi
  stamp="callgraph 2 src_sha256=$(sha256_of "$src") jdt_jar_sha256=$(sha256_of "$jar")"   # line 1 = cache key
  if [[ -f "$d/CallGraph.class" && -f "$d/VERSION" && "$(head -1 "$d/VERSION")" == "$stamp" ]]; then
    say "  already compiled from this source and jar"
    return
  fi
  rm -rf "$d"
  mkdir -p "$d"
  javac -nowarn -d "$d" -cp "$jar" "$src"
  printf '%s\n%s\n' "$stamp" "$(javac -version 2>&1)" > "$d/VERSION"
}

install_jdtcheck() {
  say "jdt-check (scripts/jdt-check/DiffCompile.java on the JDT inside DesigniteJava.jar; Fix Proof gate G5)"
  local d="$TOOLS/jdt-check" jar="$TOOLS/designite/DesigniteJava.jar" src="$HERE/jdt-check/DiffCompile.java" stamp
  if [[ ! -f "$jar" ]]; then
    say "  DesigniteJava.jar missing: install designite first; skipped"
    return
  fi
  stamp="jdt-check 1 src_sha256=$(sha256_of "$src") jdt_jar_sha256=$(sha256_of "$jar")"   # line 1 = cache key
  if [[ -f "$d/classes/DiffCompile.class" && -f "$d/VERSION" && "$(head -1 "$d/VERSION")" == "$stamp" ]]; then
    say "  already compiled from this source and jar"
    return
  fi
  rm -rf "$d/classes"
  mkdir -p "$d/classes"
  javac -nowarn --release 21 -d "$d/classes" -cp "$jar" "$src"
  printf '%s\n%s\n' "$stamp" "$(javac -version 2>&1)" > "$d/VERSION"
}

install_tsc() {
  say "tsc (npm package typescript $TSC_VERSION, official; Fix Proof gate G5 for TypeScript)"
  local d="$TOOLS/tsc"
  if ! command -v npm >/dev/null 2>&1; then
    say "  npm missing: install Node.js first; skipped"
    return
  fi
  if [[ -x "$d/node_modules/.bin/tsc" && -f "$d/VERSION" && "$(head -1 "$d/VERSION")" == "typescript $TSC_VERSION" ]]; then
    say "  already installed"
    return
  fi
  mkdir -p "$d"
  npm install --prefix "$d" --no-audit --no-fund --ignore-scripts --save-exact "typescript@$TSC_VERSION" >/dev/null
  printf 'typescript %s\n%s\n' "$TSC_VERSION" "$("$d/node_modules/.bin/tsc" --version)" > "$d/VERSION"
}

print_versions() {
  say ""
  say "Installed in $TOOLS:"
  java -version 2>&1 | head -1 | sed 's/^/  java: /'
  for t in refactoringminer arcade archlint designite callgraph jdt-check tsc; do
    if [[ -f "$TOOLS/$t/VERSION" ]]; then sed 's/^/  /' "$TOOLS/$t/VERSION"; else say "  $t: not installed"; fi
  done
  [[ -x "$TOOLS/archlint/archlint" ]] && "$TOOLS/archlint/archlint" --version 2>/dev/null | head -1 | sed 's/^/  archlint --version: /' || true
}

mkdir -p "$TOOLS"
if [[ "${1:-}" == "callgraph" ]]; then
  install_callgraph
  sed 's/^/  /' "$TOOLS/callgraph/VERSION" 2>/dev/null || true
  exit 0
fi
if [[ "${1:-}" == "jdtcheck" ]]; then
  install_jdtcheck
  sed 's/^/  /' "$TOOLS/jdt-check/VERSION" 2>/dev/null || true
  exit 0
fi
if [[ "${1:-}" == "tsc" ]]; then
  install_tsc
  sed 's/^/  /' "$TOOLS/tsc/VERSION" 2>/dev/null || true
  exit 0
fi
install_refactoringminer
install_arcade
install_archlint
install_designite
install_callgraph
install_jdtcheck
install_tsc
print_versions
