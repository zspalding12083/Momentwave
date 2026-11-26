"""Stage 12: import pre-existing face-region tags already embedded in photo
files (MWG-RS / Microsoft Photo region schemas -- what old Picasa and
Windows Live Photo Gallery wrote when someone manually tagged faces years
ago). Old libraries often have real names already tagged this way, so
they're imported instead of being detected and named all over again.

Read-only with respect to the photo files themselves -- this only reads
existing metadata and records it in the `faces` table (source=
'embedded_metadata'). It never writes anything back to a file; that only
happens later, when a *new* face gets a name through the review UI (see
webapp/faces_ops.py).

Idempotent: skips any file that already has an embedded_metadata face row
(or a confirmed-zero-regions marker row, so a photo with no face tags at
all isn't re-scanned by exiftool on every run).
"""
import argparse
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline.common import db

STAGE_NAME = "12_import_face_tags"
DONE_STATUSES = ("moved", "converted", "remuxed", "skipped_ok")
BATCH_SIZE = 300


def run_exiftool_batch(paths: list[str]) -> dict[str, dict]:
    cmd = ["exiftool", "-j", "-struct", "-RegionInfo", "-ImageWidth", "-ImageHeight"] + paths
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        print(f"  WARN: exiftool batch timed out ({len(paths)} files)", file=sys.stderr)
        return {}
    try:
        rows = json.loads(result.stdout)
    except json.JSONDecodeError:
        print("  WARN: exiftool batch produced unparseable JSON", file=sys.stderr)
        return {}
    return {r["SourceFile"]: r for r in rows}


def region_to_normalized(area: dict, img_w: int | None, img_h: int | None) -> tuple[float, float, float, float] | None:
    """MWG Area X/Y is the region's *center*; the faces table stores the
    top-left corner (like detected faces, the viewer and face crops), so
    shift by half the size."""
    unit = area.get("Unit", "normalized")
    x, y, w, h = area.get("X"), area.get("Y"), area.get("W"), area.get("H")
    if None in (x, y, w, h):
        return None
    if unit == "pixel":
        if not (img_w and img_h):
            return None
        x, y, w, h = x / img_w, y / img_h, w / img_w, h / img_h
    elif unit != "normalized":
        return None
    return x - w / 2, y - h / 2, w, h


def process_batch(conn, rows) -> tuple[int, int]:
    paths = [r["current_path"] for r in rows]
    exif_by_path = run_exiftool_batch(paths)

    files_with_tags = 0
    faces_imported = 0
    for r in rows:
        data = exif_by_path.get(r["current_path"], {})
        region_info = data.get("RegionInfo")
        applied_dims = (region_info or {}).get("AppliedToDimensions", {})
        img_w = applied_dims.get("W") or data.get("ImageWidth")
        img_h = applied_dims.get("H") or data.get("ImageHeight")

        region_list = (region_info or {}).get("RegionList") or []
        inserted_any = False
        for region in region_list:
            name = (region.get("Name") or "").strip()
            rtype = region.get("Type") or "Face"
            if not name or rtype not in ("Face",):
                continue
            norm = region_to_normalized(region.get("Area", {}), img_w, img_h)
            if not norm:
                continue
            x, y, w, h = norm
            conn.execute(
                "INSERT INTO faces (file_id, source, person_name, region_x, region_y, region_w, region_h, "
                "ignored, written_back) VALUES (?, 'embedded_metadata', ?, ?, ?, ?, ?, 0, 1)",
                (r["id"], name, x, y, w, h),
            )
            inserted_any = True
            faces_imported += 1
        if inserted_any:
            files_with_tags += 1
        else:
            # No embedded face tags -- record a marker row (person_name
            # NULL, ignored) so this file isn't re-sent to exiftool on
            # every future run just to learn the same negative result
            # again. All face-listing queries filter person_name IS NOT
            # NULL, so this never surfaces anywhere in the UI.
            conn.execute(
                "INSERT INTO faces (file_id, source, person_name, region_x, region_y, region_w, region_h, "
                "ignored, written_back) VALUES (?, 'embedded_metadata', NULL, 0, 0, 0, 0, 1, 1)",
                (r["id"],),
            )
    conn.commit()
    return files_with_tags, faces_imported


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()

    with db.get_conn() as conn:
        db.stage_start(conn, STAGE_NAME)
        try:
            total_scanned = 0
            total_files_with_tags = 0
            total_faces = 0
            while True:
                lim = BATCH_SIZE if not args.limit else min(BATCH_SIZE, args.limit - total_scanned)
                if lim <= 0:
                    break
                rows = conn.execute(
                    f"SELECT id, current_path FROM files "
                    f"WHERE media_type='photo' AND status IN {DONE_STATUSES} AND current_path IS NOT NULL "
                    f"AND id NOT IN (SELECT file_id FROM faces) "
                    f"ORDER BY id LIMIT ?",
                    (lim,),
                ).fetchall()
                if not rows:
                    break
                with_tags, faces = process_batch(conn, rows)
                total_scanned += len(rows)
                total_files_with_tags += with_tags
                total_faces += faces
                db.stage_progress(conn, STAGE_NAME, total_scanned)
                print(f"  ...{total_scanned} photos scanned, {total_files_with_tags} had existing face tags, "
                      f"{total_faces} faces imported so far", flush=True)

            db.stage_complete(conn, STAGE_NAME)
            print(f"Face-tag import complete: {total_scanned} photos scanned, "
                  f"{total_files_with_tags} already had face tags, {total_faces} faces imported.")
        except Exception as e:
            db.stage_failed(conn, STAGE_NAME, str(e))
            raise


if __name__ == "__main__":
    main()
