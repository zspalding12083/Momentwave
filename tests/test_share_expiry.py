"""Share links: expiry choices, expired links stop working, clean copies have no GPS."""
import sqlite3
import subprocess

import pytest
from PIL import Image

from pipeline.common import db
from webapp import app as appmod
from webapp import share_ops

ORIGIN = {"Origin": "http://localhost"}


@pytest.fixture
def env(tmp_path, monkeypatch):
    dbfile = tmp_path / "t.db"
    monkeypatch.setattr(db.config, "DB_PATH", dbfile)
    db.init_db()

    def connect():
        conn = sqlite3.connect(dbfile)
        conn.row_factory = sqlite3.Row
        return conn
    monkeypatch.setattr(appmod.db, "connect", connect)
    monkeypatch.setattr(share_ops, "SHARE_CACHE", tmp_path / "cache")
    img = tmp_path / "p.jpg"
    Image.new("RGB", (64, 48), "orange").save(img)
    subprocess.run(["exiftool", "-q", "-overwrite_original", "-GPSLatitude=41.5", "-GPSLatitudeRef=N",
                    "-GPSLongitude=73.9", "-GPSLongitudeRef=W", str(img)], check=True)
    conn = connect()
    share_ops.ensure_schema(conn)
    conn.execute("INSERT INTO files (id, media_type, original_path, current_path, size_bytes, ext, status) "
                 "VALUES (1, 'photo', ?, ?, 0, 'jpg', 'moved')", (str(img), str(img)))
    conn.execute("INSERT INTO users (id, username, display_name, password_hash, is_admin) "
                 "VALUES (1, 'tester', 'Tester', 'x', 1)")
    conn.commit()
    client = appmod.app.test_client()
    with client.session_transaction() as s:
        s["user_id"] = 1
        s["pw"] = __import__("webapp.users", fromlist=["users"]).password_stamp({"password_hash": "x"})
    return client, connect


def test_default_is_30_days_and_link_works(env):
    client, connect = env
    r = client.post("/files/1/share", json={}, headers=ORIGIN).get_json()
    assert r["ok"] and r["expires"] != "never"
    days = connect().execute("SELECT julianday(expires_at) - julianday('now') FROM shares").fetchone()[0]
    assert 29.9 < days <= 30
    token = r["url"].rsplit("/", 1)[1]
    anon = appmod.app.test_client()
    resp = anon.get(f"/s/{token}/file")
    assert resp.status_code == 200
    copy = share_ops.SHARE_CACHE.glob("1_*").__next__()
    assert not share_ops._still_leaks(copy)          # no GPS in what was served


def test_never_and_bad_choice(env):
    client, connect = env
    assert client.post("/files/1/share", json={"expires": "forever"}, headers=ORIGIN).status_code == 400
    r = client.post("/files/1/share", json={"expires": "never"}, headers=ORIGIN).get_json()
    assert r["expires"] == "never"
    assert client.get("/files/1/share").get_json()["expires"] == "never"


def test_expired_link_stops_and_new_share_gets_new_token(env):
    client, connect = env
    url = client.post("/files/1/share", json={"expires": "1d"}, headers=ORIGIN).get_json()["url"]
    token = url.rsplit("/", 1)[1]
    anon = appmod.app.test_client()
    assert anon.get(f"/s/{token}/file").status_code == 200
    c = connect()
    c.execute("UPDATE shares SET expires_at = datetime('now', '-1 minute')")
    c.commit()
    assert anon.get(f"/s/{token}").status_code == 404
    assert anon.get(f"/s/{token}/file").status_code == 404
    assert client.get("/files/1/share").get_json()["shared"] is False
    assert b"Never expires" not in client.get("/shares").data      # expired one isn't listed
    assert not list(share_ops.SHARE_CACHE.glob("1_*"))               # its clean copy was pruned
    new = client.post("/files/1/share", json={"expires": "7d"}, headers=ORIGIN).get_json()["url"]
    assert new != url
