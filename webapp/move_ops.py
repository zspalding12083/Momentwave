"""Moving files between events ("albums") from the Browse page's select
mode -- physically relocates each file into the target event's folder and
updates the DB to match. Same plan-then-move-then-commit ordering as
trash_ops, so a crash mid-batch never loses track of a file: the DB always
says where a file is going before it's physically there.
"""
import datetime as dt
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
from pipeline.common.fsops import unique_dest
from webapp.trash_ops import _cleanup_if_empty, delete_event_if_empty

# Underscores are kept, so typed album names can follow the library's "YYYY-MM-DD_Title" / "YYYY_Title"
# convention (e.g. "2026_Screenshots"). Spaces and punctuation become "-".
_SANITIZE_RE = re.compile(r"[^A-Za-z0-9_]+")


def sanitize_label(name: str) -> str:
    cleaned = _SANITIZE_RE.sub("-", name.strip()).strip("-_")
    return cleaned or "album"


# Only strips characters that are actually unsafe in a folder name (path
# separators, null bytes). Unlike sanitize_label() above -- which collapses
# every non-alphanumeric run to a single dash for a brand-new, freely-typed
# album name -- this preserves the app's own underscore-based naming
# convention (e.g. "2012-10-23_to_2012-10-28_Cape-Cod") so
# renaming an existing album doesn't silently rewrite its whole format.
_RENAME_UNSAFE_RE = re.compile(r"[\/\x00]")


def sanitize_rename_label(name: str) -> str:
    cleaned = _RENAME_UNSAFE_RE.sub("-", name.strip())
    return cleaned or "album"


def create_event(conn, media_type: str, label: str) -> int:
    cur = conn.execute(
        "INSERT INTO events (media_type, label, label_source, start_datetime, end_datetime, file_count) "
        "VALUES (?, ?, 'user_created', datetime('now'), datetime('now'), 0)",
        (media_type, sanitize_label(label)),
    )
    conn.commit()
    return cur.lastrowid


def _move_one_path(conn, file_id: int, column: str, src: Path, dest_dir: Path) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = unique_dest(dest_dir / src.name, conn)
    conn.execute("UPDATE files SET planned_path=? WHERE id=?", (str(dest), file_id))
    conn.commit()
    src_parent = src.parent
    src.rename(dest)
    _cleanup_if_empty(src_parent)
    conn.execute(f"UPDATE files SET {column}=?, planned_path=NULL WHERE id=?", (str(dest), file_id))
    conn.commit()
    return dest


def move_file_to_event(conn, file_id: int, event_id: int) -> bool:
    file_row = conn.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
    event_row = conn.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
    if not file_row or not event_row:
        return False
    if file_row["media_type"] != event_row["media_type"]:
        return False  # never mix photos into a video album or vice versa
    if file_row["event_id"] == event_id:
        return False  # already there

    target_root = config.PHOTOS_ROOT if event_row["media_type"] == "photo" else config.VIDEOS_ROOT
    target_dir = target_root / event_row["label"]

    same_path = file_row["conversion_output_path"] and file_row["conversion_output_path"] == file_row["current_path"]

    new_current_name = None
    if file_row["current_path"]:
        src = Path(file_row["current_path"])
        if src.exists():
            dest = _move_one_path(conn, file_id, "current_path", src, target_dir)
            new_current_name = dest.name
            if same_path:
                # conversion_output_path pointed at this same physical file
                # (a video needing no conversion) -- mirror it to the new
                # location too instead of leaving it pointing at the old,
                # now-vacated path (current_path was already moved above,
                # so re-checking .exists() on the old conversion_output_path
                # value below would always fail and silently skip it).
                conn.execute("UPDATE files SET conversion_output_path=? WHERE id=?", (str(dest), file_id))

    if file_row["conversion_output_path"] and not same_path:
        src2 = Path(file_row["conversion_output_path"])
        if src2.exists():
            _move_one_path(conn, file_id, "conversion_output_path", src2, target_dir)

    conn.execute(
        "UPDATE files SET event_id=?, renamed_filename=?, updated_at=datetime('now') WHERE id=?",
        (event_id, new_current_name or file_row["renamed_filename"], file_id),
    )
    conn.commit()
    delete_event_if_empty(conn, file_row["event_id"])   # moved the last file out -> remove the emptied album
    return True


def rename_event(conn, event_id: int, new_label_raw: str) -> tuple[bool, str]:
    """Renames an album: relocates its physical folder on disk (a single
    atomic directory rename, not a per-file move) and updates every member
    file's current_path/conversion_output_path prefix to match, then the
    event's own label. Returns (True, new_label) on success or (False,
    error_message) on failure -- never partially applies a rename."""
    new_label = sanitize_rename_label(new_label_raw)
    if not new_label:
        return False, "enter a valid name"

    event = conn.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
    if not event:
        return False, "album not found"
    if new_label == event["label"]:
        return True, new_label

    # Check the DB, not just disk -- a colliding label could belong to
    # another event whose own folder name doesn't literally match its label
    # (or one with zero live files, whose folder may not exist at all), so
    # a disk-only check can miss it. Same lesson as fsops.unique_dest.
    collision = conn.execute(
        "SELECT id FROM events WHERE media_type=? AND label=? AND id!=?",
        (event["media_type"], new_label, event_id),
    ).fetchone()
    if collision:
        return False, f'an album named "{new_label}" already exists'

    root = config.PHOTOS_ROOT if event["media_type"] == "photo" else config.VIDEOS_ROOT
    old_dir = root / event["label"]
    new_dir = root / new_label
    if new_dir.exists():
        return False, f'a folder named "{new_label}" already exists on disk'

    if old_dir.exists():
        old_dir.rename(new_dir)

    old_prefix = str(old_dir) + "/"
    new_prefix = str(new_dir) + "/"
    # Every file inside the folder, not just this album's: two albums with the
    # same label share one folder, and the other album's files moved too.
    n = len(old_prefix)
    members = conn.execute(
        "SELECT id, current_path, conversion_output_path FROM files WHERE event_id=? "
        "OR substr(current_path, 1, ?)=? OR substr(conversion_output_path, 1, ?)=?",
        (event_id, n, old_prefix, n, old_prefix),
    ).fetchall()
    for m in members:
        updates = {}
        if m["current_path"] and m["current_path"].startswith(old_prefix):
            updates["current_path"] = new_prefix + m["current_path"][len(old_prefix):]
        if m["conversion_output_path"] and m["conversion_output_path"].startswith(old_prefix):
            updates["conversion_output_path"] = new_prefix + m["conversion_output_path"][len(old_prefix):]
        if updates:
            set_clause = ", ".join(f"{k}=?" for k in updates)
            conn.execute(f"UPDATE files SET {set_clause} WHERE id=?", (*updates.values(), m["id"]))

    conn.execute("UPDATE events SET label=? WHERE id=?", (new_label, event_id))
    conn.commit()
    return True, new_label


DONE_STATUSES = ("moved", "converted", "remuxed", "skipped_ok")


def set_event_date(conn, event_id: int, date_str: str) -> tuple[bool, str]:
    """Moves every live file in an album to the given date -- for old scanned
    photos or albums the pipeline could only guess a date for, where the user
    knows the real date from context (a physical album's cover, a remembered
    event).

    Shifts the whole album by whole days, so each photo keeps its own time
    of day and the album keeps its order. (This used to restamp every photo
    as noon + 1 second apart, throwing away real capture times -- photos
    added to the album later then sorted after the whole restamped block.)
    Files with no date at all go after the dated ones, a second apart. Any
    file that would land on or before the previous one is nudged a second
    later, so the existing order is kept exactly. Writes the new date back
    into each file's own EXIF too, matching writeback_exif_date()'s approach
    in the organize pipeline. Does not rename files -- that would mean
    re-running the full organize/renumber pipeline and is out of scope for
    a manual date correction.
    """
    try:
        base_date = dt.date.fromisoformat(date_str)
    except ValueError:
        return False, "enter a valid date (YYYY-MM-DD)"

    event = conn.execute("SELECT id FROM events WHERE id=?", (event_id,)).fetchone()
    if not event:
        return False, "album not found"

    members = conn.execute(
        f"SELECT id, current_path, capture_datetime FROM files WHERE event_id=? AND status IN {DONE_STATUSES} "
        f"ORDER BY capture_datetime IS NULL, capture_datetime, id",
        (event_id,),
    ).fetchall()
    if not members:
        return False, "no photos in this album"

    _shift_to_date(conn, members, base_date)
    recompute_event_bounds(conn, event_id)
    return True, f"{len(members)} file(s) updated"


def set_files_date(conn, file_ids: list[int], date_str: str) -> tuple[bool, str]:
    """Puts every selected file on the given date, each keeping its own
    time of day, and their order among themselves (unlike set_event_date(),
    which shifts a whole album and so keeps the days between photos too --
    for a hand-picked selection that left photos taken a year apart still a
    year apart)."""
    try:
        base_date = dt.date.fromisoformat(date_str)
    except ValueError:
        return False, "enter a valid date (YYYY-MM-DD)"
    if not file_ids:
        return False, "no files selected"

    marks = ",".join("?" * len(file_ids))
    members = conn.execute(
        f"SELECT id, event_id, current_path, capture_datetime FROM files "
        f"WHERE id IN ({marks}) AND status IN {DONE_STATUSES} "
        f"ORDER BY capture_datetime IS NULL, capture_datetime, id",
        list(file_ids),
    ).fetchall()
    if not members:
        return False, "no photos selected"

    _shift_to_date(conn, members, base_date, same_day=True)
    for event_id in {m["event_id"] for m in members if m["event_id"]}:
        recompute_event_bounds(conn, event_id)
    return True, f"{len(members)} file(s) updated"


# In _shift_to_date(), a dated file more than this far after the previous
# one starts a new cluster. A real album's own day gaps stay well under it;
# a re-save date or an unset camera clock lands months or years away.
_CLUSTER_GAP = dt.timedelta(days=30)


def _shift_to_date(conn, members, base_date: dt.date, same_day: bool = False) -> None:
    """Shared by set_event_date() / set_files_date(); members must be
    ordered by capture_datetime with undated ones last. same_day puts every
    dated file on base_date (keeping its time of day) instead of shifting
    them by whole days.

    Without same_day, dated files are split into clusters wherever two
    consecutive ones are more than _CLUSTER_GAP apart, and each cluster is
    shifted on its own so its first day lands on base_date. (A single shift
    of base_date minus the earliest date left outliers -- e.g. 2011 re-save
    dates in a 2008 album -- untouched whenever any photo already sat on
    base_date, while still marking them user_set.) A cluster keeps its own
    day gaps and order; clusters merge by time of day once shifted."""
    def _parse(value):
        try:
            return dt.datetime.fromisoformat(value) if value else None
        except ValueError:
            return None

    undated_start = dt.datetime.combine(base_date, dt.time(12, 0, 0))
    planned, undated = [], []
    shift = prev_old = None
    for m in members:
        old = _parse(m["capture_datetime"])
        if not old:
            undated.append(m)
            continue
        if same_day:
            new_dt = dt.datetime.combine(base_date, old.time())
        else:
            if prev_old is None or old - prev_old > _CLUSTER_GAP:
                shift = base_date - old.date()
            new_dt = old + shift
        prev_old = old
        planned.append((new_dt, m))
    if not same_day:
        # Stable sort: files within one cluster keep their order.
        planned.sort(key=lambda pair: pair[0])
    planned += [(undated_start + dt.timedelta(seconds=len(planned) + i), m)
                for i, m in enumerate(undated)]

    prev = None
    for new_dt, m in planned:
        if prev and new_dt <= prev:
            new_dt = prev + dt.timedelta(seconds=1)
        prev = new_dt
        conn.execute(
            "UPDATE files SET capture_datetime=?, capture_date_source='user_set', updated_at=datetime('now') "
            "WHERE id=?",
            (new_dt.strftime("%Y-%m-%dT%H:%M:%S"), m["id"]),
        )
        if m["current_path"] and Path(m["current_path"]).exists():
            exif_fmt = new_dt.strftime("%Y:%m:%d %H:%M:%S")
            subprocess.run(
                ["exiftool", "-overwrite_original", f"-AllDates={exif_fmt}", m["current_path"]],
                capture_output=True, timeout=30,
            )
    conn.commit()


def recompute_event_bounds(conn, event_id: int) -> None:
    row = conn.execute(
        # Live files only -- a trashed copy's old date stretched the range
        # (an album could still "end" years later because of deleted copies).
        # COUNT(*) counts every live file (undated ones too -- they showed as missing from the album's
        # count); MIN/MAX already ignore NULL dates.
        f"SELECT MIN(capture_datetime) mn, MAX(capture_datetime) mx, COUNT(*) c "
        f"FROM files WHERE event_id=? AND status IN {DONE_STATUSES}",
        (event_id,),
    ).fetchone()
    if row["mn"]:
        conn.execute(
            "UPDATE events SET start_datetime=?, end_datetime=?, file_count=? WHERE id=?",
            (row["mn"], row["mx"], row["c"], event_id),
        )
        conn.commit()
    else:
        # Emptied album: keep its last date range, but don't leave the old count.
        conn.execute("UPDATE events SET file_count=? WHERE id=?", (row["c"], event_id))
        conn.commit()
