"""View-only accounts (webapp/auth.py, webapp/users.py) and "To-Sort" holding albums (webapp/trash_ops.py),
on a temp DB -- never the live library.

Run: python3 -m pytest tests/test_view_only.py
"""
import re
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline.common import db
from webapp import app as appmod
from webapp import share_ops, trash_ops, users

ORIGIN = {"Origin": "http://localhost"}

# A spread of the app's change requests: albums, files, faces, duplicates, trash, shares, settings.
CHANGES = ["/events/1/rename", "/events/1/set_date", "/files/set_date", "/files/set_location",
           "/files/move_to_event", "/files/1/delete", "/files/1/rotate", "/files/bulk_delete",
           "/faces/1/name", "/faces/merge", "/duplicates/resolve_all_exact", "/trash/1/restore",
           "/trash/empty", "/files/1/unshare", "/settings", "/settings/alerts", "/api/rescan",
           "/users/1/role", "/users/add"]


@pytest.fixture
def client(tmp_path, monkeypatch):
    org = tmp_path / "org"
    for name, val in [("ORG_ROOT", org), ("DB_PATH", org / "t.db")]:
        monkeypatch.setattr(db.config, name, val)
    org.mkdir()
    db.init_db()
    c = db.connect()
    share_ops.ensure_schema(c)                              # tables the web app makes at startup
    c.execute("CREATE TABLE IF NOT EXISTS album_covers (event_id INTEGER PRIMARY KEY, file_id INTEGER NOT NULL, "
              "set_at TEXT NOT NULL DEFAULT (datetime('now')))")
    users.create_user(c, "admin", "admin-password-1", "Admin", is_admin=True)
    users.create_user(c, "mem", "member-password-1", "Member")
    users.create_user(c, "teen", "viewer-password-1", "Teen", read_only=True)
    c.execute("INSERT INTO events (id, media_type, label, label_source, start_datetime, end_datetime) "
              "VALUES (1, 'photo', '2019_Test', 'auto', '2019-01-01', '2019-01-01')")
    c.commit()
    monkeypatch.setattr(appmod.db, "connect", lambda: (lambda x: (setattr(x, "row_factory", sqlite3.Row), x)[1])(
        sqlite3.connect(db.config.DB_PATH)))
    yield appmod.app.test_client(), c
    c.close()


def _login(cl, conn, username):
    user = users.get_user_by_name(conn, username)
    with cl.session_transaction() as s:
        s["user_id"] = user["id"]
        s["pw"] = users.password_stamp(user)
    return user


def test_roles(client):
    _, c = client
    assert [users.role_of(users.get_user_by_name(c, n)) for n in ("admin", "mem", "teen")] == ["admin", "member", "viewer"]
    teen = users.get_user_by_name(c, "teen")
    users.set_role(c, teen["id"], "member")
    assert users.role_of(users.get_user(c, teen["id"])) == "member"
    with pytest.raises(ValueError):                        # never leave the library without an admin
        users.set_role(c, users.get_user_by_name(c, "admin")["id"], "viewer")
    # An admin can't also be view-only.
    users.create_user(c, "both", "both-password-1", is_admin=True, read_only=True)
    assert users.role_of(users.get_user_by_name(c, "both")) == "admin"


def test_viewer_can_look_but_not_change(client):
    cl, c = client
    teen = _login(cl, c, "teen")
    for page in ("/", "/browse", "/search", "/faces", "/on-this-day", "/browse/1", "/users"):
        assert cl.get(page).status_code == 200, page
    page = cl.get("/browse/1").get_data(as_text=True)
    assert 'class="view-only"' in page
    assert ">Trash<" not in page and ">Duplicates<" not in page and ">Settings<" not in page
    for url in CHANGES:
        r = cl.post(url, data={}, json=None, headers=ORIGIN)
        assert r.status_code == 403, url
        assert "view-only" in r.get_json()["error"]
    # Still allowed: their own password, and logging out.
    r = cl.post(f"/users/{teen['id']}/password", headers=ORIGIN,
                data={"current_password": "viewer-password-1", "password": "viewer-password-2"})
    assert r.status_code == 302
    assert users.authenticate(c, "teen", "viewer-password-2")
    assert cl.post("/logout", headers=ORIGIN).status_code == 302


def test_member_is_not_blocked(client):
    cl, c = client
    _login(cl, c, "mem")
    r = cl.post("/events/1/rename", json={"label": "2019_Renamed"}, headers=ORIGIN)
    assert r.status_code != 403
    page = cl.get("/browse/1").get_data(as_text=True)
    assert 'class="view-only"' not in page and ">Trash<" in page


def test_admin_sets_roles_on_the_accounts_page(client):
    cl, c = client
    _login(cl, c, "admin")
    mem = users.get_user_by_name(c, "mem")
    cl.post(f"/users/{mem['id']}/role", data={"role": "viewer"}, headers=ORIGIN)
    assert users.role_of(users.get_user(c, mem["id"])) == "viewer"
    cl.post("/users/add", data={"username": "kid", "password": "kid-password-1", "role": "viewer"}, headers=ORIGIN)
    assert users.role_of(users.get_user_by_name(c, "kid")) == "viewer"
    page = cl.get("/users").get_data(as_text=True)
    assert "View only" in page and re.search(r"<option value=\"viewer\"", page)


@pytest.mark.parametrize("label,keep", [("To-Sort", True), ("To Sort", True), ("To_Sort_Garcia", True),
                                        ("to sort later", True), ("Tomato sorting", False), ("2019_Test", False)])
def test_holding_albums(client, label, keep):
    _, c = client
    assert trash_ops.is_holding_album(label) is keep
    c.execute("INSERT INTO events (id, media_type, label, label_source, start_datetime, end_datetime, is_scan_batch) "
              "VALUES (2, 'photo', ?, 'scan_batch_folder', '', '', 1)", (label,))
    trash_ops.delete_event_if_empty(c, 2)
    assert bool(c.execute("SELECT 1 FROM events WHERE id=2").fetchone()) is keep
    # The SQL version used by the page queries agrees.
    hit = c.execute(f"SELECT {trash_ops.HOLDING_ALBUM_SQL} FROM (SELECT ? AS label)", (label,)).fetchone()[0]
    assert bool(hit) is keep
