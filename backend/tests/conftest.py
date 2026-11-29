"""No test may reach a real LLM: blank every key, so neither the shell nor a stray `.env` (load_dotenv never overrides
a variable that is already set) can switch calls on. Tests that need a key set a fake one themselves.
No test runs the external tools installed on the developer machine either (precision 'auto' could pick them up)."""
import pytest

LLM_KEYS = ("CHECK24_LLM_API_KEY", "LLM_API_KEY", "ANTHROPIC_API_KEY", "REPOJUDGE_LLM_KEY")


@pytest.fixture(autouse=True)
def _no_real_llm_keys(monkeypatch):
    for k in LLM_KEYS:
        monkeypatch.setenv(k, "")


@pytest.fixture(autouse=True)
def _no_installed_external_tools(tmp_path_factory, monkeypatch):
    monkeypatch.setenv("REPOJUDGE_TOOLS_DIR", str(tmp_path_factory.mktemp("no-tools")))
