"""Warms the thumbnail cache for every organized file so the web app's grids
don't generate thumbnails on first view. Read-only against the DB (just
reads current_path/conversion_output_path), safe to run alongside other
pipeline stages -- only writes JPEGs under organized/_thumbs/.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline.common import db
from webapp import thumbnails

DONE_STATUSES = ("moved", "converted", "remuxed", "skipped_ok")


def main():
    with db.get_conn() as conn:
        rows = conn.execute(
            f"SELECT id, media_type, current_path, conversion_output_path FROM files "
            f"WHERE status IN {DONE_STATUSES} ORDER BY id"
        ).fetchall()

    total = len(rows)
    made = 0
    skipped = 0
    failed = 0
    for i, r in enumerate(rows, 1):
        if thumbnails.thumb_path(r["id"]).exists():
            skipped += 1
            continue
        path = r["conversion_output_path"] or r["current_path"]
        if not path or not Path(path).exists():
            failed += 1
            continue
        thumb = (
            thumbnails.ensure_photo_thumbnail(r["id"], path)
            if r["media_type"] == "photo"
            else thumbnails.ensure_video_thumbnail(r["id"], path)
        )
        if thumb:
            made += 1
        else:
            failed += 1
        if i % 1000 == 0:
            print(f"  ...{i}/{total} checked ({made} made, {skipped} already cached, {failed} failed)", flush=True)

    print(f"Thumbnail pregeneration complete: {made} made, {skipped} already cached, {failed} failed (of {total}).")


if __name__ == "__main__":
    main()
