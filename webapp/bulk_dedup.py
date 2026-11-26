"""Bulk-resolves every unresolved *exact* duplicate group in one pass: for
each group, keeps one copy (see pick_keeper()) and trashes the rest.

Safe specifically because every member of an "exact" group shows the same
picture -- byte-for-byte identical files (matched by SHA-256), or copies
whose decoded pixels are identical and only their metadata differs (an
embedded colour profile, GPS, dates; see 09_dedup_near's
promote_pixel_identical_groups()), or -- exact_kind 'resaved' -- the same
picture where some copies are smaller or re-compressed
(promote_resaved_groups()). Either way the picture itself can't be lost:
the keeper is the copy with the user's additions (identical pixels) or the
biggest copy (resaved), and transfer_additions() first copies any GPS and
face names from the copies being trashed onto it. This never touches
near-duplicates (different crops/edits of the same moment), which still go
through manual review.

Goes through trash_ops.trash_file() (never permanent deletion), so the
whole operation is fully reversible via the Trash page, exactly like
resolving one group by hand.

Run standalone: python3 -m webapp.bulk_dedup --media-type photo
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import re

from PIL import Image

import config
from pipeline.common import db
from webapp import activity, faces_ops, geo_ops, trash_ops

DONE_STATUSES = ("moved", "converted", "remuxed", "skipped_ok")


def stage_name_for(media_type: str) -> str:
    return f"bulk_resolve_exact_{media_type}"


def _pixels(path) -> int:
    try:
        with Image.open(path) as im:
            return im.size[0] * im.size[1]
    except Exception:
        return 0


def folder_rank(folder) -> int:
    """config.KEEP_FOLDER_RANK: AmazonPhotos dumps < date-named folders <
    descriptive album names (what the user keeps when copies tie otherwise)."""
    for pattern, rank in config.KEEP_FOLDER_RANK:
        if re.search(pattern, folder or "", re.I):
            return rank
    return len(config.KEEP_FOLDER_RANK)


def _rotation_tag(path) -> int:
    try:
        with Image.open(path) as im:
            return im.getexif().get(0x0112) or 1
    except Exception:
        return 1


EDITOR_SOFTWARE = re.compile(config.EDITOR_SOFTWARE_PATTERN, re.I)


def is_camera_original(path) -> bool:
    """Not re-saved by an editor (config.EDITOR_SOFTWARE_PATTERN)."""
    return not EDITOR_SOFTWARE.search(_software_and_icc(path)[0])


def _software_and_icc(path) -> tuple[str, bool]:
    try:
        with Image.open(path) as im:
            return str(im.getexif().get(0x0131) or ""), bool(im.info.get("icc_profile"))
    except Exception:
        return "", False


def pick_original(conn, file_ids) -> tuple[int, str] | tuple[None, None]:
    """Suggested keeper for a *similar* group: the unedited original rather
    than whichever file is biggest (an edit re-saved by Photoshop is usually
    the largest). A copy is unedited when its Software tag doesn't name an
    editor (cameras/phones write their own version, e.g. "Ver.1.03", "12.1")
    -- or when its pixels are identical to such a copy (Picasa sometimes only
    added a colour profile). Among unedited copies the untouched camera
    original comes first, then the one with a colour profile, then the
    best-named folder, then the largest. No unedited copy -> the largest."""
    if not file_ids:
        return None, None
    marks = ",".join("?" * len(file_ids))
    rows = conn.execute(f"SELECT id, current_path, size_bytes, original_folder_name, pixel_sha256 FROM files "
                        f"WHERE id IN ({marks})", list(file_ids)).fetchall()
    info = {r["id"]: _software_and_icc(r["current_path"]) for r in rows}
    camera = [r for r in rows if not EDITOR_SOFTWARE.search(info[r["id"]][0])]
    camera_ids = {r["id"] for r in camera}
    camera_px = {r["pixel_sha256"] for r in camera if r["pixel_sha256"]}
    unedited = [r for r in rows if r["id"] in camera_ids or (r["pixel_sha256"] and r["pixel_sha256"] in camera_px)]
    if not unedited or len(unedited) == len(rows) and not camera:
        best = max(rows, key=lambda r: (r["size_bytes"] or 0, -r["id"]))
        return best["id"], "largest"
    best = max(unedited, key=lambda r: (r["id"] in camera_ids, info[r["id"]][1], folder_rank(r["original_folder_name"]),
                                        r["size_bytes"] or 0, -r["id"]))
    edited = len(unedited) < len(rows) or len(camera_ids) < len(rows)
    return best["id"], "original" if edited and best["id"] in camera_ids else "unedited original" if edited else ("has colour profile" if info[best["id"]][1] and not all(
        info[r["id"]][1] for r in rows) else "named album" if any(
        folder_rank(best["original_folder_name"]) > folder_rank(r["original_folder_name"]) for r in rows) else "largest")


def keeper_for_group(conn, group_id, file_ids) -> tuple[int, str] | tuple[None, None]:
    """pick_keeper() with the rule for this exact group's kind."""
    g = conn.execute("SELECT exact_kind, upright_file_id FROM dedup_groups WHERE id=?", (group_id,)).fetchone()
    kind = g["exact_kind"] if g else None
    if kind == "rotation" and g["upright_file_id"] in file_ids:
        # Copies that differ only in which way up they display: the one whose
        # faces are upright (09_dedup_near decided it from the content).
        return g["upright_file_id"], "right way up"
    return pick_keeper(conn, file_ids, biggest_first=kind in ("resaved", "resaved_split"))


def pick_keeper(conn, file_ids, biggest_first: bool = False) -> tuple[int, str] | tuple[None, None]:
    """Which copy of an exact (same-picture) group to keep. First always the
    untouched camera original (is_camera_original()) over copies an editor
    re-saved. Then, with identical pixels: the one with the most of what the
    user added by hand -- GPS, then named faces, then a date they set -- then
    the copy in the best-named folder (folder_rank()), then the largest file,
    then the earliest added. biggest_first (a 'resaved' group, where smaller
    copies have lost quality): the most pixels, then the largest file, then
    the folder. GPS and face names are carried over to whichever copy is kept
    by transfer_additions().
    Returns (file_id, short reason for the UI)."""
    if not file_ids:
        return None, None
    marks = ",".join("?" * len(file_ids))
    rows = conn.execute(
        f"SELECT f.id, f.size_bytes, f.capture_date_source, f.current_path, f.original_folder_name, "
        f"  (f.gps_lat IS NOT NULL AND f.gps_lon IS NOT NULL AND NOT (f.gps_lat=0 AND f.gps_lon=0)) AS has_gps, "
        f"  (SELECT COUNT(*) FROM faces x WHERE x.file_id=f.id AND x.person_name IS NOT NULL AND x.ignored=0) AS names "
        f"FROM files f WHERE f.id IN ({marks})",
        list(file_ids),
    ).fetchall()

    orig = {r["id"]: is_camera_original(r["current_path"]) for r in rows}
    if biggest_first:
        px = {r["id"]: _pixels(r["current_path"]) for r in rows}
        best = max(rows, key=lambda r: (orig[r["id"]], px[r["id"]], r["size_bytes"] or 0,
                                        folder_rank(r["original_folder_name"]), -r["id"]))
        others = [r for r in rows if r["id"] != best["id"]]
        return best["id"], "original" if orig[best["id"]] and not all(orig[o["id"]] for o in others) else "biggest picture"

    def score(r):
        return (orig[r["id"]], bool(r["has_gps"]), r["names"] > 0, r["capture_date_source"] == "user_set",
                folder_rank(r["original_folder_name"]), r["size_bytes"] or 0, -r["id"])

    best = max(rows, key=score)
    others = [r for r in rows if r["id"] != best["id"]]
    if orig[best["id"]] and not all(orig[o["id"]] for o in others):
        reason = "original"
    elif best["has_gps"] and not all(o["has_gps"] for o in others):
        reason = "has location"
    elif best["names"] and not all(o["names"] for o in others):
        reason = "has names"
    elif best["capture_date_source"] == "user_set" and not all(o["capture_date_source"] == "user_set" for o in others):
        reason = "date you set"
    elif any(folder_rank(best["original_folder_name"]) > folder_rank(o["original_folder_name"]) for o in others):
        reason = "named album"
    else:
        reason = "largest"
    return best["id"], reason


def _overlap(a, b) -> float:
    """Intersection-over-union of two normalized face boxes."""
    ix = max(0.0, min(a["region_x"] + a["region_w"], b["region_x"] + b["region_w"]) - max(a["region_x"], b["region_x"]))
    iy = max(0.0, min(a["region_y"] + a["region_h"], b["region_y"] + b["region_h"]) - max(a["region_y"], b["region_y"]))
    inter = ix * iy
    union = a["region_w"] * a["region_h"] + b["region_w"] * b["region_h"] - inter
    return inter / union if union > 0 else 0.0


def transfer_additions(conn, keeper_id: int, from_ids) -> dict:
    """Before other copies of the same picture are trashed: gives the keeper
    any GPS it lacks and any face names it doesn't have yet (face boxes are
    normalized, so they line up across resized copies). Never overwrites a
    location or a name the keeper already has. Writes both into the
    keeper's file too. Returns {"gps": bool, "names": [...]}."""
    from_ids = [i for i in from_ids if i != keeper_id]
    done = {"gps": False, "names": []}
    if not from_ids:
        return done
    marks = ",".join("?" * len(from_ids))
    keeper = conn.execute("SELECT gps_lat, gps_lon FROM files WHERE id=?", (keeper_id,)).fetchone()
    if keeper and (keeper["gps_lat"] is None or keeper["gps_lon"] is None
                   or (keeper["gps_lat"] == 0 and keeper["gps_lon"] == 0)):
        src = conn.execute(
            f"SELECT gps_lat, gps_lon FROM files WHERE id IN ({marks}) AND gps_lat IS NOT NULL AND gps_lon IS NOT NULL "
            f"AND NOT (gps_lat=0 AND gps_lon=0) ORDER BY id LIMIT 1", from_ids).fetchone()
        if src:
            geo_ops.set_files_location(conn, [keeper_id], src["gps_lat"], src["gps_lon"])
            now = conn.execute("SELECT gps_lat FROM files WHERE id=?", (keeper_id,)).fetchone()
            done["gps"] = now["gps_lat"] is not None

    named = conn.execute(
        f"SELECT person_name, region_x, region_y, region_w, region_h FROM faces WHERE file_id IN ({marks}) "
        f"AND person_name IS NOT NULL AND ignored=0 AND region_w > 0 AND region_h > 0", from_ids).fetchall()
    if named:
        keeper_faces = conn.execute(
            "SELECT id, person_name, region_x, region_y, region_w, region_h FROM faces "
            "WHERE file_id=? AND ignored=0 AND region_w > 0 AND region_h > 0", (keeper_id,)).fetchall()
        have = {f["person_name"] for f in keeper_faces if f["person_name"]}
        for n in named:
            if n["person_name"] in have:
                continue
            match = max(keeper_faces, key=lambda f: _overlap(f, n), default=None)
            if match is not None and _overlap(match, n) >= 0.3:
                if match["person_name"]:
                    continue  # that face already has a (different) name -- leave the user's naming alone
                conn.execute("UPDATE faces SET person_name=?, cluster_id=NULL, written_back=0 WHERE id=?",
                             (n["person_name"], match["id"]))
            else:
                conn.execute(
                    "INSERT INTO faces (file_id, source, person_name, region_x, region_y, region_w, region_h, "
                    "ignored, written_back) VALUES (?, 'detected', ?, ?, ?, ?, ?, 0, 0)",
                    (keeper_id, n["person_name"], n["region_x"], n["region_y"], n["region_w"], n["region_h"]))
            have.add(n["person_name"])
            done["names"].append(n["person_name"])
        if done["names"]:
            conn.commit()
            faces_ops.write_back_regions(conn, keeper_id)
    if done["gps"] or done["names"]:
        activity.log(conn, "dedup_transfer", keeper_id,
                     detail=f"from {from_ids}: gps={done['gps']} names={done['names']}")
    return done


def before_trashing(conn, group_id, trash_ids) -> None:
    """Call before trashing copies from a duplicate group: if it's an exact
    (same-picture) group and a copy will remain, the best remaining copy
    takes over any GPS / face names the trashed ones carry."""
    if not group_id:
        return
    group = conn.execute("SELECT group_type, exact_kind FROM dedup_groups WHERE id=?", (group_id,)).fetchone()
    if not group or group["group_type"] != "exact":
        return
    trash_ids = set(trash_ids)
    remaining = [r["id"] for r in conn.execute(
        f"SELECT id FROM files WHERE dedup_group_id=? AND status IN {DONE_STATUSES}", (group_id,))
        if r["id"] not in trash_ids]
    if not remaining:
        return
    keeper, _ = keeper_for_group(conn, group_id, remaining)
    transfer_additions(conn, keeper, list(trash_ids))


def resolve_exact_group(conn, group_id: int) -> int:
    """Keeps one live member of an *exact* duplicate group (pick_keeper())
    and trashes the rest, marking the group resolved.
    Returns the number of files trashed. Shared by the standalone bulk
    script and the webapp's own "resolve selected" endpoint so both use
    identical logic."""
    # A row marked live whose file actually sits in the Trash folder is never a
    # real copy -- it must not be picked as the keeper (that once cost a real copy).
    members = conn.execute(
        f"SELECT id FROM files WHERE dedup_group_id=? AND status IN {DONE_STATUSES} "
        f"AND (current_path IS NULL OR current_path NOT LIKE '%/organized/_trash/%') ORDER BY id",
        (group_id,),
    ).fetchall()
    files_trashed = 0
    if len(members) > 1:
        keep_id, _ = keeper_for_group(conn, group_id, [m["id"] for m in members])
        transfer_additions(conn, keep_id, [m["id"] for m in members])
        for m in members:
            if m["id"] == keep_id:
                continue
            if trash_ops.trash_file(conn, m["id"]):
                files_trashed += 1
                activity.log(conn, "delete", m["id"], detail=f"bulk exact-dup resolve, kept {keep_id}")
        conn.execute(
            "UPDATE dedup_groups SET resolved_at=datetime('now'), kept_file_id=? WHERE id=?",
            (keep_id, group_id),
        )
    else:
        conn.execute("UPDATE dedup_groups SET resolved_at=datetime('now') WHERE id=?", (group_id,))
    conn.commit()
    return files_trashed


def delete_all_in_group(conn, group_id: int) -> int:
    """Trashes every live member of a group -- no keeper. For when the user
    doesn't want any copy of a particular set of duplicates at all (as
    opposed to resolve_exact_group(), which keeps one). Returns the number
    of files trashed."""
    members = conn.execute(
        f"SELECT id FROM files WHERE dedup_group_id=? AND status IN {DONE_STATUSES}",
        (group_id,),
    ).fetchall()
    files_trashed = 0
    for m in members:
        if trash_ops.trash_file(conn, m["id"]):
            files_trashed += 1
            activity.log(conn, "delete", m["id"], detail="bulk exact-dup delete all")
    conn.execute("UPDATE dedup_groups SET resolved_at=datetime('now') WHERE id=?", (group_id,))
    conn.commit()
    return files_trashed


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--media-type", choices=["photo", "video"], required=True)
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    stage_name = stage_name_for(args.media_type)

    with db.get_conn() as conn:
        db.stage_start(conn, stage_name)
        try:
            query = "SELECT id FROM dedup_groups WHERE group_type='exact' AND media_type=? AND resolved_at IS NULL"
            params = [args.media_type]
            if args.limit:
                query += " LIMIT ?"
                params.append(args.limit)
            groups = conn.execute(query, params).fetchall()
            total_groups = len(groups)
            groups_done = 0
            files_trashed = 0

            skipped = []
            for g in groups:
                try:
                    files_trashed += resolve_exact_group(conn, g["id"])
                except Exception as e:  # one bad file must not stop the whole run
                    conn.rollback()
                    skipped.append(g["id"])
                    print(f"  SKIPPED group {g['id']}: {e}", flush=True)
                    continue
                groups_done += 1

                if groups_done % 100 == 0:
                    db.stage_progress(conn, stage_name, groups_done)
                    print(f"  ...{groups_done}/{total_groups} groups resolved, {files_trashed} files trashed",
                          flush=True)

            db.stage_progress(conn, stage_name, groups_done)
            db.stage_complete(conn, stage_name)
            print(f"Bulk resolve complete: {groups_done} groups resolved, {files_trashed} files trashed."
                  + (f" Skipped {len(skipped)} group(s) that hit an error: {skipped}" if skipped else ""))
        except Exception as e:
            db.stage_failed(conn, stage_name, str(e))
            raise


if __name__ == "__main__":
    main()
