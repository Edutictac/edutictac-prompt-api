import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("PROMPT_DB_PATH", str(tmp_path / "prompts.sqlite3"))
    monkeypatch.setenv("PROMPT_DEV_USER", "user-1")
    import importlib
    import app.main as main
    importlib.reload(main)
    return TestClient(main.app)


def prompt(prompt_id="p-1"):
    return {"id": prompt_id, "title": "Mi prompt", "prompt": "Diseña una actividad", "tags": [], "updatedAt": "2026-09-23T10:00:00+00:00"}


def test_health_and_dev_identity(client):
    assert client.get("/api/health").json() == {"status": "ok"}
    assert client.get("/api/auth/me").json()["user"]["sub"] == "user-1"


def test_prompt_roundtrip_and_delete(client):
    saved = client.put("/api/prompts/p-1", json=prompt()).json()
    assert saved["syncStatus"] == "synced"
    assert client.get("/api/prompts").json()["prompts"][0]["id"] == "p-1"
    assert client.delete("/api/prompts/p-1").status_code == 204
    assert client.get("/api/prompts").json() == {"prompts": []}


def test_prompt_owner_is_not_client_controlled(client):
    data = prompt()
    data["ownerId"] = "another-user"
    assert client.put("/api/prompts/p-1", json=data).json()["ownerId"] == "user-1"


def test_requires_authentication(monkeypatch, client):
    import app.main as main
    main.DEV_USER = ""
    assert client.get("/api/prompts").status_code == 401


def test_rejects_invalid_prompt(client):
    assert client.put("/api/prompts/p-1", json={"id": "p-1", "prompt": "sin título"}).status_code == 400
    assert client.put("/api/prompts/p-1", json={"id": "other", "title": "x", "prompt": "y"}).status_code == 400


def test_since_only_returns_newer_prompts(client):
    client.put("/api/prompts/old", json=prompt("old") | {"updatedAt": "2026-09-22T10:00:00+00:00"})
    client.put("/api/prompts/new", json=prompt("new") | {"updatedAt": "2026-09-24T10:00:00+00:00"})
    result = client.get("/api/prompts?since=2026-09-23T00:00:00+00:00").json()["prompts"]
    assert [item["id"] for item in result] == ["new"]


def test_users_cannot_read_each_other_prompts(monkeypatch, client):
    import app.main as main
    client.put("/api/prompts/private", json=prompt("private"))
    main.DEV_USER = "user-2"
    assert client.get("/api/prompts").json() == {"prompts": []}
    assert client.delete("/api/prompts/private").status_code == 204
    main.DEV_USER = "user-1"
    assert client.get("/api/prompts").json()["prompts"][0]["id"] == "private"


def test_callback_failure_does_not_expose_oidc_details(client, monkeypatch):
    import app.main as main
    monkeypatch.setattr(main.oidc, "handle_callback", lambda *args: (_ for _ in ()).throw(ValueError("secret code")))
    response = client.get("/api/auth/callback?code=code&state=state")
    assert response.status_code == 400
    assert response.json() == {"detail": "oidc callback failed"}


def test_preferences_private_and_validated(client):
    import app.main as main
    headers = {"Origin": main.origins[0]}
    assert client.get('/api/preferences').json()['defaultOutputFormat'] is None
    assert client.put('/api/preferences', json={'defaultOutputFormat': 'DOCX'}).status_code == 403
    assert client.put('/api/preferences', headers=headers, json={'defaultOutputFormat': 'DOCX'}).status_code == 200
    main.DEV_USER = 'user-2'
    assert client.get('/api/preferences').json()['defaultOutputFormat'] is None
    client.put('/api/preferences', headers=headers, json={'defaultOutputFormat': 'PDF'})
    main.DEV_USER = 'user-1'
    assert client.get('/api/preferences').json()['defaultOutputFormat'] == 'DOCX'
    assert client.put('/api/preferences', headers=headers, json={'defaultOutputFormat': 'x' * 81}).status_code == 400
    assert client.put('/api/preferences', headers=headers, json={'defaultOutputFormat': '', 'owner': 'user-2'}).status_code == 400
    assert client.put('/api/preferences', headers=headers, json={'defaultOutputFormat': ''}).json() == {'defaultOutputFormat': ''}
    main.DEV_USER = ''
    assert client.get('/api/preferences').status_code == 401


def test_preferences_partial_updates_and_choices(client):
    import app.main as main
    headers = {"Origin": main.origins[0]}
    main.DEV_USER = 'user-3'
    empty = client.get('/api/preferences').json()
    assert empty == {'defaultOutputFormat': None, 'defaultCurriculum': None, 'preferredAi': None, 'visibleAiButtons': None, 'language': None, 'theme': None}
    assert client.put('/api/preferences', headers=headers, json={'language': 'ca-valencia', 'theme': 'dark'}).status_code == 200
    assert client.put('/api/preferences', headers=headers, json={'preferredAi': 'claude', 'defaultCurriculum': ''}).status_code == 200
    assert client.get('/api/preferences').json() == {'defaultOutputFormat': None, 'defaultCurriculum': '', 'preferredAi': 'claude', 'visibleAiButtons': None, 'language': 'ca-valencia', 'theme': 'dark'}
    assert client.put('/api/preferences', headers=headers, json={'language': 'fr'}).status_code == 400
    assert client.put('/api/preferences', headers=headers, json={'theme': 'auto'}).status_code == 400
    assert client.put('/api/preferences', headers=headers, json={}).status_code == 400
    assert client.put('/api/preferences', headers=headers, json={'language': 'es', 'unknown': 'x'}).status_code == 400
    assert client.get('/api/preferences').json()['language'] == 'ca-valencia'
    main.DEV_USER = 'user-1'
    assert client.get('/api/preferences').json()['language'] is None


def test_legacy_output_format_is_migrated(tmp_path, monkeypatch):
    import sqlite3
    import app.main as main
    db = tmp_path / 'legacy.sqlite3'
    with sqlite3.connect(db) as conn:
        conn.execute('CREATE TABLE user_preferences (owner_id TEXT PRIMARY KEY, default_output_format TEXT NOT NULL)')
        conn.execute("INSERT INTO user_preferences VALUES ('old-user', 'PDF')")
    monkeypatch.setattr(main, 'db_path', db)
    main.init_db()
    main.init_db()
    with sqlite3.connect(db) as conn:
        assert conn.execute('SELECT name, value FROM user_settings').fetchall() == [('defaultOutputFormat', 'PDF')]


def test_visible_ai_buttons_are_private_and_validated(client):
    import app.main as main
    headers = {"Origin": main.origins[0]}
    main.DEV_USER = 'user-1'
    assert client.put('/api/preferences', headers=headers, json={'visibleAiButtons': '["ChatGPT","Kimi"]'}).status_code == 200
    assert client.get('/api/preferences').json()['visibleAiButtons'] == '["ChatGPT","Kimi"]'
    assert client.put('/api/preferences', headers=headers, json={'visibleAiButtons': '["bogus"]'}).status_code == 400
    assert client.put('/api/preferences', headers=headers, json={'visibleAiButtons': '["Kimi","Kimi"]'}).status_code == 400
    main.DEV_USER = 'user-2'
    assert client.get('/api/preferences').json()['visibleAiButtons'] is None
    main.DEV_USER = 'user-1'
