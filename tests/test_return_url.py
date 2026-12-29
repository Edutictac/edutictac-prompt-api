"""Durant la mudança hi ha dos adreces de l'aplicació: cada persona torna a la seua."""
import importlib

import pytest
from fastapi.testclient import TestClient

OLD = "https://pages.edutictac.es/Edutictac/edutictac-prompt/"
NEW = "https://prompts.edutictac.es/"


@pytest.fixture()
def loaded(tmp_path, monkeypatch):
    monkeypatch.setenv("PROMPT_DB_PATH", str(tmp_path / "prompts.sqlite3"))
    monkeypatch.setenv("PROMPT_APP_URL", OLD)
    monkeypatch.setenv("PROMPT_CORS_ORIGINS", "https://pages.edutictac.es,https://prompts.edutictac.es")
    import app.main as main
    importlib.reload(main)
    return main, TestClient(main.app)


@pytest.mark.parametrize("url", [OLD + "#library", NEW, NEW + "#template/lesson"])
def test_returns_to_allowed_addresses(loaded, url):
    assert loaded[0].safe_return_url(url) == url


@pytest.mark.parametrize("url", [
    "", "https://example.com/", "http://prompts.edutictac.es/", "https://prompts.edutictac.es.example.com/",
    "https://prompts.edutictac.es@example.com/", "//example.com/", "javascript:alert(1)", "https://prompts.edutictac.es:8443/",
])
def test_rejects_other_addresses(loaded, url):
    assert loaded[0].safe_return_url(url) == loaded[0].APP_URL


def test_logout_returns_to_the_address_it_came_from(loaded):
    client = loaded[1]
    assert client.get("/api/auth/logout", params={"next": NEW}, follow_redirects=False).headers["location"] == NEW
    assert client.get("/api/auth/logout", params={"next": "https://example.com"}, follow_redirects=False).headers["location"] == loaded[0].APP_URL
    assert client.get("/api/auth/logout", follow_redirects=False).headers["location"] == loaded[0].APP_URL
