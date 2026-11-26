"""Stage 4: report junk/unresolved files (never touched on disk) and link
.aae edit sidecars to their paired photo (so stage 5 can carry them along).
"""
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline.common import db

STAGE_NAME = "04_classify_junk"


def report_junk(conn) -> int:
    rows = conn.execute(
        "SELECT id, ext, media_type FROM files WHERE media_type IN ('junk','unresolved') AND status='scanned'"
    ).fetchall()
    for r in rows:
        reason = "unresolved_extension" if r["media_type"] == "unresolved" else f"known_junk_ext:{r['ext']}"
        conn.execute("INSERT INTO junk_report (file_id, reason) VALUES (?, ?)", (r["id"], reason))
        conn.execute("UPDATE files SET status='junk_reported', updated_at=datetime('now') WHERE id=?", (r["id"],))
    conn.commit()
    return len(rows)


def link_sidecars(conn) -> tuple[int, int]:
    # Retries previously-unmatched sidecars every run (not just new ones) --
    # a photo copied into the library later, or one this stage just hadn't
    # reached yet, can make a match possible on a later pass. Real incident:
    # this used to permanently give up after one attempt, via `id NOT IN
    # (SELECT file_id FROM sidecars)`, leaving genuinely-matchable sidecars
    # orphaned in the source tree forever.
    sidecar_rows = conn.execute(
        "SELECT f.id, f.original_path, f.original_folder_name FROM files f "
        "LEFT JOIN sidecars s ON s.file_id = f.id "
        "WHERE f.media_type='sidecar' AND f.status NOT IN ('purged','source_missing') "
        "AND (s.file_id IS NULL OR s.paired_file_id IS NULL)"
    ).fetchall()
    if not sidecar_rows:
        return 0, 0

    photo_rows = conn.execute("SELECT id, original_path, original_folder_name FROM files WHERE media_type='photo'").fetchall()
    photo_by_folder_stem: dict[tuple[str, str], int] = {}
    photo_by_stem: dict[str, list[int]] = defaultdict(list)
    for pr in photo_rows:
        stem = Path(pr["original_path"]).stem.lower()
        photo_by_folder_stem[(pr["original_folder_name"], stem)] = pr["id"]
        photo_by_stem[stem].append(pr["id"])

    linked = 0
    unmatched = 0
    for sr in sidecar_rows:
        stem = Path(sr["original_path"]).stem.lower()
        # Prefer an exact same-folder match (the common case: sidecar sits
        # right next to its photo); fall back to a library-wide stem match
        # only when it's unambiguous -- a copied-elsewhere .aae (e.g. into a
        # "new pics 2" backup folder without its original photo) can still
        # be paired this way, but we won't guess between multiple same-stem
        # candidates from different folders.
        paired_id = photo_by_folder_stem.get((sr["original_folder_name"], stem))
        if paired_id is None:
            candidates = photo_by_stem.get(stem, [])
            if len(candidates) == 1:
                paired_id = candidates[0]
        # No UNIQUE constraint on sidecars.file_id to ON CONFLICT against --
        # update the existing row if a prior (unmatched) attempt left one.
        existing = conn.execute("SELECT id FROM sidecars WHERE file_id=?", (sr["id"],)).fetchone()
        if existing:
            conn.execute("UPDATE sidecars SET paired_file_id=? WHERE file_id=?", (paired_id, sr["id"]))
        else:
            conn.execute("INSERT INTO sidecars (file_id, paired_file_id) VALUES (?, ?)", (sr["id"], paired_id))
        if paired_id:
            linked += 1
        else:
            unmatched += 1
            already_reported = conn.execute(
                "SELECT 1 FROM junk_report WHERE file_id=? AND reason='sidecar_no_matching_photo'", (sr["id"],)
            ).fetchone()
            if not already_reported:
                conn.execute(
                    "INSERT INTO junk_report (file_id, reason) VALUES (?, 'sidecar_no_matching_photo')",
                    (sr["id"],),
                )
    conn.commit()
    return linked, unmatched


def drop_missing_junk(conn) -> int:
    """Junk/unresolved files are never moved by the pipeline, so if one is
    gone from disk it was deleted or moved outside the app. Checked every
    rescan so the Junk list and dashboard count track what's really there
    (status 'source_missing' is excluded from both); the row is kept."""
    rows = conn.execute(
        "SELECT id, current_path FROM files "
        "WHERE media_type IN ('junk','unresolved') AND status='junk_reported'"
    ).fetchall()
    dropped = 0
    for r in rows:
        if not r["current_path"] or not Path(r["current_path"]).exists():
            conn.execute(
                "UPDATE files SET status='source_missing', updated_at=datetime('now') WHERE id=?", (r["id"],)
            )
            dropped += 1
    conn.commit()
    return dropped


def main():
    with db.get_conn() as conn:
        db.stage_start(conn, STAGE_NAME)
        try:
            junk_count = report_junk(conn)
            dropped = drop_missing_junk(conn)
            linked, unmatched = link_sidecars(conn)
            total = junk_count + linked + unmatched
            db.stage_progress(conn, STAGE_NAME, total)
            db.stage_complete(conn, STAGE_NAME)
            print(f"Junk/sidecar pass complete: {junk_count} junk/unresolved reported, "
                  f"{linked} sidecars linked, {unmatched} sidecars unmatched, "
                  f"{dropped} junk entries dropped (file no longer on disk).")
        except Exception as e:
            db.stage_failed(conn, STAGE_NAME, str(e))
            raise


if __name__ == "__main__":
    main()
