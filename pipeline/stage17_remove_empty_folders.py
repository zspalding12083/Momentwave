"""Stage 17: removes empty folders left behind after imports, organizing,
deletes and purges -- the source drop folders (pics/, videos/) and the
album folders under organized/Photos, Videos and Historical.

Only ever removes directories that are truly empty (rmdir refuses anything
with a file in it, hidden files included). Never removes the top-level
roots, the historical/ family folders (pics/historical/<family> and
organized/Historical/<Family>) that the import convention depends on, or
anything outside those trees (_trash, _thumbs, etc. are never touched).
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
from pipeline.common import db

STAGE_NAME = "17_remove_empty_folders"


def protected_dirs() -> set:
    keep = {config.SOURCE_PICS, config.SOURCE_VIDEOS, config.PHOTOS_ROOT, config.VIDEOS_ROOT, config.HISTORICAL_ROOT}
    for hist in (config.SOURCE_PICS / config.HISTORICAL_DIR_NAME, config.SOURCE_VIDEOS / config.HISTORICAL_DIR_NAME):
        keep.add(hist)
        if hist.is_dir():
            keep.update(d for d in hist.iterdir() if d.is_dir())
    if config.HISTORICAL_ROOT.is_dir():
        keep.update(d for d in config.HISTORICAL_ROOT.iterdir() if d.is_dir())
    return keep


def sweep(root: Path, keep: set) -> int:
    if not root.is_dir():
        return 0
    removed = 0
    # deepest first, so a folder emptied by removing its children goes too
    for d in sorted((x for x in root.rglob("*") if x.is_dir()), key=lambda x: len(x.parts), reverse=True):
        if d in keep:
            continue
        try:
            d.rmdir()
            removed += 1
        except OSError:
            pass  # not empty
    return removed


def main():
    with db.get_conn() as conn:
        db.stage_start(conn, STAGE_NAME)
        try:
            keep = protected_dirs()
            total = sum(sweep(root, keep) for root in (
                config.SOURCE_PICS, config.SOURCE_VIDEOS,
                config.PHOTOS_ROOT, config.VIDEOS_ROOT, config.HISTORICAL_ROOT,
            ))
            db.stage_progress(conn, STAGE_NAME, total)
            db.stage_complete(conn, STAGE_NAME)
            print(f"Removed {total} empty folder(s).")
        except Exception as e:
            db.stage_failed(conn, STAGE_NAME, str(e))
            raise


if __name__ == "__main__":
    main()
