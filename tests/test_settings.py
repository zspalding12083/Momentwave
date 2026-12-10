"""Settings page + the pipeline choices it controls, on a temp DB and scratch files -- never the live library.

Run: python3 -m pytest tests/test_settings.py
"""
import datetime as dt
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline.common import db, settings
from pipeline import stage07_convert_videos as s07
from pipeline import stage08_cluster_events as s08
from pipeline.stage05_organize_photos import build_filename
from pipeline.stage11_renumber import base_key
from webapp import users
from webapp import app as appmod
from webapp import thumbnails, trash_ops

ORIGIN = {"Origin": "http://localhost"}


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    settings.ensure_table(c)
    yield c
    c.close()


# ---- settings store ----------------------------------------------------------------------------------------

def test_defaults_without_rows(conn):
    assert settings.get(conn, "video_crf") == 17
    assert settings.get(conn, "originals_after_conversion") == "trash_identical"
    assert settings.get(conn, "video_hdr_tonemap") is True


def test_set_get_and_reset_to_default_removes_row(conn):
    assert settings.set_value(conn, "video_crf", "19", "Alice") == (17, 19)
    assert settings.get(conn, "video_crf") == 19
    settings.set_value(conn, "video_crf", 17)
    assert conn.execute("SELECT COUNT(*) FROM settings").fetchone()[0] == 0


@pytest.mark.parametrize("key,value", [("video_crf", "abc"), ("video_crf", 40), ("video_preset", "ultrafast"),
                                       ("event_gap_hours", 0), ("nope", 1)])
def test_bad_values_rejected(conn, key, value):
    with pytest.raises(ValueError):
        settings.set_value(conn, key, value)


def test_hand_edited_bad_value_falls_back_to_default(conn):
    conn.execute("INSERT INTO settings (key, value) VALUES ('video_crf', '\"junk\"')")
    assert settings.get(conn, "video_crf") == 17


def test_missing_table_gives_defaults():
    c = sqlite3.connect(":memory:")
    assert settings.get(c, "event_gap_hours") == 48


# ---- naming ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("pattern,expected", [("dashed", "2018-05-04_21-24-43.jpg"),
                                              ("compact", "20180504_212443.jpg"),
                                              ("spaced", "2018-05-04 21.24.43.jpg")])
def test_file_name_patterns_and_renumber_recognises_them(pattern, expected):
    name = build_filename("2018-05-04T21:24:43", "/src/IMG_1.JPG", "JPG", pattern)
    assert name == expected
    stem, ext = expected.rsplit(".", 1)
    assert base_key(f"{stem}_3.{ext}") == expected   # _N suffix stripped -> same renumber group
    assert base_key("IMG_1234.jpg") is None           # never touches other names


def test_unknown_date_name_unchanged():
    assert build_filename(None, "/src/IMG_1.JPG", "JPG", "compact") == "unknown_IMG_1.jpg"


def test_album_date_part():
    assert settings.album_date_part("range", "2018-05-04T10:00", "2018-05-06T10:00") == "2018-05-04_to_2018-05-06"
    assert settings.album_date_part("start", "2018-05-04T10:00", "2018-05-06T10:00") == "2018-05-04"
    assert settings.album_date_part("range", "2018-05-04T10:00", "2018-05-04T22:00") == "2018-05-04"


# ---- album sorting (stage 8) -------------------------------------------------------------------------------

def _m(when, folder="Christmas 2008", lat=None, lon=None):
    return {"capture_datetime": when, "original_folder_name": folder, "gps_lat": lat, "gps_lon": lon}


def test_gap_hours_setting_splits_albums(monkeypatch):
    members = [_m("2018-05-04T10:00:00"), _m("2018-05-04T20:00:00")]
    monkeypatch.setitem(s08.OPTS, "gap_hours", 48)
    assert len(s08.build_clusters(members)) == 1
    monkeypatch.setitem(s08.OPTS, "gap_hours", 6)
    assert len(s08.build_clusters(members)) == 2


def test_label_source_and_date_style(monkeypatch):
    cluster = [_m("2008-12-24T10:00:00"), _m("2008-12-26T10:00:00")]
    monkeypatch.setitem(s08.OPTS, "label_source", "folder_place_date")
    monkeypatch.setitem(s08.OPTS, "date_style", "range")
    assert s08.summarize_cluster("photo", cluster)["folder_label"] == "2008-12-24_to_2008-12-26_Christmas-2008"
    monkeypatch.setitem(s08.OPTS, "date_style", "start")
    assert s08.summarize_cluster("photo", cluster)["folder_label"] == "2008-12-24_Christmas-2008"
    monkeypatch.setitem(s08.OPTS, "label_source", "date_only")
    s = s08.summarize_cluster("photo", cluster)
    assert s["folder_label"] is None
    s["centroid"] = (41.5, -73.9)          # would normally be geocoded -- date_only must not
    s08.resolve_labels([s], skip_geocode=False)
    assert (s["label"], s["label_source"]) == ("2008-12-24", "auto_date_only")


# ---- video conversion (stage 7) ----------------------------------------------------------------------------

def test_video_args_follow_settings(monkeypatch):
    monkeypatch.setitem(s07.OPTS, "crf", 18)
    monkeypatch.setitem(s07.OPTS, "hdr_tonemap", True)
    args = s07.video_args(hdr=True)
    assert args[args.index("-crf") + 1] == "18" and "tonemap" in args[args.index("-vf") + 1]
    assert "tonemap" not in " ".join(s07.video_args(hdr=False))
    monkeypatch.setitem(s07.OPTS, "hdr_tonemap", False)
    assert "tonemap" not in " ".join(s07.video_args(hdr=True))
    assert s07.audio_args(True) == ["-c:a", "copy"]


@pytest.mark.parametrize("policy,action,repaired,mp4_len,trashed", [
    ("trash_identical", "remux", False, 10.0, True),
    ("trash_identical", "full_reencode", False, 10.0, False),     # original is the better copy -> kept
    ("trash_all", "full_reencode", False, 10.0, True),
    ("trash_all", "full_reencode", True, 10.0, False),            # repaired file may be incomplete -> kept
    ("trash_identical", "remux", False, 8.0, False),              # .mp4 shorter than original -> kept
    ("keep", "remux", False, 10.0, False),
])
def test_originals_policy(monkeypatch, policy, action, repaired, mp4_len, trashed):
    calls = []
    monkeypatch.setitem(s07.OPTS, "originals", policy)
    monkeypatch.setattr(s07, "probe_info", lambda p: {"format": {"duration": str(mp4_len)}})
    monkeypatch.setattr(trash_ops, "trash_original_only", lambda c, fid, reason="": calls.append(fid))
    s07.maybe_trash_original(None, 7, action, repaired, {"format": {"duration": "10.0"}}, Path("/x.mp4"))
    assert bool(calls) == trashed


# ---- trash_original_only on real scratch files -------------------------------------------------------------

@pytest.fixture
def lib(tmp_path, monkeypatch):
    org = tmp_path / "org"
    for name, val in [("ORG_ROOT", org), ("TRASH_ROOT", org / "_trash"), ("THUMBS_ROOT", org / "_thumbs"),
                      ("PHOTOS_ROOT", org / "Photos"), ("VIDEOS_ROOT", org / "Videos"), ("DB_PATH", org / "t.db")]:
        monkeypatch.setattr(db.config, name, val)
    album = org / "Videos" / "2018_Test"
    album.mkdir(parents=True)
    (org / "_thumbs").mkdir()
    db.init_db()
    c = db.connect()
    yield c, org, album
    c.close()


def _clip(path: Path, seconds=1):
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", f"testsrc=d={seconds}:s=64x48",
                    "-pix_fmt", "yuv420p", "-y", str(path)], check=True)


def test_trash_original_only_then_restore_and_purge(lib):
    c, org, album = lib
    _clip(album / "a.mov")
    subprocess.run(["ffmpeg", "-loglevel", "error", "-i", str(album / "a.mov"), "-c", "copy", str(album / "a.mp4")],
                   check=True)
    thumbnails.thumb_path(1).write_bytes(b"x")
    c.execute("INSERT INTO events (id, media_type, label, label_source, start_datetime, end_datetime) "
              "VALUES (5, 'video', '2018_Test', 'auto', 'x', 'x')")
    c.execute("INSERT INTO files (id, media_type, original_path, current_path, size_bytes, ext, status, "
              "conversion_action, conversion_output_path, event_id, renamed_filename) "
              "VALUES (1, 'video', '/src/a.mov', ?, 1, 'mov', 'remuxed', 'remux', ?, 5, 'a.mov')",
              (str(album / "a.mov"), str(album / "a.mp4")))
    c.commit()

    new_id = trash_ops.trash_original_only(c, 1)
    live = c.execute("SELECT * FROM files WHERE id=1").fetchone()
    old = c.execute("SELECT * FROM files WHERE id=?", (new_id,)).fetchone()
    assert live["current_path"] == live["conversion_output_path"] == str(album / "a.mp4")
    assert live["ext"] == "mp4" and live["status"] == "remuxed"
    assert old["status"] == "trashed" and old["pre_trash_path"] == str(album / "a.mov")
    assert Path(old["current_path"]).exists() and not (album / "a.mov").exists()
    assert thumbnails.thumb_path(new_id).exists()
    assert trash_ops.trash_original_only(c, 1) is None          # nothing left to split

    trash_ops.restore_file(c, new_id)
    assert (album / "a.mov").exists()
    trash_ops.trash_file(c, new_id)
    trash_ops.purge_file_permanently(c, new_id)
    assert sorted(p.name for p in album.iterdir()) == ["a.mp4"]


# ---- the page ----------------------------------------------------------------------------------------------

@pytest.fixture
def client(lib, monkeypatch):
    c, org, album = lib
    monkeypatch.setattr(appmod.db, "connect", lambda: (lambda x: (setattr(x, "row_factory", sqlite3.Row), x)[1])(
        sqlite3.connect(db.config.DB_PATH)))
    c.execute("INSERT INTO users (id, username, display_name, password_hash, is_admin) VALUES "
              "(1, 'admin', 'Admin', 'x', 1), (2, 'member', 'Member', 'x', 0)")
    c.commit()
    cl = appmod.app.test_client()
    return cl, c


def _login(cl, uid):
    with cl.session_transaction() as s:
        s["user_id"] = uid
        s["pw"] = users.password_stamp({"password_hash": "x"})   # session is bound to the password in use


def test_page_shows_and_admin_can_save(client):
    cl, c = client
    _login(cl, 1)
    page = cl.get("/settings").get_data(as_text=True)
    assert "Picture quality (CRF)" in page and "Save settings" in page
    assert f"Momentwave {db.config.VERSION}" in page                # release number at the bottom
    form = {d["key"]: (str(d["default"]) if d["type"] != "bool" else "on") for d in settings.DEFINITIONS}
    form["video_crf"] = "19"
    form.pop("video_hdr_tonemap")                                  # unchecked box -> off
    r = cl.post("/settings", data=form, headers=ORIGIN)
    assert r.status_code == 200 and "Saved:" in r.get_data(as_text=True)
    assert settings.get(c, "video_crf") == 19 and settings.get(c, "video_hdr_tonemap") is False
    details = [row[0] for row in c.execute("SELECT detail FROM activity_log WHERE action='settings_change'")]
    assert "Picture quality (CRF): 17 -> 19" in details

    r = cl.post("/settings", data={**form, "reset": "video_crf"}, headers=ORIGIN)
    assert settings.get(c, "video_crf") == 17


def test_bad_value_shows_error_and_saves_nothing(client):
    cl, c = client
    _login(cl, 1)
    r = cl.post("/settings", data={"video_crf": "99", "event_gap_hours": "12"}, headers=ORIGIN)
    assert "between 14 and 28" in r.get_data(as_text=True)
    assert settings.get(c, "video_crf") == 17
    assert settings.get(c, "event_gap_hours") == 48              # the valid field isn't saved either
    assert settings.get(c, "video_hdr_tonemap") is True


def test_member_can_view_but_not_change(client):
    cl, c = client
    _login(cl, 2)
    page = cl.get("/settings").get_data(as_text=True)
    assert "Only an admin account can change these" in page and "Save settings" not in page
    assert cl.post("/settings", data={"video_crf": "19"}, headers=ORIGIN).status_code == 403
    assert settings.get(c, "video_crf") == 17


# ---- data location (Settings page section; the mover itself is tested in test_library_location.py) ----------

@pytest.fixture
def scratch_location(tmp_path, monkeypatch):
    """A settings.env + data folders the location tool (run as a subprocess) reads instead of the live ones."""
    data = tmp_path / "data"
    org = data / "organized"
    (org).mkdir(parents=True); (data / "pics").mkdir(); (data / "videos").mkdir()
    c = sqlite3.connect(org / "media_library.db")
    c.executescript("CREATE TABLE files (id INTEGER PRIMARY KEY, status TEXT, original_path TEXT, current_path TEXT,"
                    " conversion_output_path TEXT, pre_trash_path TEXT, pre_trash_conversion_path TEXT, planned_path TEXT);"
                    "CREATE TABLE activity_log (id INTEGER PRIMARY KEY, ts TEXT, action TEXT, file_id INTEGER, detail TEXT, user_name TEXT);")
    c.close()
    env = tmp_path / "settings.env"
    env.write_text(f"MOMENTWAVE_LIBRARY={org}\nMOMENTWAVE_SOURCE_PICS={data / 'pics'}\nMOMENTWAVE_SOURCE_VIDEOS={data / 'videos'}\n")
    monkeypatch.setenv("MOMENTWAVE_SETTINGS", str(env))
    for k in ("MOMENTWAVE_HOME", "MOMENTWAVE_LIBRARY", "MOMENTWAVE_SOURCE_PICS", "MOMENTWAVE_SOURCE_VIDEOS", "MOMENTWAVE_DB", "MOMENTWAVE_CHECKSUM_DB"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(appmod, "_move_running", lambda: False)
    return tmp_path


def test_location_section_admin_only(client):
    cl, c = client
    _login(cl, 1)
    page = cl.get("/settings").get_data(as_text=True)
    assert "Data location" in page and "Check this folder" in page and "Move now" not in page
    _login(cl, 2)
    assert "Data location" not in cl.get("/settings").get_data(as_text=True)
    assert cl.post("/settings/location", data={"new_folder": "/tmp/x"}, headers=ORIGIN).status_code == 403


def test_location_check_shows_plan_and_changes_nothing(client, scratch_location):
    cl, c = client
    _login(cl, 1)
    dest = scratch_location / "Pictures" / "lib"
    page = cl.post("/settings/location", data={"new_folder": str(dest), "action": "check"},
                   headers=ORIGIN).get_data(as_text=True)
    assert "Move plan:" in page and f"{dest}/organized" in page and "Same disk" in page
    assert "Stop the web app during the move" in page
    assert not dest.exists() and (scratch_location / "data" / "organized").is_dir()
    bad = cl.post("/settings/location", data={"new_folder": "relative/path", "action": "check"},
                  headers=ORIGIN).get_data(as_text=True)
    assert "Use a full path" in bad
    taken = scratch_location / "taken"; (taken / "organized").mkdir(parents=True)
    page = cl.post("/settings/location", data={"new_folder": str(taken), "action": "check"},
                   headers=ORIGIN).get_data(as_text=True)
    assert "can&#39;t be used" in page and "already exists" in page


def test_location_move_needs_confirm_then_starts_mover(client, scratch_location, monkeypatch):
    cl, c = client
    _login(cl, 1)
    monkeypatch.setattr(appmod, "_under_systemd", lambda: True)
    real_run, launched = subprocess.run, []
    def fake_run(cmd, *a, **k):
        if cmd[0] == "systemd-run":
            launched.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return real_run(cmd, *a, **k)
    monkeypatch.setattr(appmod.subprocess, "run", fake_run)
    monkeypatch.setattr(appmod, "LOCATION_LOG", scratch_location / "move.log")
    dest = scratch_location / "Pictures" / "lib"
    page = cl.post("/settings/location", data={"new_folder": str(dest), "action": "move"},
                   headers=ORIGIN).get_data(as_text=True)
    assert "Tick the box" in page and not launched
    page = cl.post("/settings/location", data={"new_folder": str(dest), "action": "move", "confirm": "on"},
                   headers=ORIGIN).get_data(as_text=True)
    assert "Move started" in page and len(launched) == 1
    cmd = launched[0]
    assert cmd[-6:] == ["move", str(dest), "--apply", "--restart-service", "--by", "Admin"]
    assert "--unit=momentwave-move" in cmd and "requested by Admin" in (scratch_location / "move.log").read_text()
    assert c.execute("SELECT detail FROM activity_log WHERE action='settings_change'").fetchone()[0] == \
        f"Data location: move to {dest} started"


def test_dashboard_shows_version(client):
    cl, c = client
    _login(cl, 1)
    page = cl.get("/").get_data(as_text=True)
    assert f"Momentwave {db.config.VERSION}" in page


def test_name_setting(client):
    cl, c = client
    _login(cl, 1)
    assert "<h1>Momentwave</h1>" in cl.get("/").get_data(as_text=True)          # default
    cl.post("/settings", data={"app_name": "  Our   Photos ", "review_meme": "on", "review_text_only": "on",
                               "review_medical": "on"}, headers=ORIGIN)
    page = cl.get("/").get_data(as_text=True)
    assert "<h1>Our Photos</h1>" in page and "<title>Our Photos</title>" in page
    page = cl.post("/settings", data={"app_name": "   "}, headers=ORIGIN).get_data(as_text=True)
    assert "Name: can&#39;t be empty" in page or "Name: can't be empty" in page
    assert settings.get(c, "app_name") == "Our Photos"                        # bad value saved nothing


def test_review_queues_can_be_turned_off(client):
    cl, c = client
    _login(cl, 1)
    cl.post("/settings", data={"app_name": "Momentwave", "review_meme": "on", "review_text_only": "on"}, headers=ORIGIN)
    assert settings.review_categories(c) == ["meme", "text_only"]
    page = cl.get("/").get_data(as_text=True)
    assert 'data-review="meme"' in page and 'data-review="medical"' not in page
    assert cl.get("/review/medical").status_code == 404
    review = cl.get("/review/meme").get_data(as_text=True)
    assert "medical" not in review.split("<h1>")[1].split("</div>")[0] and "text only" in review
