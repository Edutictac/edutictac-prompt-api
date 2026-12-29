"""La sessió és del navegador: cap petició preparada per a un compte pot afectar un altre."""
import importlib
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

ORIGIN = "https://pages.edutictac.es"
PROMPT = {"id": "p-1", "title": "Títol", "prompt": "Text", "tags": [], "updatedAt": "2026-12-29T10:00:00+00:00"}


@pytest.fixture()
def loaded(tmp_path, monkeypatch):
    monkeypatch.setenv("PROMPT_DB_PATH", str(tmp_path / "prompts.sqlite3"))
    monkeypatch.setenv("PROMPT_DEV_USER", "compte-a")
    monkeypatch.setenv("PROMPT_CORS_ORIGINS", ORIGIN)
    import app.main as main
    importlib.reload(main)
    return main, TestClient(main.app)


def account_routes(main):
    skip = {"/api/health", "/api/auth/login", "/api/auth/callback", "/api/auth/logout", "/api/auth/me", "/api/skills/capabilities"}
    for route in main.app.routes:
        if route.path.startswith("/api/") and route.path not in skip:
            for method in route.methods - {"HEAD", "OPTIONS"}:
                yield method, route.path.replace("{prompt_id}", "p-1").replace("{skill_id}", "s-1").replace("{source_id}", "p-1").replace("{entry_id}", "e-1")


def test_every_account_route_rejects_another_account(loaded):
    main, client = loaded
    routes = list(account_routes(main))
    assert len(routes) >= 13
    for method, path in routes:
        response = client.request(method, path, headers={"X-Prompt-Account": "compte-b", "Origin": ORIGIN}, json={})
        assert (response.status_code, response.json()) == (412, {"detail": "account changed"}), (method, path)


def test_session_change_between_two_requests_does_not_touch_the_new_account(loaded):
    main, client = loaded
    headers = {"X-Prompt-Account": "compte-a"}
    assert client.put("/api/prompts/p-1", json=PROMPT, headers=headers).status_code == 200
    main.DEV_USER = "compte-b"
    assert client.put("/api/prompts/p-1", json=PROMPT | {"title": "De B"}).status_code == 200
    assert client.put("/api/prompts/p-1", json=PROMPT, headers=headers).status_code == 412
    assert client.delete("/api/prompts/p-1", headers=headers).status_code == 412
    assert client.get("/api/prompts", headers=headers).status_code == 412
    assert client.get("/api/prompts").json()["prompts"][0]["title"] == "De B"


def test_accepts_encoded_accounts_and_clients_without_the_header(loaded):
    main, client = loaded
    main.DEV_USER = "student:ñandú 7"
    assert client.get("/api/prompts", headers={"X-Prompt-Account": quote("student:ñandú 7", safe="")}).status_code == 200
    assert client.get("/api/prompts").status_code == 200


def test_browser_may_send_the_header(loaded):
    _, client = loaded
    response = client.options("/api/prompts/p-1", headers={
        "Origin": ORIGIN, "Access-Control-Request-Method": "PUT",
        "Access-Control-Request-Headers": "content-type,x-prompt-account"})
    assert response.status_code == 200
    assert "x-prompt-account" in response.headers["access-control-allow-headers"].lower()
