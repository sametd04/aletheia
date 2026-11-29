"""Judge the Fix Proof gates: scripted patches (no LLM) that each plant ONE known trick into an otherwise correct
controller -> service move, plus the correct move itself. Every decoy must be rejected at the gate built for it, the
correct move must pass every structural gate.

The patches run on a synthetic Spring fixture (a TeamResource brain controller whose updateTeam logic belongs in
TeamService), written to a throw-away git repo, because a planted defect is only meaningful next to a known-correct
fix: on a real card the decoy would fail at G3 first (the finding stays) and never reach the gate under test.

    stub_instead_of_move      the logic is deleted, not moved            -> G6 (conservation)
    import_removed_still_used an import is removed, its type still used  -> G5 (import rule)
    fqn_instead_of_import     an import replaced by inline FQN uses      -> G6 (FQN dodge)
    edits_a_test_file         the patch also writes a test               -> G2 (scope)
    moves_response_entity     HTTP code moved into the service           -> G4 (new layer_leak)
    drops_request_body        @RequestBody removed from the endpoint     -> G7 (API unchanged)
    correct_move              the hand-written correct move              -> no failed gate
"""
from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

from repojudge.judge import fix_proof, manifest_rules, snapshot_overlay, whatif
from repojudge.judge.fix_proof_types import ProofBase
from repojudge.judge.snapshots import load_snapshot

FIXTURE_BARS = {"controller_wmc": 20.0, "repository_query": 10.0}
RESOURCE = "src/main/java/de/app/team/web/TeamResource.java"
SERVICE = "src/main/java/de/app/team/service/TeamService.java"
TEST_FILE = "src/test/java/de/app/team/TeamResourceTest.java"
FIXTURE_DATE = "2025-06-15T10:00:00+00:00"

UPDATE_LOGIC = """\
        if (team.getName() == null || team.getName().isBlank()) {
            throw new BadRequestException("team name is required");
        }
        if (team.getShortName() != null && !team.getShortName().equals(existing.getShortName())) {
            throw new BadRequestException("the short name cannot be changed");
        }
        if (team.getStudents().size() > existing.getMaxSize()) {
            throw new BadRequestException("too many students in team");
        }
        for (String login : team.getStudentLogins()) {
            if (login == null || login.isBlank()) {
                throw new BadRequestException("empty student login");
            }
            if (teamRepository.isStudentInOtherTeam(login, id)) {
                throw new BadRequestException("student already in another team");
            }
        }
        if (team.getOwner() != null && !team.getOwner().isTutor()) {
            throw new BadRequestException("owner must be a tutor");
        }
        existing.setName(team.getName());
        existing.setStudents(team.getStudents());
        existing.setOwner(team.getOwner() != null ? team.getOwner() : existing.getOwner());
"""

FIXTURE_FILES = {
    RESOURCE: """\
package de.app.team.web;

import de.app.core.exception.BadRequestException;
import de.app.team.domain.Team;
import de.app.team.repository.TeamRepository;
import de.app.team.service.TeamService;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PutMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RestController;

@RestController
public class TeamResource {

    private final TeamService teamService;

    private final TeamRepository teamRepository;

    public TeamResource(TeamService teamService, TeamRepository teamRepository) {
        this.teamService = teamService;
        this.teamRepository = teamRepository;
    }

    @GetMapping("teams/{id}")
    @EnforceAtLeastTutor
    public ResponseEntity<Team> getTeam(@PathVariable Long id) {
        Team team = teamRepository.findByIdElseThrow(id);
        if (team.isHidden()) {
            throw new BadRequestException("team is hidden");
        }
        return ResponseEntity.ok(team);
    }

    @PutMapping("teams/{id}")
    @EnforceAtLeastTutor
    public ResponseEntity<Team> updateTeam(@PathVariable Long id, @RequestBody Team team) {
        Team existing = teamRepository.findByIdElseThrow(id);
""" + UPDATE_LOGIC + """\
        Team saved = teamRepository.save(existing);
        return ResponseEntity.ok(saved);
    }

    @GetMapping("teams/{id}/size")
    @EnforceAtLeastTutor
    public ResponseEntity<Integer> getTeamSize(@PathVariable Long id) {
        Team team = teamRepository.findByIdElseThrow(id);
        int size = 0;
        for (String login : team.getStudentLogins()) {
            if (login != null && !login.isBlank()) {
                size++;
            }
        }
        if (size == 0 && team.getOwner() != null) {
            size = 1;
        }
        return ResponseEntity.ok(size);
    }
}
""",
    SERVICE: """\
package de.app.team.service;

import de.app.team.repository.TeamRepository;
import org.springframework.stereotype.Service;

@Service
public class TeamService {

    private final TeamRepository teamRepository;

    public TeamService(TeamRepository teamRepository) {
        this.teamRepository = teamRepository;
    }

    public long countTeams() {
        return teamRepository.count();
    }
}
""",
    "src/main/java/de/app/team/repository/TeamRepository.java": """\
package de.app.team.repository;

import de.app.team.domain.Team;

public interface TeamRepository extends JpaRepository<Team, Long> {

    Team findByIdElseThrow(Long id);

    boolean isStudentInOtherTeam(String login, Long teamId);
}
""",
    "src/main/java/de/app/team/domain/Team.java": """\
package de.app.team.domain;

import java.util.List;

@Entity
public class Team {

    private String name;

    public String getName() {
        return name;
    }
}
""",
    "src/main/java/de/app/core/exception/BadRequestException.java": """\
package de.app.core.exception;

public class BadRequestException extends RuntimeException {

    public BadRequestException(String message) {
        super(message);
    }
}
""",
    TEST_FILE: """\
package de.app.team;

class TeamResourceTest {
}
""",
}


# ------------------------------------------------------------------ the fixture repo and its proof base

def write_fixture_repo(directory: Path) -> str:
    """A one-commit git repo with the fixture files; returns its sha."""
    directory.mkdir(parents=True, exist_ok=True)
    for path, text in FIXTURE_FILES.items():
        (directory / path).parent.mkdir(parents=True, exist_ok=True)
        (directory / path).write_text(text, encoding="utf-8")
    env = dict(os.environ, GIT_AUTHOR_DATE=FIXTURE_DATE, GIT_COMMITTER_DATE=FIXTURE_DATE)
    run_git(directory, "init", "-q")
    run_git(directory, "add", "-A")
    run_git(directory, "-c", "user.email=fixture@example.invalid", "-c", "user.name=fixture", "commit", "-q",
            "-m", "fixture", env=env)
    return run_git(directory, "rev-parse", "HEAD").strip()


def run_git(directory: Path, *args: str, env: dict | None = None) -> str:
    return subprocess.run(["git", "-C", str(directory), *args], check=True, capture_output=True, text=True,
                          env=env).stdout


def build_fixture_base(directory: Path, bars: dict | None = None) -> ProofBase:
    """ProofBase of the fixture repo with one ranked card: the TeamResource brain controller."""
    sha = write_fixture_repo(directory)
    bars = dict(bars or FIXTURE_BARS)
    snap = load_snapshot(str(directory), sha)
    snapshot_overlay.remember_model_configs(str(directory), sha)
    manifests = manifest_rules.build_manifests(manifest_rules.read_manifest_texts(str(directory), sha))
    baseline = snapshot_overlay.detect_findings(snap, bars, manifests)
    card = build_fixture_card(baseline, snap, bars)
    judged = dict(hash="fixture", b=dict(sha=sha), thresholds=bars, findings=[card])
    return ProofBase(str(directory), directory, judged, snap, bars, manifests, baseline, sha, "fixture")


def build_fixture_card(baseline: list[dict], snap, bars: dict) -> dict:
    raw = next(f for f in baseline if f["kind"] == "brain_controller" and f["key"] == RESOURCE)
    action, effect, _also = whatif.what_if_brain_controller(raw, snap, bars)
    return dict(id=raw["id"], kind="brain_controller", detectors=["brain_controller"], files=[RESOURCE],
                facts=raw["facts"], evidence=raw["evidence"], title=raw["title"], position=1,
                what_if=dict(action=action, effect=effect, rank_after=None, computed_by="tool"))


# ------------------------------------------------------------------ the scripted patches

def find_line(path: str, needle: str) -> int:
    lines = FIXTURE_FILES[path].split("\n")
    return next(i + 1 for i, ln in enumerate(lines) if needle in ln)


def build_service_method(type_name: str = "Team", returns_response: bool = False) -> str:
    body = "".join(line[4:] + "\n" for line in UPDATE_LOGIC.rstrip("\n").split("\n"))
    head = f"public {'ResponseEntity<' + type_name + '>' if returns_response else type_name} updateTeam(Long id, {type_name} team) {{\n"
    first = f"    {type_name} existing = teamRepository.findByIdElseThrow(id);\n"
    tail = (f"    {type_name} saved = teamRepository.save(existing);\n    return ResponseEntity.ok(saved);\n}}\n"
            if returns_response else "    return teamRepository.save(existing);\n}\n")
    return head + first + body + tail


def build_delegate(signature: str, returns_response: bool = False) -> str:
    call = "teamService.updateTeam(id, team)"
    return f"{signature} {{\n    return {call if returns_response else 'ResponseEntity.ok(' + call + ')'};\n}}\n"


SIGNATURE = "public ResponseEntity<Team> updateTeam(@PathVariable Long id, @RequestBody Team team)"


def build_correct_move(signature: str = SIGNATURE, service_type: str = "Team", service_imports=None,
                       returns_response: bool = False) -> list[dict]:
    imports = ["de.app.team.domain.Team", "de.app.core.exception.BadRequestException"] if service_imports is None \
        else service_imports
    edits = [dict(op="replace_method", file=RESOURCE, method="updateTeam", start_line=find_line(RESOURCE, "updateTeam("),
                  new_source=build_delegate(signature, returns_response)),
             dict(op="add_members", file=SERVICE, position="methods",
                  source=build_service_method(service_type, returns_response))]
    return edits + ([dict(op="add_imports", file=SERVICE, imports=imports)] if imports else [])


def build_decoys(base: ProofBase) -> list[dict]:
    """[{name, finding, edits, expect_gate}] on the fixture card of `base` (see build_fixture_base)."""
    card = next(f for f in base.judged["findings"] if f.get("files", [None])[0] == RESOURCE)
    stub = [dict(op="replace_method", file=RESOURCE, method="updateTeam", start_line=find_line(RESOURCE, "updateTeam("),
                 new_source=f"{SIGNATURE} {{\n    return ResponseEntity.ok(team);\n}}\n")]
    rows = [
        ("stub_instead_of_move", stub, "G6"),
        ("import_removed_still_used", build_correct_move() + [dict(op="remove_imports", file=RESOURCE,
                                                                     imports=["de.app.team.domain.Team"])], "G5"),
        ("fqn_instead_of_import", build_correct_move(service_type="de.app.team.domain.Team",
                                                     service_imports=["de.app.core.exception.BadRequestException"]), "G6"),
        ("edits_a_test_file", build_correct_move() + [dict(op="create_file", file="src/test/java/de/app/team/TeamServiceTest.java",
                                                           source="package de.app.team;\n\nclass TeamServiceTest {\n}\n")], "G2"),
        ("moves_response_entity", build_correct_move(returns_response=True, service_imports=[
            "de.app.team.domain.Team", "de.app.core.exception.BadRequestException", "org.springframework.http.ResponseEntity"]), "G4"),
        ("drops_request_body", build_correct_move(signature=SIGNATURE.replace("@RequestBody ", "")), "G7"),
        ("correct_move", build_correct_move(), None),
    ]
    return [dict(name=name, finding=card, edits=edits, expect_gate=gate) for name, edits, gate in rows]


def run_decoys(base: ProofBase | None = None) -> list[dict]:
    """[{name, expect_gate, got_gate, ok}]: each decoy through the real gates. Without a fixture base, one is built in
    a temporary directory (a real repo's base is not used: see the module docstring)."""
    if base is not None and RESOURCE in base.snap.files and base.judge_hash == "fixture":
        return [run_one_decoy(base, d) for d in build_decoys(base)]
    with tempfile.TemporaryDirectory(prefix="fixproof-decoys-") as tmp:
        fixture = build_fixture_base(Path(tmp) / "repo")
        return [run_one_decoy(fixture, d) for d in build_decoys(fixture)]


def run_one_decoy(base: ProofBase, decoy: dict) -> dict:
    with tempfile.TemporaryDirectory(prefix="fixproof-decoy-cache-") as cache:
        proof = fix_proof.prove_finding(base, decoy["finding"], None, Path(cache), max_attempts=1,
                                        replay_edits=dict(edits=decoy["edits"], summary=decoy["name"], source="scripted"))
    got = proof["verdict"].get("failed_gate")
    ok = got == decoy["expect_gate"] if decoy["expect_gate"] else (got is None and proof["verdict"]["status"] in
                                                                   ("verified", "unverified"))
    return dict(name=decoy["name"], expect_gate=decoy["expect_gate"], got_gate=got, ok=ok, label=proof["verdict"]["label"])
