"""Team intent from build manifests (DEC-001 for repos without ArchUnit): the dependencies a package or Maven
module DECLARES are its intended architecture; imports that bypass them are divergences (reflexion model).

npm / pnpm workspaces (e.g. n8n): an import may use only workspace packages listed in the importer's package.json
  (turbo boundaries "undeclared-dependency") and may not reach into another package by a relative path
  ("leaves-package"). Entries in the repo's own `.boundaries-baseline.json` are frozen, known debt -> Appeals.
Maven (e.g. Keycloak): a module should declare every in-repo module it imports (`mvn dependency:analyze`,
  "used undeclared dependency"); transitive-only use couples it to a path its pom.xml does not promise.
Repos with fewer than two units (Artemis: one Gradle build) yield nothing, so their results are unchanged.
"""
from __future__ import annotations

import json
import re
import subprocess
import xml.etree.ElementTree as ET
from collections import defaultdict
from dataclasses import dataclass, field

BASELINE_FILE = ".boundaries-baseline.json"
NPM_DEP_FIELDS = ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies")
SKIP_DIRS = re.compile(r"(^|/)(node_modules|test|tests|__tests__|fixtures?|examples?|e2e|testsuite)/")
GUARD_PATTERNS = {"npm": re.compile(r'"(boundaries(:check)?)"\s*:'), "maven": re.compile(r"<banTransitiveDependencies|analyze-only|failOnWarning")}
RULES = {
    "leaves-package": ("a package must not reach into another package by a relative path (turbo boundaries)", 5),
    "undeclared-dependency": ("a package imports only workspace packages it declares in package.json (turbo boundaries)", 4),
    "transitive-only": ("a Maven module declares every in-repo module it imports (mvn dependency:analyze)", 3),
}


@dataclass(frozen=True)
class Unit:
    name: str
    root: str            # directory prefix with trailing "/" ("" = repo root)
    manifest: str
    deps: frozenset
    deps_line: int


@dataclass
class Manifests:
    kind: str                                   # "npm" | "maven" | "none"
    units: list[Unit] = field(default_factory=list)
    baseline: frozenset = frozenset()           # "file -> spec" entries the team froze
    guard: dict | None = None                   # where the rule is enforced: file, line, text

    def is_usable(self) -> bool:
        return self.kind != "none" and len(self.units) >= 2


def read_manifests(repo: str, sha: str) -> Manifests:
    return build_manifests(read_manifest_texts(repo, sha))


def read_manifest_texts(repo: str, sha: str) -> dict[str, str]:
    """path -> text of every manifest read_manifests uses (package.json, pom.xml, boundaries baseline) at `sha`."""
    return _read_texts(repo, sha, _list_manifest_paths(repo, sha))


def is_manifest_path(path: str) -> bool:
    """True for the paths read_manifest_texts reads (Fix Proof rebuilds Manifests when a patch touches one)."""
    return (path.endswith(("/package.json", "/pom.xml")) or path in ("package.json", "pom.xml", BASELINE_FILE)) \
        and not SKIP_DIRS.search(path)


def build_manifests(texts: dict[str, str]) -> Manifests:
    """Manifests from manifest texts (pure; read_manifests = read_manifest_texts + build_manifests)."""
    npm = _npm_units({p: t for p, t in texts.items() if p.endswith("package.json")})
    mvn = _maven_units({p: t for p, t in texts.items() if p.endswith("pom.xml")})
    kind, units = ("npm", npm) if len(npm) >= len(mvn) else ("maven", mvn)
    if len(units) < 2:
        return Manifests("none")
    return Manifests(kind, units, _read_boundaries_baseline(texts.get(BASELINE_FILE)), _find_guard(texts, kind))


def _list_manifest_paths(repo: str, sha: str) -> list[str]:
    out = subprocess.run(["git", "-C", repo, "ls-tree", "-r", "--name-only", sha], check=True, capture_output=True,
                         encoding="utf-8", errors="replace").stdout.splitlines()
    return sorted(p for p in out if is_manifest_path(p))


def _read_texts(repo: str, sha: str, paths: list[str]) -> dict[str, str]:
    if not paths:
        return {}
    proc = subprocess.run(["git", "-C", repo, "cat-file", "--batch"], input="".join(f"{sha}:{p}\n" for p in paths).encode(),
                          check=True, capture_output=True)
    data, out, pos = proc.stdout, {}, 0
    for p in paths:
        nl = data.index(b"\n", pos)
        header = data[pos:nl].split()
        if len(header) < 3 or header[1] == b"missing":
            pos = nl + 1
            continue
        size = int(header[2])
        out[p] = data[nl + 1: nl + 1 + size].decode("utf-8", "replace")
        pos = nl + 1 + size + 1
    return out


def _root_of(manifest: str) -> str:
    return manifest.rsplit("/", 1)[0] + "/" if "/" in manifest else ""


def _line_of(text: str, needle: str) -> int:
    i = text.find(needle)
    return text.count("\n", 0, i) + 1 if i >= 0 else 1


def _npm_units(texts: dict[str, str]) -> list[Unit]:
    pkgs = {}
    for path, text in texts.items():
        try:
            doc = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(doc, dict) and isinstance(doc.get("name"), str) and _root_of(path):
            pkgs[path] = doc
    names = {d["name"] for d in pkgs.values()}
    units = []
    for path, doc in sorted(pkgs.items()):
        deps = {n for fld in NPM_DEP_FIELDS for n in (doc.get(fld) or {}) if n in names}
        units.append(Unit(doc["name"], _root_of(path), path, frozenset(deps), _line_of(texts[path], '"dependencies"')))
    return units


def _strip_ns(root: ET.Element) -> None:
    for el in root.iter():
        if isinstance(el.tag, str) and "}" in el.tag:
            el.tag = el.tag.split("}", 1)[1]


def _maven_units(texts: dict[str, str]) -> list[Unit]:
    """jar modules; a module's declared deps include those inherited from its parent poms (Maven semantics)."""
    poms = {path: pom for path, pom in ((p, _parse_pom(t)) for p, t in texts.items()) if pom and _root_of(path)}
    by_aid = {pom["aid"]: pom for pom in poms.values()}
    names = {pom["aid"] for pom in poms.values() if pom["packaging"] != "pom"}
    return [Unit(pom["aid"], _root_of(path), path, frozenset(d for d in _inherited_deps(pom, by_aid) if d in names),
                 _line_of(texts[path], "<dependencies>"))
            for path, pom in sorted(poms.items()) if pom["packaging"] != "pom"]


def _parse_pom(text: str) -> dict | None:
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return None
    _strip_ns(root)
    aid = (root.findtext("artifactId") or "").strip()
    if not aid:
        return None
    return dict(aid=aid, parent=(root.findtext("./parent/artifactId") or "").strip(), packaging=(root.findtext("packaging") or "jar").strip(),
                deps={(d.findtext("artifactId") or "").strip() for d in root.findall("./dependencies/dependency")})


def _inherited_deps(pom: dict, by_aid: dict) -> set:
    deps, seen, cur = set(), set(), pom
    while cur and cur["aid"] not in seen:
        seen.add(cur["aid"])
        deps |= cur["deps"]
        cur = by_aid.get(cur["parent"])
    return deps


def _read_boundaries_baseline(text: str | None) -> frozenset:
    if not text:
        return frozenset()
    try:
        entries = json.loads(text).get("entries") or []
    except (json.JSONDecodeError, AttributeError):
        return frozenset()
    return frozenset(e.rsplit(" [", 1)[0] for e in entries if isinstance(e, str))


def _find_guard(texts: dict[str, str], kind: str) -> dict | None:
    """The place where the team enforces the rule (CI script / build plugin), cited file:line."""
    rx = GUARD_PATTERNS[kind]
    for path in sorted(texts, key=lambda p: (p.count("/"), p)):
        m = rx.search(texts[path])
        if m and path != BASELINE_FILE:
            line = texts[path].count("\n", 0, m.start()) + 1
            return dict(file=path, line=line, text=texts[path].splitlines()[line - 1].strip()[:200])
    return None


def build_unit_lookup(units: list[Unit]):
    """path -> owning unit (longest root prefix)."""
    ordered = sorted(units, key=lambda u: -len(u.root))

    def unit_of(path: str) -> Unit | None:
        return next((u for u in ordered if path.startswith(u.root)), None)
    return unit_of


def manifest_divergences(snap, man: Manifests | None) -> list[dict]:
    """One candidate per (importing unit, target unit, rule): one manifest line or one boundary decision fixes the
    whole group, so 400 per-file warnings become a few decisions. kind rule_divergence -> the team witness applies."""
    if man is None or not man.is_usable():
        return []
    unit_of = build_unit_lookup(man.units)
    groups = defaultdict(list)
    for (a, b), lines in sorted(snap.model.edge_lines.items()):
        if snap.roles.get(a) != "prod" or snap.roles.get(b) != "prod":
            continue
        ua, ub = unit_of(a), unit_of(b)
        if ua is None or ub is None or ua == ub:
            continue
        spec, line = _import_spec_at(snap.files.get(a), lines)
        rule = _broken_rule(man.kind, ua, ub, spec)
        if rule:
            groups[(ua, ub, rule)].append((a, b, line, spec))
    return [_build_candidate(snap, man, ua, ub, rule, t) for (ua, ub, rule), t in sorted(
        groups.items(), key=lambda kv: (kv[0][0].name, kv[0][1].name, kv[0][2]))]


def _import_spec_at(sf, lines) -> tuple[str, int]:
    first = min(lines)
    for raw, ln in (sf.imports if sf else []):
        if ln in lines:
            return raw, ln
    return "", first


def _broken_rule(kind: str, ua: Unit, ub: Unit, spec: str) -> str | None:
    if kind == "npm" and spec.startswith("."):
        return "leaves-package"
    if ub.name in ua.deps:
        return None
    return "undeclared-dependency" if kind == "npm" else "transitive-only"


def _build_candidate(snap, man: Manifests, ua: Unit, ub: Unit, rule: str, imports: list) -> dict:
    text, sev = RULES[rule]
    importers = sorted({a for a, _, _, _ in imports})
    first = min(imports, key=lambda t: (t[0], t[2]))
    specs = sorted({f"{a} -> {spec}" for a, _, _, spec in imports if spec})
    frozen = bool(specs) and all(s in man.baseline for s in specs)
    cite = dict(file=man.guard["file"], start=man.guard["line"], end=man.guard["line"]) if man.guard else \
        dict(file=ua.manifest, start=ua.deps_line, end=ua.deps_line)
    evidence = [dict(file=a, start=ln, end=ln, why=f"imports {ub.name} ({rule})") for a, _, ln, _ in
                sorted({(a, b, ln, sp) for a, b, ln, sp in imports})[:6]]
    evidence.append(dict(file=ua.manifest, start=ua.deps_line, end=ua.deps_line, why=f"declared dependencies of {ua.name}: {ub.name} is not listed"))
    return dict(level="architecture", kind="rule_divergence", key=f"{ua.name}|{ub.name}|{rule}", files=importers,
                module=snap.declared.get(first[0], ua.name),
                title=f"Breaks the declared dependencies: {ua.name} -> {ub.name} ({rule}, {len(importers)} file(s))",
                principle="Declared architecture (build manifests list the allowed dependencies)",
                paper="Reflexion model (Murphy, Notkin, Sullivan TSE 2001) over the repo's own build manifests", dev_severity=sev,
                facts=dict(target_module=ub.name, from_unit=ua.name, rule=f"{rule}: {text}", rule_cite=cite,
                           rule_type="declared rule (enforced in CI)" if man.guard else "declared rule (build manifest)",
                           specs=specs[:5], targets=sorted({b for _, b, _, _ in imports})[:10], import_lines=len(imports),
                           importers=len(importers), frozen=frozen, manifest=ua.manifest),
                evidence=evidence)


def annotate_declared_couplings(cands: list[dict], man: Manifests | None) -> None:
    """npm only: co-change across two packages where one DECLARES the other is not hidden coupling. Consumers import the
    package through its barrel index (`@x/api-types`), which the file-level resolver maps to index.ts, not to the DTO
    that actually changed; the package.json dependency makes the coupling explicit."""
    if man is None or man.kind != "npm" or not man.is_usable():
        return
    unit_of = build_unit_lookup(man.units)
    for f in cands:
        if f["kind"] != "modularity_violation":
            continue
        ua, ub = unit_of(f["files"][0]), unit_of(f["files"][1])
        if ua and ub and ua != ub and (ub.name in ua.deps or ua.name in ub.deps):
            user, used = (ua, ub) if ub.name in ua.deps else (ub, ua)
            f["facts"]["declared_dependency"] = dict(user=user.name, used=used.name, manifest=user.manifest)


def summarize(man_a: Manifests, man_b: Manifests) -> dict:
    """Decision facts for the report: which manifest rule applies and whether a guard / baseline appeared A -> B."""
    return dict(kind=man_b.kind, units_a=len(man_a.units), units_b=len(man_b.units), guard_a=man_a.guard, guard_b=man_b.guard,
                baseline_a=len(man_a.baseline), baseline_b=len(man_b.baseline))
