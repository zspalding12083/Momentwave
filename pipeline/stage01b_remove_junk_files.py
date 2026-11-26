"""Stage 1b: permanently deletes .ini, .aae, .info, Thumbs.db and macOS ._* files from the
source trees (pics/, videos/) as they're found by the scan.

These carry nothing worth keeping in the library (Windows/Picasa folder
settings, iPhone edit-instruction sidecars, thumbnail caches), so they're
removed on sight instead of being reported, paired, and shipped along into
organized/. Runs right after stage 1 so stages 4/5 never see them.

Scoped strictly to the source trees and only to files not yet organized
(current_path still equals original_path) -- never touches organized/, and
never anything outside these name patterns. The DB row is kept
(status='purged', no path) as a record that it existed.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
from pipeline.common import db

STAGE_NAME = "01b_remove_junk_files"
REMOVE_EXTS = {"ini", "aae", "info"}
REMOVE_NAMES = {"thumbs.db"}


def should_remove(path: Path) -> bool:
    # "._name.jpg" are macOS AppleDouble metadata stubs that ride along when a
    # folder is copied from a Mac -- not photos, despite the .jpg extension
    # (they fail to open and land in Errors).
    return (
        path.suffix.lstrip(".").lower() in REMOVE_EXTS
        or path.name.lower() in REMOVE_NAMES
        or path.name.startswith("._")
    )


def under_source_tree(path: Path) -> bool:
    return any(root in path.parents for root in (config.SOURCE_PICS, config.SOURCE_VIDEOS))


def main():
    with db.get_conn() as conn:
        db.stage_start(conn, STAGE_NAME)
        try:
            rows = conn.execute(
                "SELECT id, original_path, current_path FROM files "
                "WHERE status IN ('scanned','junk_reported','metadata_done') AND current_path = original_path"
            ).fetchall()
            removed = 0
            for r in rows:
                path = Path(r["original_path"])
                if not should_remove(path) or not under_source_tree(path):
                    continue
                try:
                    path.unlink(missing_ok=True)
                except OSError as e:
                    print(f"  WARN: could not remove {path}: {e}", file=sys.stderr)
                    continue
                conn.execute(
                    "UPDATE files SET status='purged', current_path=NULL, updated_at=datetime('now') WHERE id=?",
                    (r["id"],),
                )
                removed += 1
            conn.commit()
            db.stage_progress(conn, STAGE_NAME, removed)
            db.stage_complete(conn, STAGE_NAME)
            print(f"Removed {removed} .ini/.aae/Thumbs.db file(s) from the source folders.")
        except Exception as e:
            db.stage_failed(conn, STAGE_NAME, str(e))
            raise


if __name__ == "__main__":
    main()
