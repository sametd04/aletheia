"""Live "Generate patch" control (frontend/js/judge/fix_proof_live.js), in node with a fake DOM and a stubbed fetch
(frontend/tests/fake_dom_fix_proof_live.js): on file:// only a muted hint and no request; on 127.0.0.1 with Fix Proof on
the button posts the finding, the job is polled through its stages and the new proof replaces the panel's sections
(or, without fix_proof.js, a minimal verdict + diff link + fixproof:updated event); server refusals are shown plainly."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from repojudge.report.render import frontend_dir

HARNESS = Path(__file__).resolve().parents[3] / "frontend" / "tests" / "fake_dom_fix_proof_live.js"   # Python may not live in frontend/
LIVE_JS = "js/judge/fix_proof_live.js"
FILES = ["js/tokens.js", "js/app.js", LIVE_JS]
pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


def run(scenario):
    res = subprocess.run(["node", str(HARNESS), scenario, *[str(frontend_dir() / f) for f in FILES]],
                         capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr[-1500:]
    return json.loads(res.stdout)


def test_file_page_shows_only_the_hint_and_asks_no_server():
    out = run("file")
    assert out["button"] is None and out["calls"] == [] and out["errors"] == []
    assert out["slotText"] == "Live patches: repojudge serve <repo> --out <dir> --fix-proof"
    assert out["isLiveBefore"] is False


def test_server_page_posts_polls_stages_and_shows_the_verdict():
    out = run("server")
    assert out["errors"] == [] and out["button"] == "Generate patch" and out["isLiveAfter"] is True
    assert "claude-sonnet-5-5" in out["slotText"] and "$0.00 of $2.00 used" in out["slotText"]
    post = [c for c in out["calls"] if c["method"] == "POST"]
    assert post == [{"url": "/api/fix-proof", "method": "POST", "body": {"finding": "file:0dc58104"}, "ct": "application/json"}]
    assert [c["url"] for c in out["calls"]].count("/api/health") == 2              # once at mount, once to refresh $ spent
    assert out["disabledWhileRunning"] is True and out["polls"] == 2
    assert out["stageClasses"][:2] == ["xl-step is-done", "xl-step is-running"]
    assert "AI writes edits…" in out["progressText"] and out["detail"] == "attempt 2 after G5"
    assert "VERIFIED · structural + source-level compile. Tests not run." in out["finalText"]
    assert "2 files · +72 −72 lines" in out["finalText"] and "Done in 31.5 s · attempt 2 · 2 AI calls · $0.071" in out["finalText"]
    assert out["diffHref"] == "fix_proof/file_0dc58104/patch.diff"
    assert out["buttonAfter"] == "Generate again" and out["disabledAfter"] is False
    assert out["events"] == ["file:0dc58104"] and out["remembered"] and "OLD proof" in out["bodyText"]


def test_new_proof_replaces_the_panel_sections_when_fix_proof_js_is_there():
    out = run("sections")
    assert out["errors"] == [] and "OLD proof" not in out["bodyText"]
    assert "NEW VERIFIED · structural + source-level compile" in out["bodyText"]
    assert out["summaryText"] == "Fix Proof · verified" and "is-muted" not in out["detailsClass"]
    assert out["events"] == ["file:0dc58104"]


def test_server_without_fix_proof_asks_for_the_flag():
    out = run("disabled")
    assert out["button"] is None and out["isLiveAfter"] is False
    assert "Live patches: restart with repojudge serve … --fix-proof" in out["slotText"]


def test_a_refused_finding_shows_the_reason_and_frees_the_button():
    out = run("refused")
    assert "a package cycle has no single-file fix" in out["finalText"] and out["polls"] == 0
    assert out["disabledAfter"] is False and out["buttonAfter"] == "Generate patch"


def test_a_not_eligible_card_gets_no_button_only_the_reason_and_the_cards_that_can():
    out = run("ineligible")
    assert out["errors"] == [] and out["button"] is None and [c["method"] for c in out["calls"]] == ["GET"]
    assert "Not eligible: the class is too large for one patch." in out["slotText"]
    assert "Patches are generated for: #2 TeamResource.java, #7 UserService.java" in out["slotText"]
    assert out["summaryText"] == "Fix Proof · not eligible" and "OLD proof" not in out["bodyText"]


def test_no_inner_html_and_only_el_or_text_content():
    src = (frontend_dir() / LIVE_JS).read_text()
    assert not re.search(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write", src)
