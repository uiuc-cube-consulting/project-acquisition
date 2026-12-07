import pytest


@pytest.fixture(autouse=True)
def _no_real_gemini(monkeypatch):
    """Tests never call the real model, even if a developer has a key exported
    (or a local .env loaded it). A test that needs the key sets a fake one."""
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
