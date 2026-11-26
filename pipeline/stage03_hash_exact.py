"""Stage 3: SHA-256 every photo/video for exact-duplicate detection.

Disk-bound (253GB+170GB to read), so a modest process pool avoids thrashing
a single storage device while still using multiple cores for the hashing math.
Idempotent: only processes rows with sha256 IS NULL.
"""
import argparse
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline.common import db
from pipeline.common.fsops import sha256_of

STAGE_NAME = "03_hash_exact"
WORKERS = 6
BATCH_SIZE = 2000


def _hash_one(file_id_path):
    file_id, path = file_id_path
    try:
        return file_id, sha256_of(Path(path)), None
    except OSError as e:
        return file_id, None, str(e)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()

    with db.get_conn() as conn:
        db.stage_start(conn, STAGE_NAME)
        try:
            total = 0
            while True:
                lim = BATCH_SIZE if not args.limit else min(BATCH_SIZE, args.limit - total)
                if lim <= 0:
                    break
                rows = conn.execute(
                    "SELECT id, current_path FROM files "
                    "WHERE sha256 IS NULL AND media_type IN ('photo','video') AND current_path IS NOT NULL "
                    "AND status NOT IN ('error', 'trashed', 'purged') "
                    "LIMIT ?",
                    (lim,),
                ).fetchall()
                if not rows:
                    break

                work = [(r["id"], r["current_path"]) for r in rows]
                with ProcessPoolExecutor(max_workers=WORKERS) as pool:
                    for file_id, sha, err in pool.map(_hash_one, work):
                        if err:
                            conn.execute(
                                "UPDATE files SET status='error', error_message=? WHERE id=?",
                                (f"hash failed: {err}", file_id),
                            )
                        else:
                            conn.execute("UPDATE files SET sha256=? WHERE id=?", (sha, file_id))
                conn.commit()
                total += len(rows)
                db.stage_progress(conn, STAGE_NAME, total)
                print(f"  ...{total} files hashed", flush=True)
            db.stage_complete(conn, STAGE_NAME)
            print(f"Hashing complete: {total} files hashed.")
        except Exception as e:
            db.stage_failed(conn, STAGE_NAME, str(e))
            raise


if __name__ == "__main__":
    main()
