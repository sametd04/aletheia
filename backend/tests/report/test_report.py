"""Report/HTML tests on fake data (no git needed): payload embedding, escaping, optional scores/drift."""
import json
import re
from types import SimpleNamespace

import networkx as nx

from repojudge.core.parse import Function, SourceFile
from repojudge.report.render import build_payload, classify, layered_positions, link, render_html, short_labels, write_all

FILES = {
    "src/main/java/a/core/Core.java": ("java", 120),
    "src/main/java/a/exercise/Ex.java": ("java", 300),
    "src/main/webapp/app/exercise/ex.ts": ("typescript", 200),
    "src/main/webapp/app/shared/util.ts": ("typescript", 50),
    "src/test/java/a/exercise/ExTest.java": ("java", 90),
    "javascript:alert(1)/x.py": ("python", 10),
}


def fake(n_findings=40, scores=None):
    files = {p: SourceFile(path=p, lang=l, loc=loc, functions=[Function("f", 1, 5, 3, 5)]) for p, (l, loc) in FILES.items()}
    module_of = {p: p.rsplit("/", 1)[0] for p in files}
    mg = nx.DiGraph()
    for p, m in module_of.items():
        mg.add_node(m, loc=files[p].loc, n_files=1)
    mods = sorted(mg.nodes)
    for a, b, w in [(mods[1], mods[0], 5), (mods[0], mods[1], 2), (mods[3], mods[4], 7), (mods[5], mods[1], 3)]:
        mg.add_edge(a, b, weight=w)
    model = SimpleNamespace(files=files, module_of=module_of, module_graph=mg)
    paths = sorted(files)
    findings = []
    for i in range(n_findings):
        p = paths[i % len(paths)]
        findings.append(dict(id=f"k:{i:04d}", kind=["hub_file", "complex_function", "cycle"][i % 3],
                             title=f"Finding </script><b>{i}</b> in {p}", severity=0.9, score=round(0.9 - i / 1000, 4),
                             modules=[module_of[p]], facts={"x": i, "modules": [module_of[p]]},
                             evidence=[dict(file=p, start=1, end=3, why="w")]))
    findings[0]["rank_reason"] = "top because hub with 1054 dependents"
    metrics = dict(head="a" * 40, n_files=len(files), loc=770, n_functions=6, n_modules=len(mods), module_depth=0, n_commits=3,
                   imports_resolved_internal=4, imports_unresolved=2, internal_import_share=0.667, internal_import_edges=4,
                   modules={m: dict(loc=mg.nodes[m]["loc"], n_files=1, fan_in=mg.in_degree(m), fan_out=mg.out_degree(m),
                                    instability=0.5, commits=1) for m in mods})
    result = dict(findings=findings, metrics=metrics)
    if scores:
        result["scores"] = scores
    blobs = {p: ("line\n" * 10).encode() for p in files}
    return result, model, blobs


def payload_of(html: str) -> dict:
    m = re.search(r"const D = (\{.*?\});\n", html, re.S)
    assert m, "payload not embedded"
    return json.loads(m.group(1))


def fake_drift(mods):
    return {"repo": "t", "ai_marker": "2025-03-01", "module_names": mods, "snapshots": [
        {"date": d, "sha": "b" * 40, "loc": 100 * (k + 1), "n_files": 3 + k,
         "modules": {m: {"loc": 1, "n_files": 1, "fan_in": 0, "fan_out": 0} for m in mods[: 3 + k]},
         "edges": [[mods[0], mods[1], 2 + k]] + ([[mods[2], mods[0], 1]] if k else []), "cycles": [[mods[0], mods[1]]] if k else [],
         "top_hotspots": [{"file": "x.java", "score": 0.5}], "scores": None}
        for k, d in enumerate(["2024-06-01", "2025-06-01"])],
        "changes": [{"from": "2024-06-01", "to": "2025-06-01", "new_modules": [mods[3]], "removed_modules": [],
                     "new_edges": [[mods[2], mods[0]]], "removed_edges": [], "new_cycles": [[mods[0], mods[1]]],
                     "emerging_hotspots": [{"file": "x.java", "score": 0.4}], "summary": "one new module"}]}


def test_html_embeds_payload_without_scores_or_drift(tmp_path):
    result, model, blobs = fake()
    write_all(tmp_path, "toy", result, model, {}, None, blobs=blobs)
    html = (tmp_path / "index.html").read_text()
    assert "/*DATA*/" not in html and "/*APP*/" not in html and "/*CSS*/" not in html
    assert "</script><b>" not in html  # repo strings cannot close the script tag
    d = payload_of(html)
    assert d["scores"] is None and "drift" not in d
    assert len(d["findings"]) == 40 and d["findings"][0]["rank_reason"].startswith("top because")
    assert "rank_reason_derived" in d["findings"][1]
    assert set(d["positions"]) == set(d["modules"])
    assert d["code"]  # code panel content from blobs


def test_no_raw_repo_path_as_href(tmp_path):
    result, model, blobs = fake()
    write_all(tmp_path, "toy", result, model, {}, None, blobs=blobs)
    assert all(e["url"] is None for f in result["findings"] for e in f["evidence"])
    assert link("https://github.com/o/r/blob/" + "a" * 40, dict(file="a b/c.py", start=1, end=2)).startswith("https://github.com/")
    md = (tmp_path / "report.md").read_text()
    assert "](javascript:" not in md and "](None)" not in md
    html = (tmp_path / "index.html").read_text()
    assert 'href="javascript' not in html


def test_scores_and_drift_render(tmp_path):
    result, model, blobs = fake(scores={"overall": 70, "formula": "mean", "dimensions": {
        "modularity": {"score": 55, "formula": "100-x", "inputs": {"cycles": 1}, "finding_ids": ["k:0002"]},
        "security": {"score": None, "formula": "n/a", "inputs": {}, "finding_ids": []}}})
    mods = sorted(model.module_graph.nodes)
    (tmp_path / "drift.json").write_text(json.dumps(fake_drift(mods)))
    write_all(tmp_path, "toy", result, model, {}, None, blobs=blobs)
    d = payload_of((tmp_path / "index.html").read_text())
    assert d["scores"]["dimensions"]["security"]["score"] is None
    assert d["drift"]["snapshots"][1]["date"] == "2025-06-01"
    assert set(d["drift"]["layout"]["positions"]) >= set(mods[:4])
    assert "Scores: overall 70" in (tmp_path / "report.md").read_text()


def test_layers_labels_layout_deterministic():
    assert classify("src/main/java/de/x/exercise") == "backend"
    assert classify("src/main/webapp/app/exercise") == "web"
    assert classify("src/test/java/de/x/exercise") == "test"
    assert classify("src/main/webapp/app/shared-ui") == "shared"
    assert classify("docs") == "tooling" and classify("(root)") == "tooling"
    mods = ["src/main/java/x/exercise", "src/main/webapp/app/exercise", "src/test/java/x/exercise", "src/test/javascript/x/exercise"]
    tag = {mods[0]: "java", mods[1]: "web", mods[2]: "test", mods[3]: "test"}
    labels = short_labels(mods, tag)
    assert len(set(labels.values())) == 4 and labels[mods[0]] == "java:exercise"
    edges = {(mods[0], mods[1]): 3, (mods[1], mods[0]): 1}
    layer = {m: classify(m) for m in mods}
    a = layered_positions(mods, edges, layer, ["web", "backend", "test"])
    b = layered_positions(list(reversed(mods)), dict(reversed(edges.items())), layer, ["web", "backend", "test"])
    assert a[0] == b[0]


def test_html_size_bound_many_findings(tmp_path):
    result, model, blobs = fake(n_findings=3000)
    html = render_html(build_payload("toy", result, model, {}, None, None, blobs))
    assert len(html) < 5_000_000


def test_static_verdict_and_fix_first_without_js():
    from repojudge.report.render import fill_static
    p = {"findings": [{"id": "a<1", "title": "Foo.java: too complex", "effort": "M", "evidence": [{"file": "x/Foo.java"}]},
                      {"id": "b", "title": "loop", "evidence": []}], "fix_first": ["a<1", "b"], "judge": {"verdict": " Worse since A. "}}
    out = fill_static('<p data-verdict><!--STATIC_VERDICT--></p><ol id="fix"><!--STATIC_FIX--></ol>', p)
    assert '<b class="v-file">Foo.java</b>. <span class="v-said">Worse since A.</span>' in out
    assert '<li data-fid="a&lt;1"><span class="fx-n">1</span> <b class="fx-file">Foo.java</b> <span class="fx-why">too complex</span>' in out
    assert '<li data-fid="b"><span class="fx-n">2</span> <b class="fx-file">loop</b>' in out and "STATIC" not in out
