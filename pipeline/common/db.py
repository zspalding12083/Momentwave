"""SQLite connection + schema management. Single source of truth for pipeline state."""
import sqlite3
from contextlib import contextmanager

import config
from pipeline.common import settings as _settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    id                      INTEGER PRIMARY KEY,
    media_type              TEXT NOT NULL CHECK (media_type IN ('photo','video','sidecar','junk','unresolved')),
    original_path           TEXT NOT NULL UNIQUE,
    current_path            TEXT UNIQUE,
    original_folder_name    TEXT,
    size_bytes              INTEGER NOT NULL,
    sha256                  TEXT,
    ext                     TEXT NOT NULL,
    status                  TEXT NOT NULL DEFAULT 'scanned',
    error_message           TEXT,

    capture_datetime        TEXT,
    capture_date_source     TEXT,
    mtime_raw               TEXT,

    gps_lat                 REAL,
    gps_lon                 REAL,

    video_codec             TEXT,
    audio_codec             TEXT,
    container               TEXT,
    duration_seconds        REAL,
    width                   INTEGER,
    height                  INTEGER,
    conversion_action       TEXT,
    conversion_output_path  TEXT,

    event_id                INTEGER REFERENCES events(id),
    renamed_filename        TEXT,

    dedup_group_id          INTEGER REFERENCES dedup_groups(id),
    phash                   TEXT,

    pre_trash_path          TEXT,
    pre_trash_conversion_path TEXT,
    planned_path            TEXT,

    created_at              TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at              TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_files_status ON files(status);
CREATE INDEX IF NOT EXISTS idx_files_media_type ON files(media_type);
CREATE INDEX IF NOT EXISTS idx_files_sha256 ON files(sha256);
CREATE INDEX IF NOT EXISTS idx_files_event ON files(event_id);
CREATE INDEX IF NOT EXISTS idx_files_capture_dt ON files(capture_datetime);
CREATE INDEX IF NOT EXISTS idx_files_dedup_group ON files(dedup_group_id);

CREATE TABLE IF NOT EXISTS sidecars (
    id              INTEGER PRIMARY KEY,
    file_id         INTEGER NOT NULL REFERENCES files(id),
    paired_file_id  INTEGER REFERENCES files(id)
);

CREATE TABLE IF NOT EXISTS events (
    id              INTEGER PRIMARY KEY,
    media_type      TEXT NOT NULL CHECK (media_type IN ('photo','video')),
    label           TEXT NOT NULL,
    label_source    TEXT NOT NULL,
    start_datetime  TEXT NOT NULL,
    end_datetime    TEXT NOT NULL,
    centroid_lat    REAL,
    centroid_lon    REAL,
    place_name      TEXT,
    file_count      INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS dedup_groups (
    id              INTEGER PRIMARY KEY,
    group_type      TEXT NOT NULL CHECK (group_type IN ('exact','near')),
    media_type      TEXT NOT NULL CHECK (media_type IN ('photo','video')),
    member_count    INTEGER NOT NULL DEFAULT 0,
    kept_file_id    INTEGER REFERENCES files(id),
    resolved_at     TEXT,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS classifications (
    id              INTEGER PRIMARY KEY,
    file_id         INTEGER NOT NULL REFERENCES files(id),
    category        TEXT NOT NULL CHECK (category IN ('meme','text_only','medical')),
    score           REAL NOT NULL,
    review_status   TEXT NOT NULL DEFAULT 'unreviewed',
    model_version   TEXT NOT NULL,
    UNIQUE(file_id, category)
);
CREATE INDEX IF NOT EXISTS idx_classifications_category_score ON classifications(category, score DESC);

CREATE TABLE IF NOT EXISTS junk_report (
    id          INTEGER PRIMARY KEY,
    file_id     INTEGER NOT NULL REFERENCES files(id),
    reason      TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS pipeline_state (
    stage_name      TEXT PRIMARY KEY,
    status          TEXT NOT NULL DEFAULT 'not_started',
    started_at      TEXT,
    completed_at    TEXT,
    files_processed INTEGER DEFAULT 0,
    last_error      TEXT
);

-- Web-app user action audit trail (deletes, rotates, restores, dedup/review
-- resolutions) -- distinct from pipeline_state, which tracks batch-stage
-- progress, not individual user-triggered changes.
CREATE TABLE IF NOT EXISTS activity_log (
    id          INTEGER PRIMARY KEY,
    ts          TEXT NOT NULL DEFAULT (datetime('now')),
    action      TEXT NOT NULL,
    file_id     INTEGER REFERENCES files(id),
    detail      TEXT
);
CREATE INDEX IF NOT EXISTS idx_activity_log_ts ON activity_log(id DESC);

-- Web-app accounts (a handful of family members on a home network). See
-- webapp/auth.py. Passwords are salted hashes, never stored in the clear.
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY,
    username      TEXT NOT NULL UNIQUE COLLATE NOCASE,
    display_name  TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    is_admin      INTEGER NOT NULL DEFAULT 0,
    read_only     INTEGER NOT NULL DEFAULT 0,   -- view-only account: can look, can't change anything
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    last_login_at TEXT
);

-- One row per detected/tagged face. 'embedded_metadata' rows come from
-- pre-existing MWG-RS/XMP region tags already in a photo's own file (e.g.
-- old Picasa/Windows Photo Gallery tagging) -- these arrive already named
-- and are never auto-clustered. 'detected' rows come from our own local
-- face-detection pass and start unnamed, grouped only by cluster_id (faces
-- the model thinks are the same person) until the user assigns a name or
-- marks the cluster ignored (background/incidental people, never tagged).
-- region_x/y/w/h are normalized (0-1) relative to the photo's own pixel
-- dimensions, matching the MWG Area convention, so both sources share one
-- coordinate system for drawing a face crop.
CREATE TABLE IF NOT EXISTS faces (
    id              INTEGER PRIMARY KEY,
    file_id         INTEGER NOT NULL REFERENCES files(id),
    source          TEXT NOT NULL CHECK (source IN ('embedded_metadata','detected')),
    person_name     TEXT,
    cluster_id      INTEGER,
    embedding       BLOB,
    region_x        REAL NOT NULL,
    region_y        REAL NOT NULL,
    region_w        REAL NOT NULL,
    region_h        REAL NOT NULL,
    ignored         INTEGER NOT NULL DEFAULT 0,
    written_back    INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_faces_file ON faces(file_id);
CREATE INDEX IF NOT EXISTS idx_faces_person ON faces(person_name);
CREATE INDEX IF NOT EXISTS idx_faces_cluster ON faces(cluster_id);

-- Lets a user pick which face crop represents a person on the Faces
-- overview grid, overriding the default (just the earliest-id face) --
-- auto-detected crops are sometimes an odd angle/close-up, not a good
-- likeness.
CREATE TABLE IF NOT EXISTS person_covers (
    person_name TEXT PRIMARY KEY,
    face_id     INTEGER NOT NULL REFERENCES faces(id)
);

-- CLIP image embeddings, one per live file, for open-vocabulary "search by
-- description" (e.g. "swim suits", "coupons") -- things no fixed category
-- covers. Computed locally (no cloud API), a normalized float32 vector
-- serialized as raw bytes; matched at query time by embedding the search
-- text with the same model and ranking by cosine similarity (a plain dot
-- product, since both sides are pre-normalized).
CREATE TABLE IF NOT EXISTS clip_embeddings (
    file_id     INTEGER PRIMARY KEY REFERENCES files(id),
    embedding   BLOB NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Short clips (Live Photo videos) matched to the still photo they belong
-- to, by pipeline/stage19_pair_live_clips.py. The clip borrows the photo's
-- people and, when it has none of its own, its GPS location.
CREATE TABLE IF NOT EXISTS live_clip_links (
    video_id        INTEGER PRIMARY KEY REFERENCES files(id),
    photo_id        INTEGER NOT NULL REFERENCES files(id),
    phash_distance  INTEGER NOT NULL,
    gps_copied      INTEGER NOT NULL DEFAULT 0,
    linked_at       TEXT NOT NULL DEFAULT (datetime('now'))
);
-- Every name ever copied onto a clip, so a name someone later removes from
-- the clip by hand is never copied back by the next run.
CREATE TABLE IF NOT EXISTS live_clip_copied_names (
    video_id     INTEGER NOT NULL REFERENCES files(id),
    person_name  TEXT NOT NULL,
    PRIMARY KEY (video_id, person_name)
);
"""


def connect() -> sqlite3.Connection:
    config.ORG_ROOT.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(config.DB_PATH), timeout=60)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    _settings.ensure_table(conn)   # Settings page values (pipeline/common/settings.py)
    conn.commit()
    _migrate(conn)
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    """Idempotent ALTER TABLEs for columns added after a DB already existed."""
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(files)")}
    if cols and "planned_path" not in cols:
        conn.execute("ALTER TABLE files ADD COLUMN planned_path TEXT")
    if cols and "pre_trash_conversion_path" not in cols:
        conn.execute("ALTER TABLE files ADD COLUMN pre_trash_conversion_path TEXT")
    if cols and "is_scan_batch" not in cols:
        # Marks files that came from a folder of digitized old prints (any
        # source path under a top-level "historical" folder -- see
        # stage01_scan.py's is_scan_batch()). Their file mtime is when they
        # were *scanned*, not when the photo was actually taken, so they're
        # excluded from date/GPS event clustering entirely and instead
        # grouped by their own source folder name (stage08), and never get
        # that scan date written into their own EXIF (stage05).
        conn.execute("ALTER TABLE files ADD COLUMN is_scan_batch INTEGER NOT NULL DEFAULT 0")
    if cols and "family_root" not in cols:
        # Which family archive a historical scan belongs to -- the path
        # component right after "historical" (e.g. "novak", "garcia").
        # NULL for everything else.
        conn.execute("ALTER TABLE files ADD COLUMN family_root TEXT")
    if cols and "is_bw" not in cols:
        # 1 = clearly black-and-white, 0 = clearly colour, -1 = in between,
        # NULL = not measured yet. A B&W and a colour version of one photo are
        # both wanted, so 09_dedup_near never groups them together.
        conn.execute("ALTER TABLE files ADD COLUMN is_bw INTEGER")
    if cols and "skip_similar" not in cols:
        # 1 = never put into duplicate groups (config.SKIP_SIMILAR_FOLDER_PATTERNS,
        # e.g. theme-park PhotoPass); recomputed by 09_dedup_near on every run.
        conn.execute("ALTER TABLE files ADD COLUMN skip_similar INTEGER NOT NULL DEFAULT 0")
    if cols and "pixel_sha256" not in cols:
        # SHA-256 of a photo's decoded, upright pixels -- equal for copies
        # that differ only in metadata (an embedded colour profile, EXIF
        # edits), which the file-bytes sha256 treats as different files.
        conn.execute("ALTER TABLE files ADD COLUMN pixel_sha256 TEXT")

    log_cols = {row["name"] for row in conn.execute("PRAGMA table_info(activity_log)")}
    if log_cols and "user_name" not in log_cols:
        conn.execute("ALTER TABLE activity_log ADD COLUMN user_name TEXT")

    group_cols = {row["name"] for row in conn.execute("PRAGMA table_info(dedup_groups)")}
    if group_cols and "exact_kind" not in group_cols:
        # For an 'exact' group: NULL = every copy has identical pixels (only
        # metadata differs); 'resaved' = the same picture where some copies
        # are smaller or re-compressed, so the biggest copy is the one to keep.
        conn.execute("ALTER TABLE dedup_groups ADD COLUMN exact_kind TEXT")
    if group_cols and "reopened_from" not in group_cols:
        # When a pass re-opens a group the user had settled (a new copy joined),
        # JSON {"resolved_at", "ids"} of how it was; if those added copies later
        # leave again, restore_unchanged_groups() puts the user's decision back.
        conn.execute("ALTER TABLE dedup_groups ADD COLUMN reopened_from TEXT")
    if group_cols and "upright_file_id" not in group_cols:
        # Copies that differ only in their EXIF rotation tag: which one shows the
        # picture the right way up, judged from upright faces (09_dedup_near).
        conn.execute("ALTER TABLE dedup_groups ADD COLUMN upright_file_id INTEGER")
    if group_cols and "rotation_checked" not in group_cols:
        conn.execute("ALTER TABLE dedup_groups ADD COLUMN rotation_checked TEXT")
    if group_cols and "shot_checked" not in group_cols:
        # Live member ids at the last split-by-shot pass (09_dedup_near), so an
        # unchanged group isn't re-decoded on every rescan.
        conn.execute("ALTER TABLE dedup_groups ADD COLUMN shot_checked TEXT")
    if group_cols and "resave_checked" not in group_cols:
        # Live member ids at the last same-picture (resized/re-saved) check,
        # so 09_dedup_near only re-decodes a group whose members changed.
        conn.execute("ALTER TABLE dedup_groups ADD COLUMN resave_checked TEXT")

    event_cols = {row["name"] for row in conn.execute("PRAGMA table_info(events)")}
    if event_cols and "is_scan_batch" not in event_cols:
        conn.execute("ALTER TABLE events ADD COLUMN is_scan_batch INTEGER NOT NULL DEFAULT 0")
    if event_cols and "family_root" not in event_cols:
        conn.execute("ALTER TABLE events ADD COLUMN family_root TEXT")
    if event_cols and "skip_similar" not in event_cols:
        # Albums the user has already gone through and wants left out of
        # near-duplicate ("similar") detection -- 09_dedup_near skips their
        # photos, so settled groups aren't re-created or re-opened.
        conn.execute("ALTER TABLE events ADD COLUMN skip_similar INTEGER NOT NULL DEFAULT 0")
    conn.commit()

    user_cols = {row["name"] for row in conn.execute("PRAGMA table_info(users)")}
    if user_cols and "read_only" not in user_cols:
        # View-only accounts (say, teenagers who should see the photos but not change them).
        # webapp/auth.py refuses every change request from them.
        conn.execute("ALTER TABLE users ADD COLUMN read_only INTEGER NOT NULL DEFAULT 0")


def init_db() -> None:
    connect().close()  # connect() ensures schema + migrations are applied


@contextmanager
def get_conn():
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


def stage_start(conn: sqlite3.Connection, stage_name: str) -> None:
    conn.execute(
        "INSERT INTO pipeline_state (stage_name, status, started_at, files_processed) "
        "VALUES (?, 'in_progress', datetime('now'), 0) "
        "ON CONFLICT(stage_name) DO UPDATE SET status='in_progress', started_at=datetime('now'), last_error=NULL",
        (stage_name,),
    )
    conn.commit()


def stage_progress(conn: sqlite3.Connection, stage_name: str, files_processed: int) -> None:
    conn.execute(
        "UPDATE pipeline_state SET files_processed = ? WHERE stage_name = ?",
        (files_processed, stage_name),
    )
    conn.commit()


def stage_complete(conn: sqlite3.Connection, stage_name: str) -> None:
    conn.execute(
        "UPDATE pipeline_state SET status='completed', completed_at=datetime('now') WHERE stage_name = ?",
        (stage_name,),
    )
    conn.commit()


def stage_failed(conn: sqlite3.Connection, stage_name: str, error: str) -> None:
    conn.execute(
        "UPDATE pipeline_state SET status='failed', last_error=? WHERE stage_name = ?",
        (error, stage_name),
    )
    conn.commit()


def stage_status(conn: sqlite3.Connection, stage_name: str) -> str:
    row = conn.execute(
        "SELECT status FROM pipeline_state WHERE stage_name = ?", (stage_name,)
    ).fetchone()
    return row["status"] if row else "not_started"
