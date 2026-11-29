"""Stage 6: move videos into organized/Videos/<event label>/<date-based filename>,
keeping their original extension for now -- stage 7 decides the final container
(.mp4) once it inspects codecs, so extension normalization happens there to
avoid a two-step rename.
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
from pipeline.stage05_organize_photos import build_filename, writeback_exif_date

STAGE_NAME = "06_organize_videos"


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
                    "WHERE f.media_type='video' AND f.status='metadata_done' "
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
                        dest_dir = config.VIDEOS_ROOT / r["label"]
                    dest = unique_dest(dest_dir / filename, conn)
                    try:
                        final_path = crash_safe_move(conn, r["id"], src, dest, final_status="moved")
                        conn.execute(
                            "UPDATE files SET renamed_filename=? WHERE id=?",
                            (final_path.name, r["id"]),
                        )
                        if r["capture_date_source"] == "file_mtime" and not r["is_scan_batch"]:
                            writeback_exif_date(final_path, r["capture_datetime"])
                        conn.commit()
                    except OSError as e:
                        conn.execute(
                            "UPDATE files SET status='error', error_message=? WHERE id=?",
                            (str(e), r["id"]),
                        )
                        conn.commit()

                total += len(rows)
                db.stage_progress(conn, STAGE_NAME, total)
                print(f"  ...{total} videos organized", flush=True)

            db.stage_complete(conn, STAGE_NAME)
            print(f"Video organization complete: {total} videos processed.")
        except Exception as e:
            db.stage_failed(conn, STAGE_NAME, str(e))
            raise


if __name__ == "__main__":
    main()
