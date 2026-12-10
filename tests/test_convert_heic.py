"""Stage 05b (HEIC -> JPEG) on a temp DB and scratch files -- never the live library.

Run: python3 -m pytest tests/test_convert_heic.py
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

pillow_heif = pytest.importorskip("pillow_heif")
from PIL import Image

from pipeline import stage05b_convert_heic as s05b
from pipeline.common import db
from webapp import thumbnails, trash_ops


@pytest.fixture
def lib(tmp_path, monkeypatch):
    org = tmp_path / "org"
    for name, val in [("ORG_ROOT", org), ("TRASH_ROOT", org / "_trash"), ("THUMBS_ROOT", org / "_thumbs"),
                      ("PHOTOS_ROOT", org / "Photos"), ("VIDEOS_ROOT", org / "Videos"), ("DB_PATH", org / "t.db")]:
        monkeypatch.setattr(db.config, name, val)
    album = org / "Photos" / "2020-06-01_Test"
    album.mkdir(parents=True)
    (org / "_thumbs").mkdir()
    db.init_db()
    c = db.connect()
    c.execute("INSERT INTO events (id, media_type, label, label_source, start_datetime, end_datetime) "
              "VALUES (5, 'photo', '2020-06-01_Test', 'auto', 'x', 'x')")
    c.commit()
    yield c, album
    c.close()


def _heic(path: Path, size=(80, 60), orientation=None):
    """A real HEIC with a date and GPS; red left half so rotation is visible."""
    im = Image.new("RGB", size, "blue")
    im.paste((255, 0, 0), (0, 0, size[0] // 2, size[1]))
    pillow_heif.register_heif_opener()
    im.save(path, "HEIF", quality=90)
    tags = ["-DateTimeOriginal=2020:06:01 09:30:00", "-GPSLatitude=44.428", "-GPSLatitudeRef=N",
            "-GPSLongitude=110.588", "-GPSLongitudeRef=W"]
    subprocess.run(["exiftool", "-q", "-overwrite_original", *tags, str(path)], check=True)


def _add(c, fid, path: Path, ext="heic"):
    c.execute("INSERT INTO files (id, media_type, original_path, current_path, size_bytes, ext, status, event_id, "
              "renamed_filename) VALUES (?, 'photo', ?, ?, 1, ?, 'moved', 5, ?)",
              (fid, f"/src/{path.name}", str(path), ext, path.name))
    c.commit()


def _exif(path: Path) -> dict:
    out = subprocess.run(["exiftool", "-j", "-n", "-DateTimeOriginal", "-GPSLatitude", "-GPSLongitude",
                          "-Orientation", str(path)], capture_output=True, text=True, check=True).stdout
    return json.loads(out)[0]


def test_is_heif_reads_header_not_extension(lib, tmp_path):
    _heic(tmp_path / "real.heic")
    Image.new("RGB", (8, 8)).save(tmp_path / "jpeg_inside.heic", "JPEG")
    assert s05b.is_heif(tmp_path / "real.heic")
    assert not s05b.is_heif(tmp_path / "jpeg_inside.heic")
    assert not s05b.is_heif(tmp_path / "missing.heic")


def test_convert_keeps_metadata_and_trashes_heic(lib):
    c, album = lib
    src = album / "2020-06-01_09-30-00.heic"
    _heic(src)
    _add(c, 1, src)

    (row,) = s05b.pending_rows(c)
    dest = s05b.convert_one(c, row)

    assert dest == album / "2020-06-01_09-30-00.jpg" and dest.exists() and not src.exists()
    with Image.open(dest) as im:
        assert im.format == "JPEG" and im.size == (80, 60)
    meta = _exif(dest)
    assert meta["DateTimeOriginal"] == "2020:06:01 09:30:00"
    assert meta["GPSLatitude"] == pytest.approx(44.428) and meta["GPSLongitude"] == pytest.approx(-110.588)
    assert meta.get("Orientation", 1) == 1

    live = c.execute("SELECT * FROM files WHERE id=1").fetchone()
    assert live["current_path"] == live["conversion_output_path"] == str(dest)
    assert live["ext"] == "jpg" and live["status"] == "moved" and (live["width"], live["height"]) == (80, 60)
    old = c.execute("SELECT * FROM files WHERE id != 1").fetchone()
    assert old["media_type"] == "photo" and old["status"] == "trashed" and old["ext"] == "heic"
    assert old["pre_trash_path"] == str(src) and Path(old["current_path"]).exists()
    assert s05b.pending_rows(c) == []                       # idempotent: nothing left to do

    # The trashed HEIC still gets a thumbnail in Trash, and restores to where it was.
    assert thumbnails.ensure_photo_thumbnail(old["id"], old["current_path"]) is not None
    trash_ops.restore_file(c, old["id"])
    assert src.exists()


def test_name_clash_gets_suffix(lib):
    c, album = lib
    src = album / "a.heic"
    _heic(src)
    Image.new("RGB", (8, 8)).save(album / "a.jpg", "JPEG")   # an unrelated photo already called a.jpg
    _add(c, 1, src)
    _add(c, 2, album / "a.jpg", ext="jpg")
    (row,) = s05b.pending_rows(c)
    assert s05b.convert_one(c, row).name == "a_1.jpg"
    assert (album / "a.jpg").stat().st_size < 1000           # untouched


def test_fake_heic_and_trashed_rows_are_left_alone(lib, monkeypatch, capsys):
    c, album = lib
    Image.new("RGB", (8, 8)).save(album / "b.heic", "JPEG")
    _add(c, 1, album / "b.heic")
    monkeypatch.setattr(sys, "argv", ["x"])
    s05b.main()
    assert (album / "b.heic").exists()
    assert c.execute("SELECT conversion_output_path FROM files WHERE id=1").fetchone()[0] is None
    assert "1 named .heic but not HEIC" in capsys.readouterr().out
