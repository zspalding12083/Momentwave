"""Admin-editable settings (web app Settings page), stored in the `settings` table.

Each setting has a default here; the table only holds values someone changed. Pipeline stages read them with
`settings.get(conn, key)` at the start of a run, so a change applies to files imported/converted from then on --
nothing already sorted, named or converted is touched.
"""
import datetime as dt
import json
import re

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL,
    updated_at  TEXT NOT NULL DEFAULT (datetime('now')),
    updated_by  TEXT
);
"""

# Example capture time used to preview naming choices on the Settings page.
_EXAMPLE = dt.datetime(2018, 5, 4, 21, 24, 43)

FILE_NAME_PATTERNS = {
    # key: (strftime pattern, regex matching a name built from it -- stage11 renumber groups on this)
    "dashed": ("%Y-%m-%d_%H-%M-%S", r"\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}"),
    "compact": ("%Y%m%d_%H%M%S", r"\d{8}_\d{6}"),
    "spaced": ("%Y-%m-%d %H.%M.%S", r"\d{4}-\d{2}-\d{2} \d{2}\.\d{2}\.\d{2}"),
}

# Grouped for the page, in display order. type: int | choice | bool | text.
DEFINITIONS = [
    # ---- general (web app; applies right away)
    {"key": "app_name", "group": "General", "type": "text", "default": "Momentwave", "max_len": 40,
     "label": "Name",
     "help": "Shown at the top of the dashboard, in the browser tab and under the icon when the site is added to a "
             "phone's home screen."},

    # ---- video quality (stage 7)
    {"key": "video_crf", "group": "Video quality", "type": "int", "default": 17, "min": 14, "max": 28,
     "label": "Picture quality (CRF)",
     "help": "Used when a video has to be re-encoded. Lower is better quality and bigger files. "
             "17 looks the same as the original to most people; the old setting was 20."},
    {"key": "video_preset", "group": "Video quality", "type": "choice", "default": "slow",
     "choices": [("medium", "Medium (faster, slightly bigger files)"), ("slow", "Slow (recommended)"),
                 ("slower", "Slower (smallest files, takes much longer)")],
     "label": "Encoder speed", "help": "Slower packs the same quality into a smaller file. Doesn't change how it looks."},
    {"key": "video_audio_bitrate", "group": "Video quality", "type": "choice", "default": "256k",
     "choices": [("128k", "128 kbps (old setting)"), ("192k", "192 kbps"), ("256k", "256 kbps (recommended)"),
                 ("320k", "320 kbps")],
     "label": "Sound quality",
     "help": "Used when the sound has to be converted. Sound that is already AAC is copied untouched."},
    {"key": "video_hdr_tonemap", "group": "Video quality", "type": "bool", "default": True,
     "label": "Correct HDR colors",
     "help": "Newer iPhones film in HDR. Without this, converted HDR clips come out grey and washed out."},

    # ---- originals (stage 7)
    {"key": "originals_after_conversion", "group": "Originals after conversion", "type": "choice",
     "default": "trash_identical",
     "choices": [("trash_identical", "Trash identical copies (recommended)"),
                 ("keep", "Keep every original"),
                 ("trash_all", "Trash every original")],
     "label": "When a video is converted to .mp4",
     "help": "Identical copy = the .mp4 holds exactly the same picture and sound (only the container changed). "
             "Originals of re-encoded videos are the better-quality copy, so the recommended choice keeps those. "
             "Trashed originals wait in Trash until it is emptied."},

    # ---- album sorting (stage 8)
    {"key": "event_gap_hours", "group": "Album sorting", "type": "int", "default": 48, "min": 1, "max": 720,
     "label": "Hours between shots that start a new album",
     "help": "New photos and videos are grouped into albums by time. A gap longer than this starts a new album."},
    {"key": "event_gps_jump_km", "group": "Album sorting", "type": "int", "default": 100, "min": 1, "max": 5000,
     "label": "Distance (km) that starts a new album",
     "help": "If two shots in a row are further apart than this (by GPS), a new album starts even with no time gap."},
    {"key": "folder_label_percent", "group": "Album sorting", "type": "int", "default": 80, "min": 50, "max": 100,
     "label": "Use the source folder's name when this % of an album came from it",
     "help": "Only folders with a real name count (\"Christmas 2008\", not \"DCIM\" or \"2012_04_29\")."},

    # ---- naming (stages 5, 6, 8)
    {"key": "album_label_source", "group": "File and album naming", "type": "choice", "default": "folder_place_date",
     "choices": [("folder_place_date", "Source folder name, else place, else date only (recommended)"),
                 ("place_date", "Place, else date only (ignore folder names)"),
                 ("date_only", "Date only")],
     "label": "New album names come from",
     "help": "Albums can always be renamed in Browse afterwards."},
    {"key": "album_date_style", "group": "File and album naming", "type": "choice", "default": "range",
     "choices": [("range", "Start and end date: 2018-05-04_to_2018-05-06_Title"),
                 ("start", "Start date only: 2018-05-04_Title")],
     "label": "Dates in album names", "help": "For albums that span more than one day."},
    {"key": "file_name_pattern", "group": "File and album naming", "type": "choice", "default": "dashed",
     "choices": [(k, _EXAMPLE.strftime(v[0]) + ".jpg") for k, v in FILE_NAME_PATTERNS.items()],
     "label": "File names",
     "help": "Files are named by when they were taken. Two from the same second get _1, _2 on the end."},

    # ---- review queues (web app; applies right away). Stage 10 still scores every category, so turning one
    # back on brings its queue back as it was.
    {"key": "review_meme", "group": "Review queues", "type": "bool", "default": True,
     "label": "Memes", "help": "Pictures with meme-style captions."},
    {"key": "review_text_only", "group": "Review queues", "type": "bool", "default": True,
     "label": "Text only", "help": "Screenshots, documents, receipts and other pictures of text."},
    {"key": "review_medical", "group": "Review queues", "type": "bool", "default": True,
     "label": "Medical", "help": "Close-ups of injuries, skin conditions and other medical photos."},
]
BY_KEY = {d["key"]: d for d in DEFINITIONS}
REVIEW_CATEGORIES = ("meme", "text_only", "medical")   # stage 10's categories, in display order


def ensure_table(conn) -> None:
    conn.executescript(SCHEMA)


def get(conn, key: str):
    d = BY_KEY[key]
    try:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    except Exception:          # table not created yet (old DB, test DB) -> default
        row = None
    if row is None:
        return d["default"]
    try:
        return validate(key, json.loads(row[0]))
    except (ValueError, TypeError):
        return d["default"]    # a hand-edited bad value never breaks a pipeline run


def all_values(conn) -> dict:
    return {k: get(conn, k) for k in BY_KEY}


def validate(key: str, value):
    """Returns the cleaned value or raises ValueError with a message fit to show the user."""
    d = BY_KEY.get(key)
    if d is None:
        raise ValueError(f"unknown setting {key!r}")
    if d["type"] == "int":
        try:
            v = int(value)
        except (TypeError, ValueError):
            raise ValueError(f"{d['label']}: enter a whole number")
        if not d["min"] <= v <= d["max"]:
            raise ValueError(f"{d['label']}: must be between {d['min']} and {d['max']}")
        return v
    if d["type"] == "text":
        v = " ".join(str(value if value is not None else "").split())
        if not v:
            raise ValueError(f"{d['label']}: can't be empty")
        if len(v) > d["max_len"]:
            raise ValueError(f"{d['label']}: at most {d['max_len']} characters")
        return v
    if d["type"] == "bool":
        if isinstance(value, str):
            return value.lower() in ("1", "true", "on", "yes")
        return bool(value)
    if value not in [c[0] for c in d["choices"]]:
        raise ValueError(f"{d['label']}: not one of the choices")
    return value


def set_value(conn, key: str, value, user_name: str | None = None):
    """Saves one setting. Returns (old, new). Storing the default removes the row (so later default changes apply)."""
    ensure_table(conn)
    new = validate(key, value)
    old = get(conn, key)
    if new == BY_KEY[key]["default"]:
        conn.execute("DELETE FROM settings WHERE key=?", (key,))
    else:
        conn.execute("INSERT INTO settings (key, value, updated_by) VALUES (?, ?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=datetime('now'), "
                     "updated_by=excluded.updated_by", (key, json.dumps(new), user_name))
    conn.commit()
    return old, new


def display(key: str, value) -> str:
    d = BY_KEY[key]
    if d["type"] == "bool":
        return "on" if value else "off"
    if d["type"] == "choice":
        return dict(d["choices"]).get(value, str(value))
    return str(value)


# ---- helpers the pipeline uses -------------------------------------------------------------------------------

def review_categories(conn) -> list[str]:
    """The review queues turned on in Settings, in display order."""
    return [c for c in REVIEW_CATEGORIES if get(conn, f"review_{c}")]


def file_stem(pattern_key: str, when: dt.datetime) -> str:
    return when.strftime(FILE_NAME_PATTERNS.get(pattern_key, FILE_NAME_PATTERNS["dashed"])[0])


# Any of the pipeline's own timestamp names, optionally with a _N collision suffix (stage11 renumber).
TIMESTAMP_NAME_RE = re.compile(
    r"^(" + "|".join(f"(?:{v[1]})" for v in FILE_NAME_PATTERNS.values()) + r")(?:_(\d+))?(\.[^.]+)$")


def album_date_part(style: str, start: str, end: str) -> str:
    """start/end are ISO datetimes. Same day -> just that date either way."""
    if start[:10] == end[:10] or style == "start":
        return start[:10]
    return f"{start[:10]}_to_{end[:10]}"
