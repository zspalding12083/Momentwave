"""Stage 5: move photos (and their paired .aae sidecars) into
organized/Photos/<event label>/<date-based filename>.

Runs after event clustering, so event_id is already known and each file
moves directly to its final home in one step. Crash-safe via
common/fsops.crash_safe_move; idempotent via the 'metadata_done' -> 'moved'
status gate plus reconcile_stuck_moves for anything left mid-move by a
previous killed run.
"""
import argparse
import datetime as dt
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
from pipeline.common import db
from pipeline.common import settings
from pipeline.common.fsops import crash_safe_move, reconcile_stuck_moves, unique_dest

STAGE_NAME = "05_organize_photos"


def build_filename(capture_datetime: str | None, original_path: str, ext: str, pattern: str = "dashed") -> str:
    """pattern: the Settings page's "File names" choice (pipeline/common/settings.py FILE_NAME_PATTERNS)."""
    if capture_datetime:
        cdt = dt.datetime.fromisoformat(capture_datetime)
        return f"{settings.file_stem(pattern, cdt)}.{ext.lower()}"
    stem = Path(original_path).stem
    return f"unknown_{stem}.{ext.lower()}"


def writeback_exif_date(path: Path, capture_datetime: str) -> None:
    cdt = dt.datetime.fromisoformat(capture_datetime)
    exif_fmt = cdt.strftime("%Y:%m:%d %H:%M:%S")
    subprocess.run(
        ["exiftool", "-overwrite_original", f"-AllDates={exif_fmt}", str(path)],
        capture_output=True, timeout=30,
    )


def move_sidecar(conn, photo_file_id: int, dest_photo_path: Path) -> None:
    row = conn.execute(
        "SELECT f.id, f.current_path FROM sidecars s JOIN files f ON f.id = s.file_id "
        "WHERE s.paired_file_id = ? AND f.current_path IS NOT NULL",
        (photo_file_id,),
    ).fetchone()
    if not row:
        return
    sidecar_path = Path(row["current_path"])
    dest = unique_dest(dest_photo_path.with_suffix(sidecar_path.suffix), conn)
    crash_safe_move(conn, row["id"], sidecar_path, dest, final_status="moved")


def reconcile_orphaned_sidecars(conn) -> int:
    """move_sidecar() only moves a .aae/.xmp sidecar at the exact moment its
    paired photo is organized in THIS run's batch. If the sidecars-table
    link was created in a later rescan than the one that already moved the
    photo (real gap: sidecar linking is stage 4, but a photo already at
    status='moved' never appears in this stage's own query again), the
    sidecar is left behind in the source tree forever -- nothing ever
    revisits it. This sweeps that gap on every run so it self-heals."""
    rows = conn.execute(
        "SELECT s.file_id AS sidecar_id, sc.current_path AS sidecar_path, pf.current_path AS photo_path "
        "FROM sidecars s "
        "JOIN files sc ON sc.id = s.file_id "
        "JOIN files pf ON pf.id = s.paired_file_id "
        "WHERE sc.status='scanned' AND sc.current_path IS NOT NULL AND pf.current_path IS NOT NULL"
    ).fetchall()
    healed = 0
    for r in rows:
        photo_path = Path(r["photo_path"])
        sidecar_path = Path(r["sidecar_path"])
        if not photo_path.exists() or not sidecar_path.exists():
            continue  # paired photo isn't actually there (trashed/purged/error) -- leave for manual review
        dest = unique_dest(photo_path.with_suffix(sidecar_path.suffix), conn)
        crash_safe_move(conn, r["sidecar_id"], sidecar_path, dest, final_status="moved")
        conn.commit()
        healed += 1
    return healed


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()

    with db.get_conn() as conn:
        name_pattern = settings.get(conn, "file_name_pattern")   # Settings page "File names"
        db.stage_start(conn, STAGE_NAME)
        try:
            reconciled = reconcile_stuck_moves(conn, resume_status="metadata_done")
            if reconciled:
                print(f"  Reconciled {reconciled} stuck moves from a previous run.")

            healed = reconcile_orphaned_sidecars(conn)
            if healed:
                print(f"  Reconciled {healed} orphaned sidecar file(s) whose paired photo had already moved.")

            total = 0
            batch_size = 500
            while True:
                lim = batch_size if not args.limit else min(batch_size, args.limit - total)
                if lim <= 0:
                    break
                rows = conn.execute(
                    "SELECT f.id, f.current_path, f.ext, f.capture_datetime, f.capture_date_source, "
                    "  f.is_scan_batch, f.family_root, e.label "
                    "FROM files f JOIN events e ON e.id = f.event_id "
                    "WHERE f.media_type='photo' AND f.status='metadata_done' "
                    "LIMIT ?",
                    (lim,),
                ).fetchall()
                if not rows:
                    break

                for r in rows:
                    src = Path(r["current_path"])
                    filename = build_filename(r["capture_datetime"], r["current_path"], r["ext"], name_pattern)
                    if r["is_scan_batch"]:
                        family_dir = (r["family_root"] or "unsorted").title()
                        dest_dir = config.HISTORICAL_ROOT / family_dir / r["label"]
                    else:
                        dest_dir = config.PHOTOS_ROOT / r["label"]
                    dest = unique_dest(dest_dir / filename, conn)
                    try:
                        final_path = crash_safe_move(conn, r["id"], src, dest, final_status="moved")
                        conn.execute(
                            "UPDATE files SET renamed_filename=? WHERE id=?",
                            (final_path.name, r["id"]),
                        )
                        # Never for scan-batch files: file_mtime there is
                        # scan date, and writing that into DateTimeOriginal
                        # would permanently mislabel a decades-old photo as
                        # having been taken the day it went through a
                        # scanner -- worse than just leaving it undated.
                        if r["capture_date_source"] == "file_mtime" and not r["is_scan_batch"]:
                            writeback_exif_date(final_path, r["capture_datetime"])
                        # The photo itself is already safely in place by now --
                        # a sidecar that can't be moved (deleted or missing
                        # from the source) must not mark the *photo* as
                        # errored and pull it out of the library, which is
                        # what this used to do (100 healthy photos).
                        try:
                            move_sidecar(conn, r["id"], final_path)
                        except OSError as e:
                            print(f"  WARN: sidecar for file {r['id']} not moved: {e}", file=sys.stderr)
                        conn.commit()
                    except OSError as e:
                        conn.execute(
                            "UPDATE files SET status='error', error_message=? WHERE id=?",
                            (str(e), r["id"]),
                        )
                        conn.commit()

                total += len(rows)
                db.stage_progress(conn, STAGE_NAME, total)
                print(f"  ...{total} photos organized", flush=True)

            db.stage_complete(conn, STAGE_NAME)
            print(f"Photo organization complete: {total} photos processed.")
        except Exception as e:
            db.stage_failed(conn, STAGE_NAME, str(e))
            raise


if __name__ == "__main__":
    main()
