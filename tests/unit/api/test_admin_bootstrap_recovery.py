import json
import os

import pytest

from evileye.api.core import web_auth_bootstrap as auth
from evileye.api.security import verify_password


@pytest.fixture()
def paths(tmp_path, monkeypatch):
    monkeypatch.delenv("EVILEYE_BOOTSTRAP_ADMIN_PASSWORD", raising=False)
    credentials = tmp_path / "credentials.json"
    credentials.write_text('{"web_auth": {"users": []}, "other": 1}', encoding="utf-8")
    return credentials, auth.bootstrap_password_file_path(credentials)


def test_failed_note_then_retry(paths, monkeypatch, caplog):
    credentials, note = paths
    before = credentials.read_bytes()
    with monkeypatch.context() as m:
        m.setattr(auth.os, "fsync", _no_space)
        with pytest.raises(RuntimeError, match="admin was not created"):
            auth.ensure_default_admin_credentials(credentials)
    assert credentials.read_bytes() == before
    assert not note.exists()

    assert auth.ensure_default_admin_credentials(credentials)
    content = json.loads(credentials.read_text(encoding="utf-8"))
    assert content["other"] == 1
    user, = content["web_auth"]["users"]
    password = note.read_text(encoding="utf-8").split("Password: ")[1].splitlines()[0]
    assert verify_password(password, user["password_hash"])
    assert user["must_change_password"] is True
    assert password not in caplog.text
    if os.name == "posix":
        assert note.stat().st_mode & 0o777 == 0o600

    monkeypatch.setenv("EVILEYE_BOOTSTRAP_ADMIN_PASSWORD", "different")
    assert not auth.ensure_default_admin_credentials(credentials)
    assert json.loads(credentials.read_text(encoding="utf-8")) == content


def _no_space(*_args):
    raise OSError("no space")


def test_failed_credentials_removes_only_new_note(paths, monkeypatch):
    credentials, note = paths
    monkeypatch.setattr(auth, "_atomic_write", _no_space)
    with pytest.raises(OSError):
        auth.ensure_default_admin_credentials(credentials)
    assert not note.exists()
    assert not json.loads(credentials.read_text(encoding="utf-8"))["web_auth"]["users"]


def test_stale_note_is_never_overwritten(paths):
    credentials, note = paths
    note.write_text("stale", encoding="utf-8")
    with pytest.raises(RuntimeError, match="admin was not created"):
        auth.ensure_default_admin_credentials(credentials)
    assert note.read_text(encoding="utf-8") == "stale"
    assert not json.loads(credentials.read_text(encoding="utf-8"))["web_auth"]["users"]


@pytest.mark.parametrize("data", ["{", "[]", '{"web_auth":[]}', '{"web_auth":{"users":{"admin":{}}}}'])
def test_invalid_store_is_never_reset(paths, data):
    credentials, note = paths
    credentials.write_text(data, encoding="utf-8")
    with pytest.raises((TypeError, ValueError)):
        auth.ensure_default_admin_credentials(credentials)
    assert credentials.read_text(encoding="utf-8") == data
    assert not note.exists()


def test_explicit_password_on_first_start_does_not_require_note(paths, monkeypatch):
    credentials, note = paths
    monkeypatch.setenv("EVILEYE_BOOTSTRAP_ADMIN_PASSWORD", "supplied")
    monkeypatch.setattr(auth, "_write_bootstrap_password_note", _no_space)
    assert auth.ensure_default_admin_credentials(credentials)
    assert not note.exists()
    user, = json.loads(credentials.read_text(encoding="utf-8"))["web_auth"]["users"]
    assert verify_password("supplied", user["password_hash"])
