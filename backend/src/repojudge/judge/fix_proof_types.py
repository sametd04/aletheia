"""Shared data types of the Fix Proof feature (an LLM patch checked by deterministic gates).

Dependency-free on purpose: every Fix Proof module (patch apply, overlay, gates,
LLM client, report) imports these types, so this file imports nothing from the package.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

VERSION = "fix-proof 1"
GATE_STATUSES = ("passed", "failed", "not_run", "not_applicable")
GATES = (  # (id, name, level) in receipt order
    ("G1", "Applies cleanly", 1),
    ("G2", "Stays in scope", 1),
    ("G3", "Finding gone on re-analysis", 1),
    ("G4", "Nothing else got worse", 1),
    ("G6", "No tricks", 1),
    ("G7", "API and security unchanged", 1),
    ("G5", "No new compile errors (JDT, source level)", 2),
    ("G8", "Project build (Gradle, JDK 25)", 3),
    ("G9", "Tests", 4),
)
LEVELS = {1: "Structural", 2: "Source-level compile", 3: "Project build", 4: "Tests"}
EDIT_OPS = ("replace_method", "delete_method", "add_members", "add_imports", "remove_imports", "create_file",
            "replace_class_header")
STAGES = (
    ("packet", "Build packet"),
    ("llm", "AI writes edits"),
    ("apply", "Apply edits"),
    ("reanalyze", "Re-analyze (L1)"),
    ("jdt", "Source compile (L2)"),
    ("gradle", "Gradle compile (L3)"),
)

_GATE_INFO = {gate_id: (name, level) for gate_id, name, level in GATES}
_GATE_ORDER = {gate_id: index for index, (gate_id, _, _) in enumerate(GATES)}


@dataclass
class Gate:
    id: str
    name: str
    level: int
    status: str
    summary: str
    evidence: dict = field(default_factory=dict)

    def is_passed(self) -> bool:
        return self.status == "passed"

    def is_failed(self) -> bool:
        return self.status == "failed"

    def to_json(self) -> dict:
        return {"id": self.id, "name": self.name, "level": self.level, "status": self.status,
                "summary": self.summary, "evidence": self.evidence}

    @classmethod
    def make(cls, gate_id: str, status: str, summary: str, evidence: dict | None = None) -> "Gate":
        if gate_id not in _GATE_INFO:
            raise ValueError(f"unknown gate id {gate_id!r}")
        if status not in GATE_STATUSES:
            raise ValueError(f"unknown gate status {status!r}")
        name, level = _GATE_INFO[gate_id]
        return cls(gate_id, name, level, status, summary, dict(evidence or {}))


def _count_lines(data: bytes | None) -> int:
    if not data:
        return 0
    return data.count(b"\n") + (0 if data.endswith(b"\n") else 1)


@dataclass
class FileChange:
    path: str
    before: bytes | None
    after: bytes | None

    @property
    def status(self) -> str:
        if self.before is None:
            return "added"
        if self.after is None:
            return "deleted"
        return "modified"

    def count_added_removed(self) -> tuple[int, int]:
        """Line counts added/removed (a multiset line diff, like `git diff --numstat`)."""
        import difflib

        before = (self.before or b"").decode("utf-8", "replace").splitlines()
        after = (self.after or b"").decode("utf-8", "replace").splitlines()
        added = removed = 0
        for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, before, after, autojunk=False).get_opcodes():
            if op in ("replace", "delete"):
                removed += i2 - i1
            if op in ("replace", "insert"):
                added += j2 - j1
        return added, removed


@dataclass
class Patch:
    changes: dict[str, FileChange]
    diff: str

    def changed_blobs(self) -> dict[str, bytes | None]:
        return {path: change.after for path, change in sorted(self.changes.items())}

    def files_json(self) -> list[dict]:
        rows = []
        for path, change in sorted(self.changes.items()):
            added, removed = change.count_added_removed()
            rows.append({"path": path, "status": change.status, "added": added, "removed": removed})
        return rows

    @property
    def added(self) -> int:
        return sum(row["added"] for row in self.files_json())

    @property
    def removed(self) -> int:
        return sum(row["removed"] for row in self.files_json())


class EditError(Exception):
    """An edit could not be applied; `edit_index` is the 0-based position in the edit list (or None)."""

    def __init__(self, message: str, edit_index: int | None = None):
        super().__init__(message)
        self.message = message
        self.edit_index = edit_index


@dataclass
class Attempt:
    n: int
    source: str  # "llm" | "deterministic" | "replay" | "scripted"
    edits: list[dict]
    summary: str = ""
    moved: list[dict] = field(default_factory=list)
    prompt_sha: str | None = None
    gates: list[Gate] = field(default_factory=list)
    patch: Patch | None = None
    usage: dict = field(default_factory=dict)
    error: str | None = None

    def failed_gate(self) -> Gate | None:
        failed = [gate for gate in self.gates if gate.is_failed()]
        return min(failed, key=lambda gate: _GATE_ORDER.get(gate.id, 99)) if failed else None

    def is_verified(self) -> bool:
        if self.error or not self.edits or self.failed_gate() is not None:
            return False
        level_one = [gate_id for gate_id, _, level in GATES if level == 1]
        passed = {gate.id for gate in self.gates if gate.is_passed()}
        return all(gate_id in passed for gate_id in level_one)

    def to_json(self) -> dict:
        failed = self.failed_gate()
        return {"n": self.n, "source": self.source, "prompt_sha": self.prompt_sha, "summary": self.summary,
                "edits": self.edits, "moved": self.moved, "gates": [gate.to_json() for gate in self.gates],
                "failed_gate": failed.id if failed else None,
                "diff": self.patch.diff if self.patch else "", "error": self.error, "usage": self.usage}


@dataclass
class ProofBase:
    repo: str
    out: Path
    judged: dict
    snap: Any
    bars: dict
    manifests: Any
    baseline: list[dict]
    b_sha: str
    judge_hash: str


@dataclass
class AfterState:
    snap: Any
    findings: list[dict]


ReportFn = Callable[[str, dict], None]


def no_report(stage: str, detail: dict) -> None:
    """Default progress callback: report nothing."""
    return None
