"""Crash-safe same-filesystem move/rename helpers.

Protocol per file:
  1. Compute final destination (resolving name collisions).
  2. UPDATE files SET status='move_planned', planned_path=<dest> WHERE id=?; COMMIT.
  3. os.rename(current_path, dest).
  4. UPDATE files SET status=<new_status>, current_path=<dest>, planned_path=NULL; COMMIT.

If the process is killed between 2 and 4, `reconcile_stuck_moves` (run at the
start of every organize/convert stage before processing new rows) inspects
each 'move_planned' row and finishes or retries deterministically by checking
which of the old/new paths actually exists on disk -- it never guesses.
"""
import hashlib
import sqlite3
from pathlib import Path


def sha256_of(path: Path, chunk_size: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(chunk_size), b""):
            h.update(chunk)
    return h.hexdigest()


def _path_claimed_in_db(conn: sqlite3.Connection, path: Path) -> bool:
    row = conn.execute(
        "SELECT 1 FROM files WHERE current_path=? OR conversion_output_path=? LIMIT 1",
        (str(path), str(path)),
    ).fetchone()
    return row is not None


def unique_dest(dest: Path, conn: sqlite3.Connection | None = None) -> Path:
    """Appends _1, _2, ... before the extension until `dest` is free.

    Checking only the filesystem (dest.exists()) is not enough: a DB row can
    already claim a path whose physical file doesn't currently exist (e.g.
    left over from an earlier interrupted operation, or simply a file that
    hasn't been moved into place yet) -- writing there anyway means a later
    UPDATE hits the current_path UNIQUE constraint, and the physical rename
    has often *already happened* by then, leaving a file on disk with no
    correct DB record. This bit us more than once. Pass `conn` wherever one
    is available so both checks run; omit it only for paths that are known
    not to be DB-tracked (e.g. non-database temp/quarantine files).
    """
    def is_free(p: Path) -> bool:
        if p.exists():
            return False
        if conn is not None and _path_claimed_in_db(conn, p):
            return False
        return True

    if is_free(dest):
        return dest
    stem, suffix = dest.stem, dest.suffix
    i = 1
    while True:
        candidate = dest.with_name(f"{stem}_{i}{suffix}")
        if is_free(candidate):
            return candidate
        i += 1


def crash_safe_move(conn: sqlite3.Connection, file_id: int, current_path: Path, dest_path: Path, final_status: str) -> Path:
    """Moves current_path -> dest_path (creating parent dirs), updating the DB
    before and after per the protocol above. Returns the actual path used."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)

    conn.execute(
        "UPDATE files SET status='move_planned', planned_path=?, updated_at=datetime('now') WHERE id=?",
        (str(dest_path), file_id),
    )
    conn.commit()

    current_path.rename(dest_path)

    conn.execute(
        "UPDATE files SET status=?, current_path=?, planned_path=NULL, updated_at=datetime('now') WHERE id=?",
        (final_status, str(dest_path), file_id),
    )
    conn.commit()
    return dest_path


def reconcile_stuck_moves(conn: sqlite3.Connection, resume_status: str) -> int:
    """Finds rows left at status='move_planned' by a killed previous run and
    resolves them deterministically:
      - planned_path exists on disk, old current_path doesn't -> move succeeded,
        just finish the DB update.
      - old current_path still exists -> move never happened, reset to
        `resume_status` so the stage recomputes and retries it fresh.
      - neither exists -> genuinely lost track; flag as error for manual review,
        never guess.
    Returns the number of rows reconciled.
    """
    rows = conn.execute(
        "SELECT id, current_path, planned_path FROM files WHERE status='move_planned'"
    ).fetchall()
    count = 0
    for r in rows:
        old_path = Path(r["current_path"]) if r["current_path"] else None
        planned = Path(r["planned_path"]) if r["planned_path"] else None

        old_exists = old_path is not None and old_path.exists()
        new_exists = planned is not None and planned.exists()

        if new_exists and not old_exists:
            conn.execute(
                "UPDATE files SET status='moved', current_path=?, planned_path=NULL, updated_at=datetime('now') WHERE id=?",
                (str(planned), r["id"]),
            )
        elif old_exists and not new_exists:
            conn.execute(
                "UPDATE files SET status=?, planned_path=NULL, updated_at=datetime('now') WHERE id=?",
                (resume_status, r["id"]),
            )
        else:
            conn.execute(
                "UPDATE files SET status='error', error_message=?, planned_path=NULL, updated_at=datetime('now') WHERE id=?",
                (f"reconcile ambiguous: old_exists={old_exists} new_exists={new_exists}", r["id"]),
            )
        count += 1
    conn.commit()
    return count
