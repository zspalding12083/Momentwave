"""Stage 18: refreshes every album's stored file_count and start/end dates
from its live files (move_ops.recompute_event_bounds), touching only albums
whose stored values differ.

The album pages count live files on the fly, but events.file_count and the
date range are stored. They drifted whenever files left an album by a path
that didn't recount: trashing/restoring (fixed in trash_ops too), purges,
maintenance scripts, and stage-08 imports into existing albums. The year
health check kept reporting them as "stale file_count"; this keeps them
right after every rescan.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline.common import db
from webapp.move_ops import DONE_STATUSES, recompute_event_bounds

STAGE_NAME = "18_recount_albums"


def main():
    conn = db.connect()
    stale = conn.execute(
        f"""
        SELECT e.id FROM events e
        LEFT JOIN (
            SELECT event_id, COUNT(*) c, MIN(capture_datetime) mn, MAX(capture_datetime) mx
            FROM files
            WHERE event_id IS NOT NULL AND capture_datetime IS NOT NULL AND status IN {DONE_STATUSES}
            GROUP BY event_id
        ) l ON l.event_id = e.id
        WHERE e.file_count != COALESCE(l.c, 0)
           OR (l.c IS NOT NULL AND (e.start_datetime != l.mn OR e.end_datetime != l.mx))
        """
    ).fetchall()
    for (event_id,) in stale:
        recompute_event_bounds(conn, event_id)
    print(f"Album recount complete: {len(stale)} album(s) refreshed.")


if __name__ == "__main__":
    main()
