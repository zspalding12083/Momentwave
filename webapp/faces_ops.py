"""Face-tag business logic: naming a cluster of detected faces (or an
already-embedded person), merging/renaming a person, marking a cluster as
background/incidental (ignored, never surfaced again), and writing newly
assigned names back into each photo's own XMP metadata (MWG-RS Region
schema -- the same standard schema this library's own pre-existing Picasa/
Windows Photo Gallery tags already use) so tags travel with the file for
use in other software, per the user's own explicit ask.
"""
import json
import os
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# exiftool spends nearly all its time waiting on its own subprocess, not on
# CPU in this process, so a thread pool (not a process pool -- no need to
# juggle separate DB connections per worker) already gets real parallelism
# out of every core for the part that's actually slow. Capped well below
# nproc since each worker is a whole subprocess -- no reason to be greedier
# than the machine can usefully schedule at once.
_WRITE_BACK_WORKERS = min(8, os.cpu_count() or 4)


def _build_region_payload(conn, file_id: int):
    """DB-only half of a write-back: reads this photo's current named faces
    and returns (path, exiftool_payload) to hand to a worker thread, or
    None if there's nothing to write (missing file / nothing named)."""
    file_row = conn.execute("SELECT current_path, media_type FROM files WHERE id=?", (file_id,)).fetchone()
    if not file_row or not file_row["current_path"] or not Path(file_row["current_path"]).exists():
        return None
    # People on a video (copied from its Live Photo, or tagged by hand) live
    # in the database only -- MWG face regions are a photo format, and
    # rewriting a video's metadata with exiftool isn't worth the risk.
    # None (not "noop") so untag_faces doesn't try to clear regions either.
    if file_row["media_type"] != "photo":
        return None
    path = file_row["current_path"]

    faces = conn.execute(
        "SELECT person_name, region_x, region_y, region_w, region_h FROM faces "
        "WHERE file_id=? AND person_name IS NOT NULL AND ignored=0",
        (file_id,),
    ).fetchall()
    if not faces:
        return "noop"  # nothing named on this photo -- leave existing metadata untouched

    try:
        from PIL import Image, ImageFile
        ImageFile.LOAD_TRUNCATED_IMAGES = True
        with Image.open(path) as img:
            w, h = img.size
    except Exception:
        w = h = None

    region_list = [
        {
            "Type": "Face",
            "Name": f["person_name"],
            # MWG Area X/Y is the center; the DB stores the top-left corner.
            "Area": {"X": f["region_x"] + f["region_w"] / 2, "Y": f["region_y"] + f["region_h"] / 2,
                     "W": f["region_w"], "H": f["region_h"],
                     "Unit": "normalized"},
        }
        for f in faces
    ]
    region_info = {"RegionList": region_list}
    if w and h:
        region_info["AppliedToDimensions"] = {"W": w, "H": h, "Unit": "pixel"}

    return path, {"SourceFile": path, "RegionInfo": region_info}


def _run_exiftool(path_and_payload) -> bool:
    """Pure I/O, no DB access -- safe to run concurrently across threads."""
    path, region_info = path_and_payload
    payload = [{"SourceFile": path, "RegionInfo": region_info["RegionInfo"]}]
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tf:
        json.dump(payload, tf)
        tmp_path = tf.name
    try:
        # -m: without it exiftool skips files with minor XMP damage (e.g. a
        # duplicate property left by Apple Photos) yet still exits 0, so
        # also require that it actually reports the file as updated.
        result = subprocess.run(
            ["exiftool", "-m", "-overwrite_original", f"-j={tmp_path}", path],
            capture_output=True, text=True, timeout=30,
        )
        return result.returncode == 0 and "1 image files updated" in result.stdout + result.stderr
    finally:
        Path(tmp_path).unlink(missing_ok=True)


def write_back_regions_bulk(conn, file_ids) -> int:
    """(Re)writes the complete MWG RegionList for many photos in parallel --
    exiftool's struct writer replaces the whole RegionList at once (never
    appends), so each write always includes every named face currently on
    that photo, not just whichever one just changed. Returns how many
    photos were successfully written. Naming a large cluster used to run
    these one at a time, which for a few hundred faces could take minutes
    with no feedback -- this is the fix for that."""
    jobs = {}
    for fid in file_ids:
        result = _build_region_payload(conn, fid)
        if result and result != "noop":
            jobs[fid] = result

    if not jobs:
        return 0

    written_ids = []
    with ThreadPoolExecutor(max_workers=_WRITE_BACK_WORKERS) as pool:
        futures = {pool.submit(_run_exiftool, payload): fid for fid, payload in jobs.items()}
        for future in futures:
            fid = futures[future]
            if future.result():
                written_ids.append(fid)

    if written_ids:
        q = ",".join("?" * len(written_ids))
        conn.execute(
            f"UPDATE faces SET written_back=1 WHERE file_id IN ({q}) AND person_name IS NOT NULL AND ignored=0",
            written_ids,
        )
        conn.commit()
    return len(written_ids)


def write_back_regions(conn, file_id: int) -> bool:
    """Single-file convenience wrapper around write_back_regions_bulk, for
    call sites that only ever touch one photo (single-face naming, adding a
    manually-drawn face) where parallelism buys nothing."""
    result = _build_region_payload(conn, file_id)
    if result is None:
        return False
    if result == "noop":
        return True  # nothing named on this photo -- leave existing metadata untouched
    return write_back_regions_bulk(conn, [file_id]) == 1


def _clear_file_regions(path: str) -> bool:
    """Removes the MWG face-region block from a photo file -- used when its
    last named face is untagged, so the old name can't come back from the
    file's metadata on a later rescan."""
    result = subprocess.run(
        ["exiftool", "-m", "-overwrite_original", "-XMP-mwg-rs:RegionInfo=", path],
        capture_output=True, text=True, timeout=30,
    )
    return result.returncode == 0


def untag_faces(conn, face_ids, not_a_face: bool = False) -> int:
    """Takes the name off these faces (they stay as unnamed face boxes), or
    with not_a_face hides them entirely (ignored=1, e.g. a box drawn round a
    lamp). cluster_id is cleared too, so naming that cluster later can't put
    the wrong name straight back. Each affected photo's file metadata is
    rewritten to match: remaining names are kept, and if none are left the
    region block is removed. Returns how many faces changed."""
    face_ids = [int(i) for i in face_ids]
    if not face_ids:
        return 0
    q = ",".join("?" * len(face_ids))
    file_ids = [r[0] for r in conn.execute(f"SELECT DISTINCT file_id FROM faces WHERE id IN ({q})", face_ids)]
    extra = ", ignored=1" if not_a_face else ""
    cur = conn.execute(
        f"UPDATE faces SET person_name=NULL, cluster_id=NULL, written_back=0{extra} WHERE id IN ({q})",
        face_ids,
    )
    conn.commit()
    for fid in file_ids:
        result = _build_region_payload(conn, fid)
        if result == "noop":
            row = conn.execute("SELECT current_path FROM files WHERE id=?", (fid,)).fetchone()
            if row and row["current_path"] and Path(row["current_path"]).exists():
                _clear_file_regions(row["current_path"])
        elif result:
            write_back_regions_bulk(conn, [fid])
    return cur.rowcount


def transform_file_regions(conn, file_id: int, ops, face_ids=None) -> int:
    """Moves a photo's face boxes to follow a pixel edit (see
    photo_edit.rotate_photo_file), drops their now-stale cached face
    thumbnails, and rewrites the file's MWG regions to match. face_ids
    limits it to those faces (default: every face on the file). Returns
    how many face rows were moved."""
    from webapp import photo_edit, thumbnails

    if face_ids is None:
        rows = conn.execute(
            "SELECT id, region_x, region_y, region_w, region_h FROM faces WHERE file_id=?", (file_id,)
        ).fetchall()
    else:
        q = ",".join("?" * len(face_ids))
        rows = conn.execute(
            f"SELECT id, region_x, region_y, region_w, region_h FROM faces WHERE file_id=? AND id IN ({q})",
            (file_id, *face_ids),
        ).fetchall()
    for f in rows:
        box = photo_edit.transform_box(f["region_x"], f["region_y"], f["region_w"], f["region_h"], ops)
        conn.execute(
            "UPDATE faces SET region_x=?, region_y=?, region_w=?, region_h=? WHERE id=?", (*box, f["id"])
        )
    conn.commit()
    for f in rows:
        thumbnails.face_thumb_path(f["id"]).unlink(missing_ok=True)
    if rows:
        write_back_regions(conn, file_id)
    return len(rows)


def name_cluster(conn, cluster_id: int, person_name: str) -> int:
    """Assigns a name to every currently-unnamed face in a cluster, then
    writes the tag back into each affected photo's metadata. Returns the
    number of faces named."""
    person_name = person_name.strip()
    if not person_name:
        return 0
    rows = conn.execute(
        "SELECT id, file_id FROM faces WHERE cluster_id=? AND source='detected' AND ignored=0",
        (cluster_id,),
    ).fetchall()
    if not rows:
        return 0
    file_ids = {r["file_id"] for r in rows}
    conn.execute(
        "UPDATE faces SET person_name=?, written_back=0 WHERE cluster_id=? AND source='detected' AND ignored=0",
        (person_name, cluster_id),
    )
    conn.commit()
    write_back_regions_bulk(conn, file_ids)
    return len(rows)


def ignore_cluster(conn, cluster_id: int) -> int:
    """Marks every face in a cluster as ignored (background/incidental
    person) -- it stops showing up in the review queue permanently, and is
    never written to metadata."""
    cur = conn.execute(
        "UPDATE faces SET ignored=1 WHERE cluster_id=? AND source='detected' AND person_name IS NULL",
        (cluster_id,),
    )
    conn.commit()
    return cur.rowcount


def merge_identities(conn, cluster_ids: list[int], person_names: list[str], target_name: str | None) -> dict:
    """Merges any mix of unnamed clusters and already-named people into one
    identity -- for cleaning up duplicates the clustering split apart (same
    person, different cluster) or two names that turned out to be the same
    person. If target_name is given, everything becomes that name (writing
    metadata back to every affected photo); otherwise the clusters merge
    into the first cluster_id and stay unnamed (only meaningful when
    merging 2+ unnamed clusters together, no named people involved)."""
    affected_file_ids: set[int] = set()

    if target_name:
        for name in person_names:
            if name == target_name:
                continue
            rows = conn.execute("SELECT DISTINCT file_id FROM faces WHERE person_name=?", (name,)).fetchall()
            affected_file_ids.update(r["file_id"] for r in rows)
            conn.execute("UPDATE faces SET person_name=?, written_back=0 WHERE person_name=?", (target_name, name))
        for cid in cluster_ids:
            rows = conn.execute(
                "SELECT file_id FROM faces WHERE cluster_id=? AND source='detected' AND ignored=0", (cid,)
            ).fetchall()
            affected_file_ids.update(r["file_id"] for r in rows)
            conn.execute(
                "UPDATE faces SET person_name=?, written_back=0 WHERE cluster_id=? AND source='detected' AND ignored=0",
                (target_name, cid),
            )
        conn.commit()
        write_back_regions_bulk(conn, affected_file_ids)
        return {"named": len(affected_file_ids), "target_name": target_name}

    if len(cluster_ids) < 2:
        return {"merged_clusters": 0}
    target_cluster = cluster_ids[0]
    for cid in cluster_ids[1:]:
        conn.execute("UPDATE faces SET cluster_id=? WHERE cluster_id=?", (target_cluster, cid))
    conn.commit()
    return {"merged_clusters": len(cluster_ids) - 1, "target_cluster": target_cluster}


def rename_person(conn, old_name: str, new_name: str) -> int:
    """Renames a person across every face tagged with their old name
    (embedded or detected alike), then re-writes metadata for every
    affected photo."""
    new_name = new_name.strip()
    if not new_name or new_name == old_name:
        return 0
    rows = conn.execute("SELECT DISTINCT file_id FROM faces WHERE person_name=?", (old_name,)).fetchall()
    conn.execute(
        "UPDATE faces SET person_name=?, written_back=0 WHERE person_name=?",
        (new_name, old_name),
    )
    conn.commit()
    write_back_regions_bulk(conn, [r["file_id"] for r in rows])
    return len(rows)
