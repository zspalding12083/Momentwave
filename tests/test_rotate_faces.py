"""Rotating a photo moves its face boxes with the pixels -- on a copy of an
image in a temp dir and a throwaway DB, never the live library.

By default the image is random noise (any misplaced crop is obvious); set
ROTATE_TEST_IMAGE=/path/to/photo.jpg (and optionally ROTATE_TEST_BOX="x,y,w,h",
normalized top-left) to check a real photo instead. The original is only read.

Run: python3 -m pytest tests/test_rotate_faces.py
"""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image, ImageChops, ImageStat

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from webapp import photo_edit

_PIL_OPS = {
    "cw": Image.Transpose.ROTATE_270, "ccw": Image.Transpose.ROTATE_90,
    "rot180": Image.Transpose.ROTATE_180, "flip_h": Image.Transpose.FLIP_LEFT_RIGHT,
    "flip_v": Image.Transpose.FLIP_TOP_BOTTOM, "transpose": Image.Transpose.TRANSPOSE,
    "transverse": Image.Transpose.TRANSVERSE,
}


@pytest.fixture
def source(tmp_path):
    real = os.environ.get("ROTATE_TEST_IMAGE")
    if real:
        box = tuple(float(v) for v in os.environ.get("ROTATE_TEST_BOX", "0.1,0.2,0.3,0.15").split(","))
        return Path(real), box
    path = tmp_path / "noise.jpg"
    Image.effect_noise((600, 400), 80).convert("RGB").resize((600, 400)).save(path, quality=95)
    return path, (0.1, 0.2, 0.3, 0.15)


def _crop(img, box):
    iw, ih = img.size
    x, y, w, h = box
    return img.crop((round(x * iw), round(y * ih), round((x + w) * iw), round((y + h) * ih)))


def _diff(a, b):
    b = b.resize(a.size)
    return sum(ImageStat.Stat(ImageChops.difference(a, b)).mean) / 3


def _set_orientation(path, n):
    subprocess.run(["exiftool", "-overwrite_original", f"-Orientation={n}", "-n", str(path)],
                   capture_output=True, check=True)


@pytest.mark.parametrize("orientation", range(1, 9))
@pytest.mark.parametrize("direction", ["cw", "ccw"])
def test_box_follows_pixels(tmp_path, source, orientation, direction):
    src, box = source
    path = tmp_path / f"copy{src.suffix}"
    shutil.copy(src, path)
    _set_orientation(path, orientation)
    with Image.open(path) as img:
        stored = img.convert("RGB")
    expected = _crop(stored, box)

    ops = photo_edit.rotate_photo_file(path, direction)
    assert ops == photo_edit.ORIENTATION_OPS.get(orientation, []) + [direction]
    for op in ops:
        expected = expected.transpose(_PIL_OPS[op])

    new_box = photo_edit.transform_box(*box, ops)
    with Image.open(path) as img:
        rotated = img.convert("RGB")
    good = _diff(expected, _crop(rotated, new_box))
    # The box moved the wrong way (or not at all) would land on other pixels.
    alts = {tuple(round(v, 9) for v in photo_edit.transform_box(*box, alt))
            for alt in (["cw"], ["ccw"], ["rot180"], [])}
    alts.discard(tuple(round(v, 9) for v in new_box))
    wrong = min(_diff(expected, _crop(rotated, alt)) for alt in alts)
    assert good < 6, (good, wrong)
    assert wrong > good * 2, (good, wrong)


def _xmp(path):
    out = json.loads(subprocess.run(["exiftool", "-j", "-G1", "-xmp:all", "-iptc:all", str(path)],
                                    capture_output=True, text=True, check=True).stdout)[0]
    out.pop("SourceFile")
    return out


@pytest.mark.parametrize("direction", ["cw", "ccw"])
def test_rotate_keeps_xmp(tmp_path, source, direction):
    src, _ = source
    path = tmp_path / f"copy{src.suffix}"
    shutil.copy(src, path)
    subprocess.run(["exiftool", "-overwrite_original", "-XMP:Rating=4", "-XMP:Subject=beach",
                    "-XMP:Subject=grandma", "-XMP:Title=Picnic", "-XMP:Description=At the lake",
                    "-IPTC:Keywords=summer", "-XMP-tiff:Orientation#=6", str(path)],
                   capture_output=True, check=True)
    _set_orientation(path, 6)
    before = _xmp(path)

    assert photo_edit.rotate_photo_file(path, direction) is not None

    after = _xmp(path)
    before.pop("XMP-tiff:Orientation")
    assert "XMP-tiff:Orientation" not in after
    assert after == before
    assert after["XMP-xmp:Rating"] == 4
    assert after["XMP-dc:Subject"] == ["beach", "grandma"]
    assert after["IPTC:Keywords"] == "summer"
    assert not list(tmp_path.glob(".rotating-*"))


def test_normalize_keeps_xmp(tmp_path, source):
    src, _ = source
    path = tmp_path / f"copy{src.suffix}"
    shutil.copy(src, path)
    subprocess.run(["exiftool", "-overwrite_original", "-XMP:Rating=2", "-XMP:Subject=boat", str(path)],
                   capture_output=True, check=True)
    _set_orientation(path, 8)
    before = _xmp(path)

    assert photo_edit.normalize_orientation(path)
    assert _xmp(path) == before


def test_transform_box_round_trip():
    box = (0.1, 0.2, 0.3, 0.15)
    for ops in (["cw", "ccw"], ["rot180", "rot180"], ["cw"] * 4, ["transpose", "transpose"]):
        assert photo_edit.transform_box(*box, ops) == pytest.approx(box)


def test_route_moves_faces_and_rewrites_regions(tmp_path, source, monkeypatch):
    import config
    from webapp import auth

    monkeypatch.setattr(config, "ORG_ROOT", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(config, "THUMBS_ROOT", tmp_path / "_thumbs")
    monkeypatch.setattr(config, "FACE_THUMBS_ROOT", tmp_path / "_face_thumbs")
    monkeypatch.setattr(auth.users, "get_user", lambda conn, uid: {"id": 1, "display_name": "test", "is_admin": 1, "password_hash": "x"})
    from webapp.app import app
    from pipeline.common import db

    src, box = source
    path = tmp_path / f"copy{src.suffix}"
    shutil.copy(src, path)
    _set_orientation(path, 6)

    conn = db.connect()
    conn.execute("INSERT INTO files (id, media_type, original_path, current_path, size_bytes, ext, status) "
                 "VALUES (1, 'photo', ?, ?, 0, 'jpg', 'moved')", (str(path), str(path)))
    conn.execute("INSERT INTO faces (id, file_id, source, person_name, region_x, region_y, region_w, region_h) "
                 "VALUES (7, 1, 'embedded_metadata', 'Someone', ?, ?, ?, ?)", box)
    conn.execute("INSERT INTO users (id, username, display_name, password_hash, is_admin) VALUES (1, 'tester', 'Tester', 'x', 1)")
    conn.commit()
    config.FACE_THUMBS_ROOT.mkdir()
    (config.FACE_THUMBS_ROOT / "7.jpg").write_bytes(b"stale")

    client = app.test_client()
    client.environ_base["HTTP_ORIGIN"] = "http://localhost"
    with client.session_transaction() as s:
        s["user_id"] = 1
        s["pw"] = __import__("webapp.users", fromlist=["users"]).password_stamp({"password_hash": "x"})
    assert client.post("/files/1/rotate", json={"direction": "cw"}).get_json() == {"ok": True}

    # The box is on the upright image, so only the turn moves it.
    want = photo_edit.transform_box(*box, ["cw"])
    assert want == pytest.approx((1 - box[1] - box[3], box[0], box[3], box[2]))
    row = conn.execute("SELECT region_x, region_y, region_w, region_h, written_back FROM faces WHERE id=7").fetchone()
    assert tuple(row)[:4] == pytest.approx(want)
    assert row["written_back"] == 1
    assert not (config.FACE_THUMBS_ROOT / "7.jpg").exists()

    out = json.loads(subprocess.run(["exiftool", "-j", "-struct", "-RegionInfo", str(path)],
                                    capture_output=True, text=True, check=True).stdout)[0]
    area = out["RegionInfo"]["RegionList"][0]["Area"]
    assert (float(area["X"]), float(area["Y"])) == pytest.approx((want[0] + want[2] / 2, want[1] + want[3] / 2), abs=1e-6)
    conn.close()
