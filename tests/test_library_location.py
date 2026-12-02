"""tools/library_location.py on a scratch library -- never the live one.

Run: python3 -m pytest tests/test_library_location.py
"""
import sqlite3
import subprocess
import sys
from pathlib import Path

CODE = Path(__file__).resolve().parent.parent
RUN = ("import importlib.util, sys; sys.argv = ['library_location.py'] + sys.argv[1:]; "
       "spec = importlib.util.spec_from_file_location('L', 'tools/library_location.py'); "
       "L = importlib.util.module_from_spec(spec); spec.loader.exec_module(L); "
       "L.web_app_running = lambda: False; L.main()")


def run(env_file, *args):
    import os
    env = dict(os.environ, MOMENTWAVE_SETTINGS=str(env_file))
    for k in ("MOMENTWAVE_HOME", "MOMENTWAVE_LIBRARY", "MOMENTWAVE_SOURCE_PICS", "MOMENTWAVE_SOURCE_VIDEOS",
              "MOMENTWAVE_DB", "MOMENTWAVE_CHECKSUM_DB", "MOMENTWAVE_LOG", "MOMENTWAVE_SERVICE"):
        env.pop(k, None)
    return subprocess.run([sys.executable, "-c", RUN, *args], cwd=CODE, env=env, capture_output=True, text=True)


def make_library(base: Path):
    data = base / "old_place" / "old_lib"
    org, pics, vids = data / "organized", data / "pics", data / "videos"
    for d in (org / "Photos" / "2015_Album", pics / "in", vids):
        d.mkdir(parents=True)
    photo = org / "Photos" / "2015_Album" / "a.jpg"
    photo.write_bytes(b"jpeg")
    c = sqlite3.connect(org / "media_library.db")
    c.executescript("""
        CREATE TABLE files (id INTEGER PRIMARY KEY, status TEXT, original_path TEXT, current_path TEXT,
            conversion_output_path TEXT, pre_trash_path TEXT, pre_trash_conversion_path TEXT, planned_path TEXT);
        CREATE TABLE activity_log (id INTEGER PRIMARY KEY, ts TEXT DEFAULT (datetime('now')), action TEXT,
            file_id INTEGER, detail TEXT, user_name TEXT);""")
    c.execute("INSERT INTO files VALUES (1,'moved',?,?,NULL,NULL,NULL,NULL)", (f"{pics}/in/a.jpg", str(photo)))
    # decoy: shares a prefix only through LIKE's "_" wildcard (old_libX vs old_lib/)
    c.execute("INSERT INTO files VALUES (2,'moved','/elsewhere/old_libX/b.jpg','/elsewhere/old_libX/b.jpg',NULL,NULL,NULL,NULL)")
    c.execute("INSERT INTO activity_log (id, detail) VALUES (1, ?)", (f"moved {photo} to Trash",))
    c.commit(); c.close()
    k = sqlite3.connect(org / "file_checksums.db")
    k.executescript("CREATE TABLE checksums (file_id INTEGER, role TEXT, path TEXT); CREATE TABLE problems (id INTEGER, path TEXT);")
    k.execute("INSERT INTO checksums VALUES (1,'main',?)", (str(photo),)); k.commit(); k.close()
    env = base / "settings.env"
    env.write_text(f"# my settings\nMOMENTWAVE_SOURCE_PICS={pics}\nMOMENTWAVE_SOURCE_VIDEOS={vids}\n"
                   f"MOMENTWAVE_LIBRARY={org}\nMOMENTWAVE_PORT=8421\n")
    return data, env


def read_env(env):
    return dict(l.split("=", 1) for l in env.read_text().splitlines() if l and not l.startswith("#"))


def test_move_same_disk(tmp_path):
    data, env = make_library(tmp_path)
    dest = tmp_path / "Pictures" / "family"
    dry = run(env, "move", str(dest))
    assert dry.returncode == 0, dry.stderr
    assert "Dry run" in dry.stdout and (data / "organized").is_dir() and not dest.exists() or not (dest / "organized").exists()
    r = run(env, "move", str(dest), "--apply", "--by", "Admin")
    assert r.returncode == 0, r.stdout + r.stderr
    assert not (data / "organized").exists() and (dest / "organized" / "Photos" / "2015_Album" / "a.jpg").exists()
    c = sqlite3.connect(dest / "organized" / "media_library.db")
    assert c.execute("SELECT current_path, original_path FROM files WHERE id=1").fetchone() == (
        f"{dest}/organized/Photos/2015_Album/a.jpg", f"{dest}/pics/in/a.jpg")
    assert c.execute("SELECT current_path FROM files WHERE id=2").fetchone()[0] == "/elsewhere/old_libX/b.jpg"
    assert str(dest) in c.execute("SELECT detail FROM activity_log WHERE id=1").fetchone()[0]
    assert c.execute("SELECT action, detail, user_name FROM activity_log WHERE id=2").fetchone() == (
        "settings_change", f"Data location: {data} -> {dest}", "Admin")
    k = sqlite3.connect(dest / "organized" / "file_checksums.db")
    assert k.execute("SELECT path FROM checksums").fetchone()[0] == f"{dest}/organized/Photos/2015_Album/a.jpg"
    assert read_env(env) == {"MOMENTWAVE_LIBRARY": f"{dest}/organized", "MOMENTWAVE_SOURCE_PICS": f"{dest}/pics",
                             "MOMENTWAVE_SOURCE_VIDEOS": f"{dest}/videos", "MOMENTWAVE_PORT": "8421"}
    assert env.read_text().startswith("# my settings\n")          # other lines and comments kept
    assert list((dest / "organized").glob("media_library.db.bak-*-before-move"))
    chk = run(env, "check")
    assert "1 of 2 randomly sampled" in chk.stdout and "missing: /elsewhere/old_libX/b.jpg" in chk.stdout  # only the decoy


def test_move_refuses_existing_target(tmp_path):
    data, env = make_library(tmp_path)
    (tmp_path / "new" / "organized").mkdir(parents=True)
    r = run(env, "move", str(tmp_path / "new"), "--apply")
    assert r.returncode != 0 and "already exists" in r.stderr
    assert (data / "organized" / "media_library.db").exists()


def test_rewrite_after_copy(tmp_path):
    """New computer: data copied by hand to a different path; settings.env still has the old paths."""
    data, env = make_library(tmp_path)
    new = tmp_path / "newhome" / "library"
    new.parent.mkdir()
    data.rename(new)
    r = run(env, "rewrite", str(data), str(new), "--apply")
    assert r.returncode == 0, r.stdout + r.stderr
    c = sqlite3.connect(new / "organized" / "media_library.db")
    assert c.execute("SELECT current_path FROM files WHERE id=1").fetchone()[0] == f"{new}/organized/Photos/2015_Album/a.jpg"
    assert read_env(env)["MOMENTWAVE_LIBRARY"] == f"{new}/organized"
    assert run(env, "check").stdout.count("BAD database") == 0
