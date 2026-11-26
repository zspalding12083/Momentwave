"""Untagging faces (photo viewer "Untag" / "Not a face", person page remove
button) -- on a throwaway DB (live schema, no rows) and a noise image in a temp
dir, never the live library.

Run: python3 -m pytest tests/test_untag_faces.py
"""
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config  # noqa: E402
from webapp import app as appmod  # noqa: E402
from webapp import faces_ops  # noqa: E402


def _regions(path):
    out = subprocess.run(["exiftool", "-j", "-struct", "-XMP-mwg-rs:RegionInfo", str(path)],
                         capture_output=True, text=True, check=True).stdout
    info = json.loads(out)[0].get("RegionInfo") or {}
    return sorted(r["Name"] for r in info.get("RegionList", []))


@pytest.fixture
def env(tmp_path, monkeypatch):
    schema = sqlite3.connect(f"file:{config.DB_PATH}?mode=ro", uri=True).execute(
        "SELECT sql FROM sqlite_master WHERE type IN ('table','index') AND sql IS NOT NULL "
        "AND name NOT LIKE 'sqlite_%'").fetchall()
    dbfile = tmp_path / "t.db"
    c = sqlite3.connect(dbfile)
    for (sql,) in schema:
        c.execute(sql)
    img = tmp_path / "p.jpg"
    Image.effect_noise((400, 300), 60).convert("RGB").save(img)
    cols = {r[1] for r in c.execute("PRAGMA table_info(files)")}
    vals = {"id": 1, "media_type": "photo", "original_path": str(img), "current_path": str(img),
            "status": "moved", "ext": ".jpg", "size_bytes": 1}
    vals = {k: v for k, v in vals.items() if k in cols}
    c.execute(f"INSERT INTO files ({','.join(vals)}) VALUES ({','.join('?' * len(vals))})", list(vals.values()))
    for fid, name, x in ((1, "Alice", 0.1), (2, "Dave", 0.5)):
        c.execute("INSERT INTO faces (id, file_id, source, person_name, cluster_id, region_x, region_y, "
                  "region_w, region_h) VALUES (?, 1, 'detected', ?, 7, ?, 0.2, 0.2, 0.2)", (fid, name, x))
    c.execute("INSERT INTO users (id, username, display_name, password_hash, is_admin) VALUES (1, 'tester', 'Tester', 'x', 1)")
    c.commit()
    c.close()

    def connect():
        conn = sqlite3.connect(dbfile)
        conn.row_factory = sqlite3.Row
        return conn
    monkeypatch.setattr(appmod.db, "connect", connect)
    client = appmod.app.test_client()
    client.environ_base["HTTP_ORIGIN"] = "http://localhost"
    with client.session_transaction() as s:
        s["user_id"] = 1
        s["pw"] = __import__("webapp.users", fromlist=["users"]).password_stamp({"password_hash": "x"})
    with appmod.app.app_context():
        faces_ops.write_back_regions_bulk(connect(), [1])
    assert _regions(img) == ["Alice", "Dave"]
    return client, connect, img


def test_untag_keeps_box_and_rewrites_file(env):
    client, connect, img = env
    r = client.post("/faces/1/untag", json={})
    assert r.get_json()["ok"]
    row = connect().execute("SELECT person_name, cluster_id, ignored FROM faces WHERE id=1").fetchone()
    assert tuple(row) == (None, None, 0)  # unnamed box stays, out of its cluster
    assert _regions(img) == ["Dave"]
    boxes = client.get("/files/1/faces_detail").get_json()
    assert {b["id"] for b in boxes} == {1, 2}


def test_not_a_face_hides_box_and_last_name_clears_file(env):
    client, connect, img = env
    client.post("/faces/1/untag", json={"not_a_face": True})
    assert {b["id"] for b in client.get("/files/1/faces_detail").get_json()} == {2}
    client.post("/faces/person/Dave/untag_file", json={"file_id": 1})
    assert connect().execute("SELECT COUNT(*) FROM faces WHERE person_name IS NOT NULL").fetchone()[0] == 0
    assert _regions(img) == []  # no stale names left in the file for a rescan to re-import


def test_person_untag_wrong_photo(env):
    client, _, _ = env
    r = client.post("/faces/person/Carol/untag_file", json={"file_id": 1})
    assert r.status_code == 404
