"""Stage 5b: convert real HEIC/HEIF photos to JPEG.

Browsers other than Safari can't show HEIC, and nothing else in the pipeline
(thumbnails, near-duplicate hashes, face detection, description search) can
read it either: without this, HEIC photos sit in the library with blank
thumbnails. Some ".heic" files are really JPEGs inside; those are left alone
(the check reads the file's own header, not its extension).

Runs right after 05_organize_photos, so the photo is already in its album
under its final name. The JPEG goes next to it (same name, .jpg), with the
original's EXIF/XMP (dates, GPS, camera) and color profile. The pixels are
written upright, so Orientation is reset to 1. Then the .jpg becomes the live
photo and the .heic goes to Trash (trash_ops.trash_original_only), where it
stays restorable until Trash is emptied.

Idempotent: only touches live photos whose ext is heic/heif and that have no
conversion yet. A file that fails to convert keeps its HEIC and gets an
error_message, and is retried on the next run.
"""
import argparse
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
from pipeline.common import db
from pipeline.common.fsops import unique_dest

STAGE_NAME = "05b_convert_heic"
JPEG_QUALITY = 95
HEIF_BRANDS = {b"heic", b"heix", b"heim", b"heis", b"hevc", b"hevx", b"mif1", b"msf1"}
SKIP_STATUSES = ("trashed", "purged", "error", "scanned", "metadata_done", "move_planned")


def is_heif(path: Path) -> bool:
    """True when the file really is HEIF (ISO-BMFF 'ftyp' box with a HEIF brand), whatever its extension says."""
    try:
        with open(path, "rb") as f:
            head = f.read(64)
    except OSError:
        return False
    if len(head) < 16 or head[4:8] != b"ftyp":
        return False
    box_len = min(int.from_bytes(head[0:4], "big"), len(head))
    brands = {head[8:12]} | {head[i:i + 4] for i in range(16, box_len - 3, 4)}
    return bool(brands & HEIF_BRANDS)


def convert_to_jpeg(src: Path, dest: Path) -> tuple[int, int]:
    """Writes dest as an upright JPEG with src's metadata and color profile. Returns (width, height).
    Writes to a temp name first, so a crash never leaves a half-written .jpg under the real name."""
    import pillow_heif
    from PIL import Image

    pillow_heif.register_heif_opener()
    tmp = dest.with_name(f".{dest.stem}.converting.jpg")
    try:
        with Image.open(src) as im:   # pillow-heif applies the HEIF rotation/mirror: pixels come out upright
            icc = im.info.get("icc_profile")
            im.convert("RGB").save(tmp, "JPEG", quality=JPEG_QUALITY, icc_profile=icc)
        r = subprocess.run(
            ["exiftool", "-q", "-overwrite_original", "-TagsFromFile", str(src), "-all:all", "-unsafe",
             "--ICC_Profile:all", "-Orientation#=1", str(tmp)],
            capture_output=True, text=True, timeout=60,
        )
        if r.returncode != 0:
            raise RuntimeError(f"exiftool: {r.stderr.strip() or r.returncode}")
        with Image.open(tmp) as check:
            check.load()
            size = check.size
        st = src.stat()
        os.utime(tmp, (st.st_atime, st.st_mtime))
        tmp.rename(dest)
        return size
    finally:
        tmp.unlink(missing_ok=True)


def convert_one(conn, row) -> Path:
    """Converts one photo row and sends its HEIC to Trash. Returns the new .jpg path."""
    from webapp import thumbnails, trash_ops   # webapp imports pipeline.common; import lazily

    src = Path(row["current_path"])
    dest = unique_dest(src.with_suffix(".jpg"), conn)
    width, height = convert_to_jpeg(src, dest)
    with conn:
        conn.execute(
            "UPDATE files SET conversion_action='heic_to_jpg', conversion_output_path=?, width=?, height=?, "
            "error_message=NULL, updated_at=datetime('now') WHERE id=?",
            (str(dest), width, height, row["id"]),
        )
    trash_ops.trash_original_only(conn, row["id"], reason="HEIC original after conversion to JPEG:")
    thumbnails.thumb_path(row["id"]).unlink(missing_ok=True)   # any cached thumb was of the HEIC
    return dest


def pending_rows(conn, limit=None):
    q = (f"SELECT id, current_path FROM files WHERE media_type='photo' AND lower(ext) IN ('heic','heif') "
         f"AND conversion_output_path IS NULL AND current_path IS NOT NULL "
         f"AND status NOT IN ({','.join('?' * len(SKIP_STATUSES))}) ORDER BY id")
    rows = conn.execute(q, SKIP_STATUSES).fetchall()
    rows = [r for r in rows if config.TRASH_ROOT not in Path(r["current_path"]).parents]
    return rows[:limit] if limit else rows


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()

    with db.get_conn() as conn:
        db.stage_start(conn, STAGE_NAME)
        try:
            done = failed = not_heif = 0
            for r in pending_rows(conn, args.limit):
                src = Path(r["current_path"])
                if not src.exists():
                    continue
                if not is_heif(src):
                    not_heif += 1   # a JPEG (or similar) with a .heic name: everything can already read it
                    continue
                try:
                    dest = convert_one(conn, r)
                    done += 1
                    print(f"  {src.name} -> {dest.name}", flush=True)
                except Exception as e:
                    failed += 1
                    conn.execute("UPDATE files SET error_message=? WHERE id=?",
                                 (f"HEIC to JPEG conversion failed: {e}", r["id"]))
                    conn.commit()
                    print(f"  WARN: file {r['id']} ({src.name}) not converted: {e}", file=sys.stderr)
                db.stage_progress(conn, STAGE_NAME, done)
            db.stage_complete(conn, STAGE_NAME)
            print(f"HEIC conversion complete: {done} converted, {failed} failed, "
                  f"{not_heif} named .heic but not HEIC (left as is).")
        except Exception as e:
            db.stage_failed(conn, STAGE_NAME, str(e))
            raise


if __name__ == "__main__":
    main()
