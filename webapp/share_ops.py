"""No-login share links for single photos/videos.

A share is a random token tied to one file. /s/<token> shows just that file
(and /s/<token>/file serves it) to anyone who has the link, without logging
in. Everything else in the app still needs a login. Stopping a share revokes
the token for good; sharing the same file again makes a new token, so an old
link never comes back to life. A trashed file stops showing on its own
(the file route checks status). The app only listens on the home network,
so these links only work there.

The shared file is a cleaned copy (clean_copy), never the original: GPS,
face-tag names, camera serials and other metadata are stripped, keeping
only what's needed to display it right (orientation, colour profile).
Copies are cached under ORG_ROOT/_share_cache and removed when the share stops.
"""
import os
import secrets
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config

SHARE_CACHE = config.ORG_ROOT / "_share_cache"
# Tags that must never be readable in a shared copy (checked after stripping).
_LEAK_TAGS = ["-GPSLatitude", "-GPSLongitude", "-GPSCoordinates", "-GPSPosition", "-LocationInformation",
              "-RegionName", "-PersonInImage", "-SerialNumber", "-InternalSerialNumber", "-OwnerName", "-Artist"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS shares (
    token       TEXT PRIMARY KEY,
    file_id     INTEGER NOT NULL REFERENCES files(id),
    created_by  TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    revoked_at  TEXT,
    views       INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_shares_file ON shares(file_id);
"""

LIVE_STATUSES = ("moved", "converted", "remuxed", "skipped_ok")


def ensure_schema(conn) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


def active_token(conn, file_id: int) -> str | None:
    row = conn.execute(
        "SELECT token FROM shares WHERE file_id=? AND revoked_at IS NULL ORDER BY created_at DESC LIMIT 1",
        (file_id,),
    ).fetchone()
    return row[0] if row else None


def create_share(conn, file_id: int, created_by: str | None) -> str:
    """Returns the file's live token, making one if it has none."""
    token = active_token(conn, file_id)
    if token:
        return token
    token = secrets.token_urlsafe(16)
    conn.execute("INSERT INTO shares (token, file_id, created_by) VALUES (?,?,?)", (token, file_id, created_by))
    conn.commit()
    return token


def revoke_file(conn, file_id: int) -> int:
    cur = conn.execute(
        "UPDATE shares SET revoked_at=datetime('now') WHERE file_id=? AND revoked_at IS NULL", (file_id,)
    )
    conn.commit()
    drop_clean_copies(file_id)
    return cur.rowcount


def revoke_token(conn, token: str):
    """Returns the revoked share's file_id, or None if there was no live share."""
    row = conn.execute("SELECT file_id FROM shares WHERE token=? AND revoked_at IS NULL", (token,)).fetchone()
    if not row:
        return None
    conn.execute("UPDATE shares SET revoked_at=datetime('now') WHERE token=?", (token,))
    conn.commit()
    if not active_token(conn, row[0]):
        drop_clean_copies(row[0])
    return row[0]


def drop_clean_copies(file_id: int) -> None:
    for old in SHARE_CACHE.glob(f"{int(file_id)}_*"):
        old.unlink(missing_ok=True)


def _still_leaks(path: Path) -> bool:
    """True if exiftool can still read any location / name / serial tag."""
    r = subprocess.run(["exiftool", "-m", "-ee", "-s3", *_LEAK_TAGS, "--", str(path)],
                       capture_output=True, text=True, timeout=120)
    return r.returncode != 0 or bool(r.stdout.strip())


def clean_copy(file_id: int, source_path: str, media_type: str) -> Path | None:
    """A cached metadata-free copy of the file for share links, or None if one
    couldn't be made (callers must then serve nothing, not the original)."""
    src = Path(source_path)
    try:
        st = src.stat()
    except OSError:
        return None
    dest = SHARE_CACHE / f"{int(file_id)}_{int(st.st_mtime)}_{st.st_size}{src.suffix.lower()}"
    if dest.exists():
        return dest
    SHARE_CACHE.mkdir(parents=True, exist_ok=True)
    drop_clean_copies(file_id)  # older copies of an edited file
    tmp = dest.with_name(f".tmp_{os.getpid()}_{dest.name}")
    try:
        if media_type == "photo":
            shutil.copyfile(src, tmp)
            r = subprocess.run(
                ["exiftool", "-m", "-q", "-overwrite_original", "-all=",
                 "-tagsFromFile", "@", "-Orientation", "-ICC_Profile", "--", str(tmp)],
                capture_output=True, text=True, timeout=120)
        else:
            # Video + audio only (drops timed GPS/data tracks), no global or
            # stream metadata, no chapters; streams copied, not re-encoded.
            r = subprocess.run(
                ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src),
                 "-map", "0:v", "-map", "0:a?", "-map_metadata", "-1", "-map_metadata:s", "-1",
                 "-map_chapters", "-1", "-c", "copy", "-movflags", "+faststart", str(tmp)],
                capture_output=True, text=True, timeout=1800)
        if r.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0 or _still_leaks(tmp):
            return None
        os.replace(tmp, dest)
        return dest
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        tmp.unlink(missing_ok=True)


def resolve(conn, token: str):
    """The live file row behind a live token, or None."""
    marks = ",".join("?" * len(LIVE_STATUSES))
    return conn.execute(
        f"SELECT f.* FROM shares s JOIN files f ON f.id=s.file_id "
        f"WHERE s.token=? AND s.revoked_at IS NULL AND f.status IN ({marks})",
        (token, *LIVE_STATUSES),
    ).fetchone()


def list_active(conn):
    return conn.execute(
        "SELECT s.token, s.file_id, s.created_by, s.created_at, s.views, f.media_type, f.capture_datetime, "
        "e.label AS album FROM shares s JOIN files f ON f.id=s.file_id LEFT JOIN events e ON e.id=f.event_id "
        "WHERE s.revoked_at IS NULL ORDER BY s.created_at DESC"
    ).fetchall()
