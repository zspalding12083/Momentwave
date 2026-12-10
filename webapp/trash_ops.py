"""Safe trash/restore for the web review UI.

A "file" as shown in the UI is its primary viewable path: the converted .mp4
for a video that needed conversion, else current_path. Trashing moves BOTH
the primary and (for converted videos) the kept pre-conversion original
together, since leaving a 170GB orphaned original behind would defeat the
point of deleting a duplicate video. Same plan->move->commit ordering as
common/fsops.crash_safe_move: DB says where a file is going before it
physically is, so a crash mid-batch never loses track of anything.
"""
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
from pipeline.common.fsops import unique_dest


def _trash_dest_for(conn, src: Path) -> Path:
    try:
        rel = src.relative_to(config.ORG_ROOT)
    except ValueError:
        rel = Path(src.name)
    if rel.parts and rel.parts[0] == config.TRASH_ROOT.name:
        # Defense in depth: trash_file()'s status guard should already
        # prevent this, but never silently nest trash-inside-trash if it's
        # somehow reached anyway.
        raise RuntimeError(f"refusing to re-trash a path already under trash: {src}")
    return unique_dest(config.TRASH_ROOT / rel, conn)


_PROTECTED_DIRS = {config.PHOTOS_ROOT, config.VIDEOS_ROOT, config.TRASH_ROOT, config.ORG_ROOT}


def _cleanup_if_empty(folder: Path) -> None:
    """Removes `folder` if it's now empty, stopping at the Photos/Videos/
    Trash roots so an event folder that loses its last file doesn't leave a
    dangling empty directory behind (or, worst case, delete organized/ itself)."""
    try:
        while folder not in _PROTECTED_DIRS and folder.is_dir() and not any(folder.iterdir()):
            parent = folder.parent
            folder.rmdir()
            folder = parent
    except OSError:
        pass  # not empty (race with another file landing there) or already gone


# "To-Sort" holding albums for scans stay even when empty, so there's always a place to move
# unsorted prints into. A scan folder named To-Sort comes in as "To Sort" (folder names are
# humanized), so spaces, hyphens, underscores and case don't matter.
HOLDING_ALBUM_RE = re.compile(r"^to[\s_-]*sort", re.I)
HOLDING_ALBUM_SQL = "lower(replace(replace(label, ' ', '-'), '_', '-')) LIKE 'to-sort%'"


def is_holding_album(label) -> bool:
    return bool(label and HOLDING_ALBUM_RE.match(label))


def delete_event_if_empty(conn, event_id) -> bool:
    """Removes empty albums. Deletes the album row (and its now-empty folder) once
    nothing in it is live OR waiting in Trash -- a trashed file keeps its event_id so Restore can put it back, so an
    album only goes away after Trash is emptied (or its last file is moved out). Purged rows are kept for history but
    detached (event_id NULL). Empty albums whose name starts with "To-Sort" stay, as holding albums for scans.
    Removing the row also frees the name, so a new album can reuse it (e.g. 2026_Screenshots)."""
    if event_id is None:
        return False
    e = conn.execute("SELECT id, label, media_type, is_scan_batch FROM events WHERE id=?", (event_id,)).fetchone()
    if not e or is_holding_album(e["label"]):
        return False
    if conn.execute("SELECT 1 FROM files WHERE event_id=? AND status != 'purged' LIMIT 1", (event_id,)).fetchone():
        return False
    conn.execute("UPDATE files SET event_id=NULL WHERE event_id=? AND status='purged'", (event_id,))
    conn.execute("DELETE FROM events WHERE id=?", (event_id,))
    from webapp import activity
    activity.log(conn, "album_delete", None, detail=f"{e['label']} ({e['media_type']}, event {event_id}): removed because it is empty")
    conn.commit()
    root = config.PHOTOS_ROOT if e["media_type"] == "photo" else config.VIDEOS_ROOT
    _cleanup_if_empty(root / e["label"])
    return True


def _move_column(conn, file_id: int, column: str, pre_column: str, src: Path) -> Path:
    dest = _trash_dest_for(conn, src)
    dest.parent.mkdir(parents=True, exist_ok=True)
    conn.execute(f"UPDATE files SET {pre_column}=? WHERE id=?", (str(src), file_id))
    conn.commit()
    src_parent = src.parent
    src.rename(dest)
    _cleanup_if_empty(src_parent)
    conn.execute(f"UPDATE files SET {column}=? WHERE id=?", (str(dest), file_id))
    conn.commit()
    return dest


def _sync_dedup_group_resolution(conn, file_id: int) -> None:
    """A file being trashed/restored can change whether its dedup group
    still has a real duplicate to resolve. Without this, deleting a
    duplicate from anywhere other than the Duplicates page's own resolve
    flow (Browse, Review, bulk delete) left the group listed as unresolved
    forever, even after every member was gone -- trash_file()/restore_file()
    never touched dedup_groups.resolved_at at all outside that one flow.
    Auto-resolves when <=1 live member remains; re-opens a group a restore
    brings back to 2+ live members, since that's a real duplicate again."""
    row = conn.execute("SELECT dedup_group_id FROM files WHERE id=?", (file_id,)).fetchone()
    group_id = row["dedup_group_id"] if row else None
    if not group_id:
        return
    remaining = conn.execute(
        "SELECT COUNT(*) c FROM files WHERE dedup_group_id=? AND status NOT IN ('trashed','purged')",
        (group_id,),
    ).fetchone()["c"]
    resolved_at = conn.execute(
        "SELECT resolved_at FROM dedup_groups WHERE id=?", (group_id,)
    ).fetchone()["resolved_at"]
    if remaining <= 1 and resolved_at is None:
        conn.execute("UPDATE dedup_groups SET resolved_at=datetime('now') WHERE id=?", (group_id,))
        conn.commit()
    elif remaining > 1 and resolved_at is not None:
        conn.execute("UPDATE dedup_groups SET resolved_at=NULL WHERE id=?", (group_id,))
        conn.commit()


def trash_file(conn, file_id: int) -> bool:
    row = conn.execute(
        "SELECT status, current_path, conversion_output_path FROM files WHERE id=?", (file_id,)
    ).fetchone()
    if not row:
        return False
    if row["status"] in ("trashed", "purged"):
        # Already trashed -- a no-op, not a re-trash. Without this guard,
        # calling trash_file twice on the same row would compute a fresh
        # "_trash/<relative-to-ORG_ROOT>" destination from a source path
        # that is now itself under _trash/, nesting it one level deeper
        # every time (this actually happened during development and left
        # ~330 files sitting under organized/_trash/_trash/_trash/...).
        return False

    moved_any = False
    same_path = row["conversion_output_path"] and row["conversion_output_path"] == row["current_path"]
    if row["current_path"]:
        src = Path(row["current_path"])
        if src.exists():
            dest = _move_column(conn, file_id, "current_path", "pre_trash_path", src)
            moved_any = True
            if same_path:
                # conversion_output_path pointed at the exact same physical
                # file (a video needing no conversion) -- keep it mirrored
                # to the new location instead of leaving a dangling pointer
                # to where the file used to be (primary_path() prefers this
                # column, so a stale value here can 404 an otherwise-fine
                # trashed/restored video).
                conn.execute("UPDATE files SET conversion_output_path=? WHERE id=?", (str(dest), file_id))
                conn.commit()
    if row["conversion_output_path"] and not same_path:
        src2 = Path(row["conversion_output_path"])
        if src2.exists():
            _move_column(conn, file_id, "conversion_output_path", "pre_trash_conversion_path", src2)
            moved_any = True

    if moved_any:
        conn.execute("UPDATE files SET status='trashed', updated_at=datetime('now') WHERE id=?", (file_id,))
        conn.commit()
        _sync_dedup_group_resolution(conn, file_id)
        _recount_album(conn, file_id)
    return moved_any


def _recount_album(conn, file_id: int) -> None:
    """Trash/restore change an album's live membership, so refresh its stored
    count and date range (moves already did; trash didn't, which is where the
    health check's "stale file_count" albums came from)."""
    from webapp.move_ops import recompute_event_bounds  # move_ops imports this module

    row = conn.execute("SELECT event_id FROM files WHERE id=?", (file_id,)).fetchone()
    if row and row[0] is not None:
        recompute_event_bounds(conn, row[0])


def restore_file(conn, file_id: int, restore_status: str = "moved") -> bool:
    row = conn.execute(
        "SELECT current_path, conversion_output_path, pre_trash_path, pre_trash_conversion_path "
        "FROM files WHERE id=?",
        (file_id,),
    ).fetchone()
    if not row:
        return False

    same_path = row["conversion_output_path"] and row["conversion_output_path"] == row["current_path"]
    if row["pre_trash_path"] and row["current_path"]:
        trashed = Path(row["current_path"])
        dest = Path(row["pre_trash_path"])
        if trashed.exists():
            dest = unique_dest(dest, conn) if dest.exists() else dest
            dest.parent.mkdir(parents=True, exist_ok=True)
            trashed_parent = trashed.parent
            trashed.rename(dest)
            _cleanup_if_empty(trashed_parent)
            conn.execute(
                "UPDATE files SET current_path=?, pre_trash_path=NULL WHERE id=?", (str(dest), file_id)
            )
            if same_path:
                # see trash_file()'s matching comment -- keep the mirror in sync
                conn.execute("UPDATE files SET conversion_output_path=? WHERE id=?", (str(dest), file_id))

    if row["pre_trash_conversion_path"] and row["conversion_output_path"]:
        trashed2 = Path(row["conversion_output_path"])
        dest2 = Path(row["pre_trash_conversion_path"])
        if trashed2.exists():
            dest2 = unique_dest(dest2, conn) if dest2.exists() else dest2
            dest2.parent.mkdir(parents=True, exist_ok=True)
            trashed2_parent = trashed2.parent
            trashed2.rename(dest2)
            _cleanup_if_empty(trashed2_parent)
            conn.execute(
                "UPDATE files SET conversion_output_path=?, pre_trash_conversion_path=NULL WHERE id=?",
                (str(dest2), file_id),
            )

    conn.execute("UPDATE files SET status=?, updated_at=datetime('now') WHERE id=?", (restore_status, file_id))
    conn.commit()
    _sync_dedup_group_resolution(conn, file_id)
    _recount_album(conn, file_id)
    return True


def purge_file_permanently(conn, file_id: int) -> None:
    row = conn.execute("SELECT current_path, conversion_output_path, event_id FROM files WHERE id=?", (file_id,)).fetchone()
    if not row:
        return
    for col in ("current_path", "conversion_output_path"):
        p = row[col]
        if p and Path(p).exists():
            parent = Path(p).parent
            Path(p).unlink()
            _cleanup_if_empty(parent)
    # Null both path columns out -- leaving them pointing at a now-deleted
    # path is not just stale bookkeeping: for a "same_path" video (needed
    # no conversion, so conversion_output_path == current_path), a *later*
    # unrelated file can legitimately come to occupy that same path string
    # again, and this row's now-purged conversion_output_path would then
    # silently collide with it. /file/<id> has no reason to check status
    # before serving whatever path it finds, so requesting the purged
    # file's id would serve the OTHER (live) file's video instead -- this
    # happened for real: 2 purged rows ended up pointing at a different
    # live file's exact path after a batch purge.
    conn.execute(
        "UPDATE files SET status='purged', current_path=NULL, conversion_output_path=NULL, "
        "updated_at=datetime('now') WHERE id=?",
        (file_id,),
    )
    conn.commit()
    _sync_dedup_group_resolution(conn, file_id)
    delete_event_if_empty(conn, row["event_id"])   # last file of an album purged -> the album goes too


SPLIT_ORIGINAL_MARK = "split_remux_original"   # conversion_action on a trashed row holding a converted video's original


def trash_original_only(conn, file_id: int, reason: str = "remux original") -> int | None:
    """Sends a converted file's ORIGINAL (a video's .mov/.avi, or a photo's .heic) to Trash while the converted
    copy (.mp4 / .jpg, conversion_output_path) stays live. trash_file() can't do this: it trashes
    both files of a row together. The original is split off into a row of its own (status 'trashed',
    pre_trash_path = where it was), so it shows in Trash, Restore brings it back as its own video, and Empty Trash
    purges it like anything else. The live row becomes a plain .mp4 video / .jpg photo (current_path ==
    conversion_output_path, like one that needed no conversion). Used by 07_convert_videos ("Originals after
    conversion" setting) and 05b_convert_heic. Returns the new trashed row's id, or None if there's nothing to split.
    The caller is responsible for checking the .mp4 is a good copy first."""
    import shutil
    from pipeline.common.fsops import sha256_of
    from webapp import activity, thumbnails

    r = conn.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
    if not r or r["status"] in ("trashed", "purged") or not r["current_path"] or not r["conversion_output_path"] \
            or r["current_path"] == r["conversion_output_path"]:
        return None
    orig, mp4 = Path(r["current_path"]), Path(r["conversion_output_path"])
    if not orig.exists() or not mp4.exists() or config.TRASH_ROOT in orig.parents:
        return None
    dest = _trash_dest_for(conn, orig)
    original_path, i = str(orig), 1
    while conn.execute("SELECT 1 FROM files WHERE original_path=?", (original_path,)).fetchone():
        original_path = f"{orig}#{i}"; i += 1
    mp4_sha = sha256_of(mp4)
    with conn:   # one transaction: committed before the file moves; a rerun of the maintenance script finishes it
        conn.execute("UPDATE files SET current_path=?, ext=?, renamed_filename=?, size_bytes=?, sha256=?, "
                     "updated_at=datetime('now') WHERE id=?",
                     (str(mp4), mp4.suffix.lstrip(".").lower(), mp4.name, mp4.stat().st_size, mp4_sha, file_id))
        cur = conn.execute(
            "INSERT INTO files (media_type, original_path, current_path, original_folder_name, size_bytes, sha256, ext, "
            "status, capture_datetime, capture_date_source, mtime_raw, gps_lat, gps_lon, video_codec, audio_codec, "
            "container, duration_seconds, width, height, conversion_action, event_id, renamed_filename, "
            "pre_trash_path, family_root, error_message) "
            "VALUES (?,?,?,?,?,?,?,'trashed',?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (r["media_type"], original_path, str(dest), r["original_folder_name"], orig.stat().st_size, r["sha256"], r["ext"],
             r["capture_datetime"], r["capture_date_source"], r["mtime_raw"], r["gps_lat"], r["gps_lon"],
             r["video_codec"], r["audio_codec"], r["container"], r["duration_seconds"], r["width"], r["height"],
             SPLIT_ORIGINAL_MARK, r["event_id"], orig.name, str(orig), r["family_root"],
             f"original of converted file {file_id} (kept as {mp4.name})"))
        new_id = cur.lastrowid
    dest.parent.mkdir(parents=True, exist_ok=True)
    orig.rename(dest)
    t = thumbnails.thumb_path(file_id)
    if t.exists():
        shutil.copy2(t, thumbnails.thumb_path(new_id))
    activity.log(conn, "trash", new_id, detail=f"{reason} {orig.name} of file {file_id}; {mp4.name} kept")
    return new_id
