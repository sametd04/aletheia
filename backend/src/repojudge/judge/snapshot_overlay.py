"""Fix Proof re-analysis: the judged snapshot B with a patch laid over it, analysed again in about a second.

`overlay_snapshot` re-parses only the changed files and rebuilds everything derived from them (import model, rules,
declared partition, roles, class facts) exactly as `snapshots.load_snapshot` does, so the overlay equals a fresh load
of a commit with the same change. `detect_findings` re-runs the snapshot-only detectors of `commands/judge.py`
(design smells, rule divergences, package cycle, manifest divergences); history-based detectors (co-change) need
commits and are not re-run. Nothing touches the target repo's working tree: all reads are git objects.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

from repojudge.core.model import build_model
from repojudge.core.parse import MAX_BYTES, is_config, lang_of, parse_file, read_configs
from repojudge.core.rules import detect_rules
from repojudge.judge import antipatterns, design, evidence, manifest_rules
from repojudge.judge.fix_proof_types import AfterState, ProofBase
from repojudge.judge.snapshots import Snapshot, class_infos, declared_partition, file_role, load_snapshot

ROOT_TSCONFIG = "tsconfig.json"
_MODEL_CONFIGS: dict[str, tuple[str | None, dict[str, str]]] = {}    # sha -> (root tsconfig text, configs)
_MANIFEST_TEXTS: dict[str, dict[str, str]] = {}                       # sha -> manifest texts


class ProofBaseError(Exception):
    """The judged result cannot be re-analysed (judge.json missing or broken, commit not in the repo)."""


# ---------------------------------------------------------------------------------------------------------------------
# Public API

def load_proof_base(repo: str, out: Path) -> ProofBase:
    """Snapshot B of `out/judge.json`, its frozen bars, manifests and the baseline findings to compare patches with."""
    judged = read_judge_json(Path(out))
    sha, judge_hash, bars = read_judged_commit_and_bars(judged, Path(out))
    check_commit_exists(repo, sha)
    snap = load_snapshot(repo, sha)
    remember_model_configs(repo, sha)
    manifests = manifest_rules.build_manifests(read_manifest_texts_cached(repo, sha))
    baseline = detect_findings(snap, bars, manifests)
    return ProofBase(repo, Path(out), judged, snap, bars, manifests, baseline, sha, judge_hash)


def overlay_snapshot(snap: Snapshot, changed: dict[str, bytes | None], repo: str | None = None) -> Snapshot:
    """A new Snapshot = `snap` with `changed` (path -> new bytes, None = deleted) applied; `snap` is not mutated.
    The tsconfig / config texts are cached per sha (load_proof_base fills the cache; else pass `repo`)."""
    blobs = overlay_source_blobs(snap.blobs, changed)
    files = reparse_changed_files(snap.files, blobs, changed)
    tsconfig, configs = overlay_model_configs(read_model_configs_cached(snap.sha, repo), changed)
    model = build_model(files, tsconfig, configs=configs)
    rules = detect_rules(blobs, files)
    roles = {p: file_role(p) for p in files}
    declared = declared_partition(files, model)
    after = Snapshot(snap.spec, snap.sha, snap.date, blobs, files, model, rules, declared, roles)
    after.classes = class_infos(after)
    return after


def detect_findings(snap: Snapshot, bars: dict, manifests) -> list[dict]:
    """Snapshot-only candidates in the order of commands/judge.py `_candidates`, with `id` and refined evidence."""
    found = design.detect(snap, bars) + antipatterns.rule_divergences(snap) + antipatterns.package_cycle(snap) \
        + manifest_rules.manifest_divergences(snap, manifests)
    evidence.refine_design_evidence(found, snap)
    for f in found:
        f["id"] = finding_id(f["kind"], f["key"])
    return sorted(found, key=lambda f: f["id"])


def finding_identity(finding: dict) -> tuple[str, str]:
    return finding["kind"], finding["key"]


def finding_id(kind: str, key: str) -> str:
    """Same id as commands/judge.py `_fid` (judge.json finding ids)."""
    return kind + ":" + hashlib.sha1(key.encode()).hexdigest()[:8]


def overlay_manifests(base: ProofBase, changed: dict[str, bytes | None]):
    """Manifests after the patch: the base ones unless a manifest file (pom.xml / package.json / baseline) changed."""
    if not any(manifest_rules.is_manifest_path(p) for p in changed):
        return base.manifests
    texts = overlay_manifest_texts(read_manifest_texts_cached(base.repo, base.b_sha), changed)
    return manifest_rules.build_manifests(texts)


def build_after_state(base: ProofBase, changed: dict[str, bytes | None]) -> AfterState:
    """Overlay the patch on B, rebuild manifests if needed, and detect findings again."""
    snap = overlay_snapshot(base.snap, changed, base.repo)
    return AfterState(snap, detect_findings(snap, base.bars, overlay_manifests(base, changed)))


# ---------------------------------------------------------------------------------------------------------------------
# judge.json and the repo

def read_judge_json(out: Path) -> dict:
    path = out / "judge.json"
    if not path.is_file():
        raise ProofBaseError(f"{path} not found: run `repojudge judge` for this repo first")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ProofBaseError(f"{path} is not valid JSON ({exc})") from None


def read_judged_commit_and_bars(judged: dict, out: Path) -> tuple[str, str, dict]:
    try:
        return judged["b"]["sha"], judged["hash"], judged["thresholds"]
    except (KeyError, TypeError):
        raise ProofBaseError(f"{out / 'judge.json'} lacks b.sha, hash or thresholds (re-run the judge)") from None


def check_commit_exists(repo: str, sha: str) -> None:
    proc = subprocess.run(["git", "-C", repo, "cat-file", "-e", f"{sha}^{{commit}}"], capture_output=True)
    if proc.returncode != 0:
        raise ProofBaseError(f"commit {sha} of judge.json is not in {repo} (fetch it or re-run the judge)")


# ---------------------------------------------------------------------------------------------------------------------
# Overlay pieces (each mirrors one step of snapshots.load_snapshot)

def is_source_blob(path: str, data: bytes) -> bool:
    """The same filter core.parse.read_blobs applies."""
    return bool(lang_of(path)) and len(data) <= MAX_BYTES


def overlay_source_blobs(blobs: dict, changed: dict[str, bytes | None]) -> dict:
    """Copy of the source blobs with the changes applied, sorted by path like read_blobs."""
    out = dict(blobs)
    for path, data in changed.items():
        if data is None or not is_source_blob(path, data):
            out.pop(path, None)
        else:
            out[path] = data
    return dict(sorted(out.items()))


def reparse_changed_files(files: dict, blobs: dict, changed: dict[str, bytes | None]) -> dict:
    """path -> SourceFile in blob order; only changed paths are parsed again."""
    return {p: parse_file(p, blobs[p]) if p in changed or p not in files else files[p] for p in blobs}


def remember_model_configs(repo: str, sha: str) -> tuple[str | None, dict[str, str]]:
    """Root tsconfig text + module-resolution configs at `sha`, read once per sha (as load_snapshot reads them)."""
    if sha not in _MODEL_CONFIGS:
        ts = subprocess.run(["git", "-C", repo, "show", f"{sha}:{ROOT_TSCONFIG}"], capture_output=True,
                            encoding="utf-8", errors="replace")
        _MODEL_CONFIGS[sha] = (ts.stdout if ts.returncode == 0 else None, read_configs(repo, sha))
    return _MODEL_CONFIGS[sha]


def read_model_configs_cached(sha: str, repo: str | None) -> tuple[str | None, dict[str, str]]:
    if sha in _MODEL_CONFIGS:
        return _MODEL_CONFIGS[sha]
    if repo is None:
        raise ProofBaseError(f"no configs cached for {sha[:10]}: call load_proof_base or pass repo= to overlay_snapshot")
    return remember_model_configs(repo, sha)


def overlay_model_configs(cached: tuple[str | None, dict[str, str]],
                          changed: dict[str, bytes | None]) -> tuple[str | None, dict[str, str]]:
    """Apply changed package.json / tsconfig files to the cached configs (copies; the cache stays as read)."""
    tsconfig, configs = cached
    if not any(is_config(p) or p == ROOT_TSCONFIG for p in changed):
        return tsconfig, configs
    configs = dict(configs)
    for path, data in changed.items():
        text = None if data is None else data.decode("utf-8", "replace")
        if path == ROOT_TSCONFIG:
            tsconfig = text
        if is_config(path):
            if text is None:
                configs.pop(path, None)
            else:
                configs[path] = text
    return tsconfig, dict(sorted(configs.items()))


def read_manifest_texts_cached(repo: str, sha: str) -> dict[str, str]:
    if sha not in _MANIFEST_TEXTS:
        _MANIFEST_TEXTS[sha] = manifest_rules.read_manifest_texts(repo, sha)
    return _MANIFEST_TEXTS[sha]


def overlay_manifest_texts(texts: dict[str, str], changed: dict[str, bytes | None]) -> dict[str, str]:
    out = dict(texts)
    for path, data in changed.items():
        if not manifest_rules.is_manifest_path(path):
            continue
        if data is None:
            out.pop(path, None)
        else:
            out[path] = data.decode("utf-8", "replace")
    return dict(sorted(out.items()))
