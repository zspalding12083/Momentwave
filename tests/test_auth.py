"""Login rules: always required, same-origin POSTs, password change signs out other devices."""
import sqlite3

import pytest

from pipeline.common import db
from webapp import app as appmod
from webapp import users

ORIGIN = {"Origin": "http://localhost"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    dbfile = tmp_path / "t.db"
    monkeypatch.setattr(db.config, "DB_PATH", dbfile)
    db.init_db()

    def connect():
        conn = sqlite3.connect(dbfile)
        conn.row_factory = sqlite3.Row
        return conn
    monkeypatch.setattr(appmod.db, "connect", connect)
    conn = connect()
    users.create_user(conn, "alice", "correct horse 1", "Alice", is_admin=True)
    users.create_user(conn, "dave", "battery staple 2", "Dave")
    conn.close()
    appmod.auth._FAILED.clear()
    return appmod.app.test_client()


def login(c, name, pw):
    return c.post("/login", data={"username": name, "password": pw}, headers=ORIGIN)


def test_login_always_required(client):
    assert client.get("/").status_code == 302
    assert client.get("/api/events").status_code == 401


def test_post_without_origin_is_refused(client):
    login(client, "alice", "correct horse 1")
    assert client.post("/trash/empty", json={"confirm": True}).status_code == 403
    assert client.post("/trash/empty", json={"confirm": True},
                       headers={"Origin": "http://evil.example"}).status_code == 403


def test_member_cannot_empty_trash(client):
    login(client, "dave", "battery staple 2")
    r = client.post("/trash/empty", json={"confirm": True}, headers=ORIGIN)
    assert r.status_code == 403 and not r.get_json()["ok"]


def test_password_change_needs_current_and_signs_out_others(client):
    other = appmod.app.test_client()
    login(client, "dave", "battery staple 2")
    login(other, "dave", "battery staple 2")
    assert other.get("/").status_code == 200
    client.post("/users/2/password", data={"current_password": "wrong", "password": "new password 99"}, headers=ORIGIN)
    assert other.get("/").status_code == 200          # wrong current password: nothing changed
    client.post("/users/2/password", data={"current_password": "battery staple 2", "password": "new password 99"},
                headers=ORIGIN)
    assert client.get("/").status_code == 200         # this device stays in
    assert other.get("/").status_code == 302          # the other one is signed out


def test_login_throttled_per_username(client):
    for _ in range(5):
        login(client, "alice", "nope")
    assert b"Too many failed attempts" in login(client, "alice", "correct horse 1").data


def test_short_password_rejected():
    assert users.validate(password="short") is not None
