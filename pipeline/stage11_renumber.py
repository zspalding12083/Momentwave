"""Compacts the "_N" collision-suffix numbering that unique_dest() appends
when two files render to the same <timestamp>.<ext> name within an event
folder. Over time, as duplicates get deleted or moved out via the web app,
these suffixes develop gaps (e.g. photo.jpg + photo_3.jpg with no _1/_2) --
this renumbers each group back to a tidy, sequential run.

Runs as part of every rescan (see run_pipeline.py), positioned after
organize/convert so it acts on final filenames, and is safe to run
repeatedly: a group already as tightly packed as possible is left untouched.

Only touches files whose renamed_filename matches the pipeline's own
<timestamp>(_N)?.<ext> naming -- never user-created album names or anything
else, since renumbering only makes sense for the auto-generated pattern.

A slot can be permanently unavailable even though nothing in our own group
holds it -- e.g. a file marked status='error' (corrupt/unopenable) is left
on disk untouched but excluded from DONE_STATUSES, so it still occupies its
filename. Desired names are computed accounting for that (skip any name
that exists on disk and isn't one of our own group's current files) so we
never collide with, or silently reuse, a slot something else still holds.
"""
import re
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
from pipeline.common import db
from pipeline.common import settings

STAGE_NAME = "11_renumber"
DONE_STATUSES = ("moved", "converted", "remuxed", "skipped_ok")

# Matches "2019-05-04_11-39-39.jpg" or "2019-05-04_11-39-39_2.jpg" -- the
# pipeline's own capture-date-based naming (see stage05/06 build_filename) --
# in any of the Settings page's "File names" patterns (settings.FILE_NAME_PATTERNS).
_TIMESTAMP_NAME_RE = settings.TIMESTAMP_NAME_RE


def base_key(filename: str):
    m = _TIMESTAMP_NAME_RE.match(filename)
    if not m:
        return None
    stem, _, ext = m.groups()
    return f"{stem}{ext}"


def compute_desired_names(conn, folder: Path, stem: str, ext: str, own_current_names: set, count: int) -> list:
    desired = []
    next_index = 0
    for _ in range(count):
        while True:
            name = f"{stem}{ext}" if next_index == 0 else f"{stem}_{next_index}{ext}"
            next_index += 1
            candidate = folder / name
            # Check the DB too, not just the filesystem -- a row can claim a
            # path whose physical file doesn't exist yet/anymore (this is
            # exactly the bug class that caused real data loss earlier in
            # this project's history: never trust disk-only "is this free").
            claimed_in_db = conn.execute(
                "SELECT 1 FROM files WHERE current_path=? OR conversion_output_path=? LIMIT 1",
                (str(candidate), str(candidate)),
            ).fetchone() is not None
            if name in own_current_names or (not candidate.exists() and not claimed_in_db):
                break
        desired.append(name)
    return desired


def renumber_group(conn, members: list) -> int:
    """members: rows sharing the same (event_id, base timestamp+ext), sorted
    by id for a stable, deterministic order. Returns count actually renamed."""
    stem_ext = base_key(members[0]["renamed_filename"])
    stem, ext = stem_ext.rsplit(".", 1)
    ext = "." + ext
    folder = Path(members[0]["current_path"]).parent
    own_current_names = {Path(r["current_path"]).name for r in members}

    desired_names = compute_desired_names(conn, folder, stem, ext, own_current_names, len(members))
    current_names = [Path(r["current_path"]).name for r in members]
    if current_names == desired_names:
        return 0  # already as tightly packed as it can be

    # Pass 1: move everything to collision-proof temp names first (this also
    # frees up their slots for the desired-name pass below). Update the DB's
    # current_path to the temp location immediately, not just the disk --
    # otherwise a not-yet-processed member's row still claims its OLD
    # (physically-vacated) path, and Pass 2 can hit a false UNIQUE collision
    # assigning that same path to an earlier member (this happened for real:
    # a killed run left exactly this half-migrated state behind).
    temp_paths, temp_conv_paths, same_path_flags = [], [], []
    for r in members:
        src = Path(r["current_path"])
        tmp = folder / f".renumber_tmp_{r['id']}{src.suffix}"
        # A video needing no conversion has conversion_output_path pointing
        # at the exact same physical file as current_path -- not a second,
        # independent file. Renaming src above already moves it; checking
        # csrc.exists() afterward (the old code path) is always False by
        # then, so conversion_output_path silently went stale on every
        # renumber for these videos (found via 3 real "moved" videos whose
        # conversion_output_path pointed at a filename that no longer
        # existed). Mirror it explicitly instead of re-deriving it from a
        # disk check.
        same_path = bool(r["conversion_output_path"]) and r["conversion_output_path"] == r["current_path"]
        same_path_flags.append(same_path)
        src.rename(tmp)
        conn.execute("UPDATE files SET current_path=? WHERE id=?", (str(tmp), r["id"]))
        conn.commit()
        temp_paths.append(tmp)
        ctmp = None
        if same_path:
            conn.execute("UPDATE files SET conversion_output_path=? WHERE id=?", (str(tmp), r["id"]))
            conn.commit()
        elif r["conversion_output_path"]:
            csrc = Path(r["conversion_output_path"])
            if csrc.exists():
                ctmp = folder / f".renumber_tmp_{r['id']}.mp4"
                csrc.rename(ctmp)
                conn.execute("UPDATE files SET conversion_output_path=? WHERE id=?", (str(ctmp), r["id"]))
                conn.commit()
        temp_conv_paths.append(ctmp)

    # Pass 2: temp names -> final desired names. Commit after every single
    # file (not once at the end) so a kill mid-group leaves at most one
    # file needing reconciliation, not the whole group in limbo.
    renamed = 0
    for r, tmp, ctmp, desired, same_path in zip(members, temp_paths, temp_conv_paths, desired_names, same_path_flags):
        dest = folder / desired
        tmp.rename(dest)
        conn.execute(
            "UPDATE files SET current_path=?, renamed_filename=?, updated_at=datetime('now') WHERE id=?",
            (str(dest), desired, r["id"]),
        )
        if same_path:
            # ctmp is the identical file as tmp here (already renamed to
            # dest on the line above) -- mirror the column, don't try to
            # move it a second time.
            conn.execute("UPDATE files SET conversion_output_path=? WHERE id=?", (str(dest), r["id"]))
        elif ctmp:
            cdest = folder / (dest.stem + ".mp4")
            ctmp.rename(cdest)
            conn.execute("UPDATE files SET conversion_output_path=? WHERE id=?", (str(cdest), r["id"]))
        conn.commit()
        renamed += 1
    return renamed


def reconcile_orphaned_temp_files(conn) -> int:
    """Self-heals leftover .renumber_tmp_<id>.<ext> files from a run that
    was killed mid-shuffle (see the incident that motivated this: a rescan
    crashed partway through a group, and the next run's Pass 1 blew up with
    FileNotFoundError because a member's current_path no longer existed --
    its bytes were sitting in a temp file instead). For each orphan: if the
    DB's current_path for that id is free, move it there (completes the
    interrupted rename). If something is already there, only act when the
    content is provably identical (redundant copy -- quarantined, never
    deleted outright); anything else (e.g. a two-file swap, which did
    happen once) is left alone and reported for manual review rather than
    guessed at. Never treats a temp file as a duplicate of itself (that
    exact mistake destroyed two photos in production once already)."""
    import hashlib

    def sha256_of(path: Path) -> str:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()

    orphans = []
    for root in (config.PHOTOS_ROOT, config.VIDEOS_ROOT):
        orphans.extend(root.rglob(".renumber_tmp_*"))
    if not orphans:
        return 0

    healed = 0
    for tmp in orphans:
        try:
            fid = int(tmp.stem.rsplit("_", 1)[-1])
        except ValueError:
            print(f"  WARN: orphaned temp file with unparseable id, left alone: {tmp}", file=sys.stderr)
            continue
        row = conn.execute("SELECT id, current_path FROM files WHERE id=?", (fid,)).fetchone()
        if not row or not row["current_path"]:
            print(f"  WARN: orphaned temp file with no matching DB row, left alone: {tmp}", file=sys.stderr)
            continue
        target = Path(row["current_path"])
        if target == tmp or target.resolve() == tmp.resolve():
            # The DB already correctly tracks this file at its temp location
            # (Pass 1 completed and recorded it, Pass 2 just hasn't run yet) --
            # there is nothing to reconcile. Comparing this file to "itself"
            # as if it were a stray duplicate is exactly the bug that
            # destroyed two photos in production: never treat same-path as
            # a collision to resolve.
            continue
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp.rename(target)
            healed += 1
            continue
        if sha256_of(tmp) == sha256_of(target):
            # target already holds this file's content -- redundant copy, but
            # after the incident above this function never permanently
            # deletes anything itself. Quarantine it for a human to clear.
            quarantine_dir = config.ORG_ROOT / "_renumber_quarantine"
            quarantine_dir.mkdir(parents=True, exist_ok=True)
            tmp.rename(quarantine_dir / tmp.name)
            healed += 1
            continue
        print(f"  WARN: orphaned temp file's target is occupied by different content, "
              f"needs manual review: {tmp} vs {target}", file=sys.stderr)
    return healed


def main():
    with db.get_conn() as conn:
        db.stage_start(conn, STAGE_NAME)
        try:
            healed = reconcile_orphaned_temp_files(conn)
            if healed:
                print(f"  Reconciled {healed} orphaned temp file(s) from a previous interrupted run.")

            rows = conn.execute(
                f"SELECT id, event_id, current_path, conversion_output_path, renamed_filename FROM files "
                f"WHERE status IN {DONE_STATUSES} AND current_path IS NOT NULL AND renamed_filename IS NOT NULL "
                f"ORDER BY event_id, id"
            ).fetchall()

            groups = defaultdict(list)
            for r in rows:
                key = base_key(r["renamed_filename"])
                if key is None:
                    continue
                groups[(r["event_id"], key)].append(dict(r))

            groups_touched = 0
            files_renamed = 0
            for members in groups.values():
                if len(members) < 2:
                    continue
                members.sort(key=lambda r: r["id"])
                n = renumber_group(conn, members)
                if n:
                    groups_touched += 1
                    files_renamed += n

            db.stage_progress(conn, STAGE_NAME, files_renamed)
            db.stage_complete(conn, STAGE_NAME)
            print(f"Renumbering complete: {files_renamed} files renamed across {groups_touched} groups.")
        except Exception as e:
            db.stage_failed(conn, STAGE_NAME, str(e))
            raise


if __name__ == "__main__":
    main()
