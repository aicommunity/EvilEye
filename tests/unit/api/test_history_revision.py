import hashlib
import json
from unittest.mock import Mock

import pytest


@pytest.fixture
def history_client(monkeypatch, tmp_path):
    fastapi = pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from evileye.api.routes import journals
    from evileye.api.core import journal_service

    mock = Mock()
    mock.is_connected.return_value = True
    mock.query.return_value = [(7, 1, 1, None, None, False, {"sources": [{"camera": 7}]})]
    monkeypatch.setattr(journal_service, "_db_controller", lambda: mock)
    monkeypatch.setattr(journal_service, "configs_dir", lambda: tmp_path)
    app = fastapi.FastAPI()
    app.include_router(journals.router)
    with TestClient(app) as client:
        yield client


URL = "/api/v1/journals/config-history"


def test_revision_get_no_content_and_compare_and_swap(history_client, tmp_path):
    path = tmp_path / "Пример 1.json"
    params = {"target_name": path.name}
    path.write_bytes(b'{"private_field":true}')
    original = hashlib.sha256(path.read_bytes()).hexdigest()
    response = history_client.get(f"{URL}/revision", params=params)
    assert response.status_code == 200 and response.json() == {"revision": original}
    assert response.headers["cache-control"] == "no-store"
    params["expected_revision"] = original
    path.write_bytes(b'{"another_writer":true}')
    conflict = history_client.post(f"{URL}/7/restore", params=params)
    assert conflict.status_code == 409
    assert json.loads(path.read_bytes()) == {"another_writer": True}
    assert not list(tmp_path.glob("*.backup.*"))
    params["expected_revision"] = hashlib.sha256(path.read_bytes()).hexdigest()
    result = history_client.post(f"{URL}/7/restore", params=params)
    assert result.status_code == 200 and result.json()["success"]
    assert result.json()["revision"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert json.loads(path.read_bytes()) == {"sources": [{"camera": 7}]}
    assert len(list(tmp_path.glob("*.backup.*"))) == 1


def test_missing_revision_only_applies_to_new_file(history_client, tmp_path):
    params = {"target_name": "new.json"}
    assert history_client.get(f"{URL}/revision", params=params).json() == {"revision": "missing"}
    params["expected_revision"] = "missing"
    assert history_client.post(f"{URL}/7/restore", params=params).status_code == 200
    assert history_client.post(f"{URL}/7/restore", params=params).status_code == 409


@pytest.mark.parametrize("target", ["invalid", "settings.txt", "a/b.json", r"a\b.json", "../a.json"])
def test_revision_and_restore_share_name_validation(history_client, target):
    params = {"target_name": target}
    assert history_client.get(f"{URL}/revision", params=params).status_code == 400
    assert history_client.post(f"{URL}/7/restore", params=params).status_code == 400
