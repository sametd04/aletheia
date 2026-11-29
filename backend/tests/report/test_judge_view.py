"""Judge home: build-time module map / tour / cited snippets, and the generated index.html (payload + valid inline JS)."""
import json
import re
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from repojudge.report.judge_view import MAX_SNIPPETS, OTHER, SNIPPET_LINES, build_judge_view
from repojudge.core.parse import SourceFile
from repojudge.report.render import write_all
from repojudge.core.rules import ModuleRule, RuleSet
from tests.report.test_report import fake, payload_of

RULE_TEST = "src/test/java/de/x/m0/ArchTest.java"


def fake_snapshot(n_mods=12):
    files, declared, blobs = {}, {}, {}
    for i in range(n_mods):
        for k in range(2):
            p = f"src/main/java/de/x/m{i}/service/S{i}_{k}.java"
            files[p] = SourceFile(path=p, lang="java", loc=100 * (i + 1) + k, package=f"de.x.m{i}.service")
            declared[p] = f"server/m{i}"
            blobs[p] = (f"package de.x.m{i}.service;\n\nimport de.x.m0.service.S0_0;\n\npublic class S{i}_{k} {{\n"
                        + "  int x;\n" * 80 + "}\n").encode()
    blobs[RULE_TEST] = b"class ArchTest {\n  String getModulePackage() { return ROOT + \".m0\"; }\n  // rule\n}\n"
    edges = {(f"src/main/java/de/x/m{i}/service/S{i}_0.java", "src/main/java/de/x/m0/service/S0_0.java"): [3] for i in range(1, n_mods)}
    rules = RuleSet(source="declared", modules=[ModuleRule(package="de.x.m0", allowed=["api"], ignored=[], file=RULE_TEST, line=2)])
    snap = SimpleNamespace(files=files, declared=declared, roles={p: "prod" for p in files}, rules=rules, blobs=blobs,
                           model=SimpleNamespace(edge_lines=edges, files=files))
    snap.prod = lambda: sorted(files)
    return snap


def fake_judge():
    def finding(i, mod):
        return dict(id=f"f{i}", title=f"Finding {i}", module=mod, verdict="FIX", principle="P", paper="X", n_witnesses=2,
                    witnesses={}, rank={}, position=i + 1, genealogy="born", dev_severity=3,
                    evidence=[dict(file=f"src/main/java/de/x/m{11 - i}/service/S{11 - i}_0.java", start=1, end=60, why="w")])
    findings = [finding(i, f"server/m{11 - i}") for i in range(6)]  # top-3 sit in the smallest modules
    appeal = dict(id="a1", title="Rejected one", reason="only in comments", module="server/m3", n_witnesses=1, dev_severity=2,
                  evidence=[dict(file="src/main/java/de/x/m3/service/S3_0.java", start=3, end=3, why="w")])
    guard = dict(title="Boundary locked: m0", module="de.x.m0", facts=dict(test=RULE_TEST, line=2, date="2025-03-01", pr=1, allowed=["api"], exceptions=0))
    return dict(repo="toy", verdict="toy from a (2025-01-01) to b (2026-01-01): fine", hash="h",
                funnel=dict(candidates=9, survived=6, suppressed=1, fix=6, decision=0), top=[f["id"] for f in findings[:5]],
                findings=findings, appeals=[appeal], decisions=dict(guards_added=[guard]),
                change=dict(matrix=dict(added=[["server/m1", "server/m0", 1]])), llm_usage={})


def test_view_map_tour_and_snippets_are_capped_and_deterministic():
    r, snap = fake_judge(), fake_snapshot()
    v = build_judge_view(r, snap)
    assert json.dumps(v, sort_keys=True) == json.dumps(build_judge_view(r, fake_snapshot()), sort_keys=True)
    groups = {g["id"] for g in v["map"]["groups"]}
    assert 5 <= len(groups) <= 9 and OTHER in groups
    assert {"m11", "m10", "m9", "m0"} <= groups  # pinned top-3 and the most depended-on module get their own box
    assert v["map"]["hub"] == "m0" and [p["group"] for p in v["map"]["pins"]] == ["m11", "m10", "m9"]
    assert v["map"]["links"]["breaking"] > 0 and all(x["violation"] for x in v["map"]["links"]["shown"])  # m* -> m0 internals
    assert [s["kind"] for s in v["tour"]] == ["largest", "hub", "finding", "decision", "appeal"]
    assert all(s["evidence"] and s["evidence"]["file"] for s in v["tour"])
    assert len(v["code"]) <= MAX_SNIPPETS
    assert all(len(c["t"].split("\n")) <= SNIPPET_LINES for c in v["code"].values())
    tour_keys = {f'{s["evidence"]["file"]}:{s["evidence"]["start"]}:{s["evidence"]["end"]}' for s in v["tour"]}
    assert tour_keys <= set(v["code"])  # every tour step opens in the in-app code panel


def test_view_empty_judge_does_not_crash():
    v = build_judge_view(dict(repo="t", verdict="v"), fake_snapshot(3))
    assert [s["evidence"] is None for s in v["tour"]] == [False, False, True, True, True]
    assert v["map"]["pins"] == [] and v["code"]


def inline_scripts_pass_node_check(html: str, tmp_path) -> int:
    scripts = re.findall(r"<script>(.*?)</script>", html, re.S)
    for i, s in enumerate(scripts):
        p = tmp_path / f"inline{i}.js"
        p.write_text(s)
        res = subprocess.run(["node", "--check", str(p)], capture_output=True, text=True)
        assert res.returncode == 0, res.stderr[:400]
    return len(scripts)


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
@pytest.mark.parametrize("with_view", [True, False])
def test_index_html_embeds_judge_payload_and_inline_js_is_valid(tmp_path, with_view):
    result, model, blobs = fake()
    judge = fake_judge()
    if with_view:
        judge["view"] = build_judge_view(judge, fake_snapshot())
    else:  # old/partial judge.json: no view, no sections -> the page must still build
        judge = dict(verdict=judge["verdict"], hash="h")
    write_all(tmp_path, "toy", result, model, {}, None, blobs=blobs, judge=judge)
    html = (tmp_path / "index.html").read_text()
    d = payload_of(html)
    assert d["judge"]["verdict"] == judge["verdict"]
    assert ("view" in d["judge"]) == with_view
    if with_view:
        assert len(d["judge"]["view"]["tour"]) == 5 and d["judge"]["view"]["map"]["groups"]
    assert inline_scripts_pass_node_check(html, tmp_path) == 2
