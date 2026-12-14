import importlib
import json

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    centres = tmp_path / 'centres.json'
    centres.write_text(json.dumps([
        {'code': '03009993', 'name': 'CEIP Montgó', 'locality': 'Dénia'},
        {'code': '12001231', 'name': 'IES Penyagolosa', 'locality': 'Castelló de la Plana'},
        {'code': '99999999', 'name': 'Codi invàlid'},
    ]), encoding='utf-8')
    monkeypatch.setenv('PROMPT_DB_PATH', str(tmp_path / 'centres.sqlite3'))
    monkeypatch.setenv('PROMPT_CENTRES_FILE', str(centres))
    monkeypatch.setenv('PROMPT_DEV_USER', 'user-1')
    import app.main as main
    importlib.reload(main)
    with TestClient(main.app) as client:
        client.headers['Origin'] = 'http://localhost:5173'
        yield client


def as_user(sub):
    import app.main as main
    main.DEV_USER = sub


def prompt(**extra):
    return {'title': 'Rúbrica', 'prompt': 'Fes una rúbrica', 'language': 'ca-valencia', 'tags': ['avaluació'],
            'values': {'topic': 'fraccions'}, 'templateId': 'rubric', **extra}


def test_lookup_and_join_only_listed_centres(client):
    assert client.get('/api/centre').json() == {'available': True, 'centre': None}
    assert client.get('/api/centre/lookup', params={'code': '03009993'}).json()['name'] == 'CEIP Montgó'
    assert client.get('/api/centre/lookup', params={'code': '03000047'}).status_code == 404
    assert client.get('/api/centre/lookup', params={'code': '99999999'}).status_code == 400
    assert client.put('/api/centre', json={'code': '03000047'}).status_code == 404
    assert client.put('/api/centre', json={'code': '03009993'}).json()['centre']['locality'] == 'Dénia'
    assert client.get('/api/centre').json()['centre']['code'] == '03009993'
    assert client.delete('/api/centre').status_code == 204
    assert client.get('/api/centre').json()['centre'] is None


def test_share_is_a_snapshot_visible_only_in_the_same_centre(client):
    assert client.get('/api/centre/prompts').status_code == 409
    client.put('/api/centre', json={'code': '03009993'})
    shared = client.put('/api/centre/prompts/local-1', json=prompt(ownerId='forged', favorite=True)).json()
    assert shared['mine'] is True and shared['title'] == 'Rúbrica'
    assert 'ownerId' not in shared and 'favorite' not in shared
    again = client.put('/api/centre/prompts/local-1', json=prompt(title='Rúbrica v2', anonymous=True)).json()
    assert again['id'] == shared['id'] and again['authorName'] == ''

    as_user('user-2')
    client.put('/api/centre', json={'code': '03009993'})
    items = client.get('/api/centre/prompts').json()['prompts']
    assert [(p['title'], p['mine']) for p in items] == [('Rúbrica v2', False)]
    assert client.delete(f"/api/centre/prompts/{shared['id']}").status_code == 404

    as_user('user-3')
    client.put('/api/centre', json={'code': '12001231'})
    assert client.get('/api/centre/prompts').json()['prompts'] == []

    as_user('user-1')
    assert client.delete(f"/api/centre/prompts/{shared['id']}").status_code == 204


def test_students_and_foreign_origins_are_rejected(client):
    client.put('/api/centre', json={'code': '03009993'})
    assert client.put('/api/centre/prompts/x', json=prompt(), headers={'Origin': 'https://evil.example'}).status_code == 403
    assert client.put('/api/centre/prompts/x', json=prompt(title='')).status_code == 400
    assert client.put('/api/centre/prompts/x', json=prompt(values={'a': 1})).status_code == 400
    as_user('student:42')
    assert client.get('/api/centre').status_code == 403
    assert client.put('/api/centre', json={'code': '03009993'}).status_code == 403


def test_missing_centres_file_disables_the_bank(client, monkeypatch, tmp_path):
    monkeypatch.setenv('PROMPT_CENTRES_FILE', str(tmp_path / 'none.json'))
    assert client.get('/api/centre').json() == {'available': False, 'centre': None}
    assert client.put('/api/centre', json={'code': '03009993'}).status_code == 404


def test_moderation_cli(client, monkeypatch, capsys):
    from app import centres
    client.put('/api/centre', json={'code': '03009993'})
    shared = client.put('/api/centre/prompts/local-1', json=prompt()).json()
    assert centres._cli(['list', '03009993']) == 0
    assert 'Rúbrica' in capsys.readouterr().out
    assert centres._cli(['delete', shared['id']]) == 0
    assert client.get('/api/centre/prompts').json()['prompts'] == []
