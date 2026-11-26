"""Stage 1: walk the source trees and record every file into the DB.

Read-only with respect to the source files -- never moves, renames, or
modifies anything on disk. Idempotent: original_path is UNIQUE, so rerunning
after new files appear in the source tree only inserts the new rows.
"""
import argparse
import datetime as dt
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
from pipeline.common import db

STAGE_NAME = "01_scan"


def classify_ext(ext: str) -> str:
    ext = ext.lower()
    if ext in config.PHOTO_EXTENSIONS:
        return "photo"
    if ext in config.VIDEO_EXTENSIONS:
        return "video"
    if ext in config.SIDECAR_EXTENSIONS:
        return "sidecar"
    if ext in config.KNOWN_JUNK_EXTENSIONS:
        return "junk"
    return "unresolved"


def iter_files(root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d.lower() not in config.SKIP_DIR_NAMES]
        for name in filenames:
            yield Path(dirpath) / name


def scan_batch_info(path: Path, root: Path) -> tuple[bool, str | None]:
    """(is_historical_scan, family_root) for a source path. Detected purely
    by convention -- pics/historical/<family>/.../foo.jpg -- so a future
    batch needs no new entry anywhere, just dropping it in the right place.
    family_root is the raw folder name right after "historical" (e.g.
    "novak"); not validated against config.KNOWN_FAMILY_ROOTS here since
    an unrecognized one should still work (grouped as its own root, just not
    one the code specifically knows the display name for) rather than
    silently falling out of scan-batch handling entirely."""
    try:
        rel_parts = path.relative_to(root).parts
    except ValueError:
        return False, None
    if len(rel_parts) < 2 or rel_parts[0].lower() != config.HISTORICAL_DIR_NAME:
        return False, None
    return True, rel_parts[1].lower()


def reappeared_file_path(conn, path: Path) -> Path | None:
    """original_path is UNIQUE, so a file showing up again at a path that was
    already imported (and since moved out by organize) used to be ignored
    silently -- even when it's a different photo: Amazon Photos exports reuse
    names like IMG_5291.JPG, and re-downloading an export recreated
    AmazonPhotos(24)/(25) with mostly old photos plus a few new ones.
    Returns the path to import under: unchanged for a never-seen path; None
    (skip) for a re-copy of a photo already imported -- live or deliberately
    deleted, it must not come back; otherwise the file is renamed on disk to
    a free "name (2).ext" and that new path is returned."""
    import hashlib

    row = conn.execute("SELECT current_path FROM files WHERE original_path=?", (str(path),)).fetchone()
    if row is None:
        return path
    if row["current_path"] == str(path):
        return path  # still the same, not-yet-organized file -- INSERT OR IGNORE keeps it as is
    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None
    if conn.execute("SELECT 1 FROM files WHERE sha256=? LIMIT 1", (digest,)).fetchone():
        return None
    n = 2
    while True:
        candidate = path.with_name(f"{path.stem} ({n}){path.suffix}")
        if not candidate.exists() and not conn.execute(
                "SELECT 1 FROM files WHERE original_path=?", (str(candidate),)).fetchone():
            break
        n += 1
    path.rename(candidate)
    print(f"  {path.name} in {path.parent.name}: a different photo than the one imported under this name "
          f"before -- importing it as {candidate.name}", flush=True)
    return candidate


def scan_root(conn, root: Path, only_folder: str | None, sample_n: int | None) -> int:
    count = 0
    batch = 0
    paths = list(iter_files(root))
    if only_folder:
        paths = [p for p in paths if p.parent.name == only_folder]
    if sample_n:
        import random

        random.seed(42)
        paths = random.sample(paths, min(sample_n, len(paths)))

    for path in paths:
        try:
            st = path.stat()
        except OSError as e:
            print(f"  WARN: could not stat {path}: {e}", file=sys.stderr)
            continue

        path = reappeared_file_path(conn, path)
        if path is None:
            continue

        ext = path.suffix.lstrip(".").lower()
        media_type = classify_ext(ext)
        mtime_iso = dt.datetime.fromtimestamp(st.st_mtime).isoformat()
        scan_batch, family_root = scan_batch_info(path, root)

        conn.execute(
            """INSERT OR IGNORE INTO files
               (media_type, original_path, current_path, original_folder_name,
                size_bytes, ext, status, mtime_raw, is_scan_batch, family_root)
               VALUES (?, ?, ?, ?, ?, ?, 'scanned', ?, ?, ?)""",
            (
                media_type,
                str(path),
                str(path),
                path.parent.name,
                st.st_size,
                ext,
                mtime_iso,
                int(scan_batch),
                family_root,
            ),
        )
        count += 1
        batch += 1
        if batch >= 500:
            conn.commit()
            db.stage_progress(conn, STAGE_NAME, count)
            batch = 0
            print(f"  ...{count} files scanned so far ({root.name})", flush=True)
    conn.commit()
    return count


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--only-folder", help="Restrict scan to a single immediate-parent folder name (subset testing)")
    parser.add_argument("--sample-n", type=int, help="Randomly sample N files per root (subset testing)")
    args = parser.parse_args()

    db.init_db()
    with db.get_conn() as conn:
        db.stage_start(conn, STAGE_NAME)
        try:
            total = 0
            for root in (config.SOURCE_PICS, config.SOURCE_VIDEOS):
                print(f"Scanning {root} ...")
                total += scan_root(conn, root, args.only_folder, args.sample_n)
            db.stage_progress(conn, STAGE_NAME, total)
            db.stage_complete(conn, STAGE_NAME)
            print(f"Scan complete: {total} files recorded.")
        except Exception as e:
            db.stage_failed(conn, STAGE_NAME, str(e))
            raise


if __name__ == "__main__":
    main()
