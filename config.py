"""Momentwave settings.

Every setting can come from an environment variable, or from a `settings.env`
file next to this one (KEY=value lines; see settings.env.example). Paths
default to folders under ~/Momentwave.
"""
import os
from pathlib import Path

_HERE = Path(__file__).resolve().parent

# The release this code belongs to (see RELEASING.md). Shown at the bottom of the Settings page.
VERSION = (_HERE / "VERSION").read_text().strip()


def _load_settings_file(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


SETTINGS_FILE = Path(os.environ.get("MOMENTWAVE_SETTINGS", _HERE / "settings.env"))
_load_settings_file(SETTINGS_FILE)


def _path(name: str, default: Path) -> Path:
    return Path(os.environ.get(name) or default).expanduser()


def _flag(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


_BASE = _path("MOMENTWAVE_HOME", Path.home() / "Momentwave")

# Where your messy photo / video folders are (read and moved from; see README).
SOURCE_PICS = _path("MOMENTWAVE_SOURCE_PICS", _BASE / "import" / "pics")
SOURCE_VIDEOS = _path("MOMENTWAVE_SOURCE_VIDEOS", _BASE / "import" / "videos")

# The organized library Momentwave builds and serves.
ORG_ROOT = _path("MOMENTWAVE_LIBRARY", _BASE / "library")
PHOTOS_ROOT = ORG_ROOT / "Photos"
VIDEOS_ROOT = ORG_ROOT / "Videos"
HISTORICAL_ROOT = ORG_ROOT / "Historical"
TRASH_ROOT = ORG_ROOT / "_trash"
THUMBS_ROOT = ORG_ROOT / "_thumbs"
FACE_THUMBS_ROOT = ORG_ROOT / "_face_thumbs"
UNKNOWN_DATE_LABEL = "_unknown_date"

DB_PATH = _path("MOMENTWAVE_DB", ORG_ROOT / "media_library.db")
# Web app log: rotated at 5 MB, 3 old copies kept (webapp.log.1-.3).
WEBAPP_LOG = _path("MOMENTWAVE_LOG", ORG_ROOT / "webapp.log")
# File checksums (tools/checksums.py) -- its own database, so it survives if media_library.db is damaged.
CHECKSUM_DB = _path("MOMENTWAVE_CHECKSUM_DB", ORG_ROOT / "file_checksums.db")
# Email alert settings (SMTP login); chmod 600, also editable on the Settings page.
ALERTS_ENV = _path("MOMENTWAVE_ALERTS", Path.home() / ".config" / "momentwave" / "alerts.env")

# Directories/paths under the source trees that must never be scanned as media.
SKIP_DIR_NAMES = {"system volume information", "converted", "repaired", "organized"}

PHOTO_EXTENSIONS = {"jpg", "jpeg", "png", "heic", "heif", "tif", "tiff", "gif", "bmp", "webp", "jp2", "jpf"}
VIDEO_EXTENSIONS = {"mov", "avi", "flv", "mpg", "mpeg", "qt", "wmv", "mkv", "mp4", "m4v", "webm", "3gp", "3gpp", "dat"}
SIDECAR_EXTENSIONS = {"aae"}
KNOWN_JUNK_EXTENSIONS = {
    "thm", "ithmb",  # iPod/camera thumbnail cache
    "pdf", "doc", "docx", "pub", "zip", "dll", "ini", "config",
    "db", "exe", "lnk", "url", "xlsx", "xls",
}

# Date sanity clamp
MIN_SANE_YEAR = int(os.environ.get("MOMENTWAVE_MIN_YEAR", 1990))

# Event clustering defaults: the web app's Settings page (pipeline/common/settings.py) decides these now.
EVENT_GAP_HOURS = 48
EVENT_GPS_JUMP_KM = 100
FOLDER_LABEL_COHERENCE_THRESHOLD = 0.8

# Historical scans (digitized old prints) live under a source folder named
# HISTORICAL_DIR_NAME, one level further down by family archive, e.g.:
#   pics/historical/novak/1978_wedding/scan001.jpg
#   pics/historical/garcia/grandparents_farm/scan002.jpg
# Their file dates are scan dates, not capture dates, so instead of date/GPS
# clustering they're grouped by their own subfolder name (see
# stage08_cluster_events.py) and organized under HISTORICAL_ROOT/<Family>/.
HISTORICAL_DIR_NAME = os.environ.get("MOMENTWAVE_HISTORICAL_DIR", "historical")
# Optional: family archive folder names you expect (comma separated). Any
# other folder under historical/ still works as its own archive.
KNOWN_FAMILY_ROOTS = {s.strip().lower() for s in os.environ.get("MOMENTWAVE_FAMILIES", "").split(",") if s.strip()}

# Video conversion
MIN_FREE_GB = int(os.environ.get("MOMENTWAVE_MIN_FREE_GB", 20))
# Not read by 07_convert_videos any more: it takes quality from the Settings page (pipeline/common/settings.py).
CONVERT_CRF = 20
CONVERT_PRESET = "slow"
CONVERT_AUDIO_BITRATE = "128k"

# Dedup
PHASH_HAMMING_THRESHOLD = 8

# Photos never to treat as duplicates of each other: professional / theme-park
# photo-pass downloads (several near-identical frames and crops of one pose,
# all wanted), plus every copy of them elsewhere (matched by original filename
# + capture time). Regexes against the original source folder name,
# case-insensitive. Add your own with MOMENTWAVE_KEEP_ALL_FOLDERS (comma separated).
SKIP_SIMILAR_FOLDER_PATTERNS = [r"photo ?pass", r"^professional photos?"] + [
    s.strip() for s in os.environ.get("MOMENTWAVE_KEEP_ALL_FOLDERS", "").split(",") if s.strip()]

# EXIF Software values that mean a photo was re-saved by an editor rather
# being the camera's/phone's own file (those write their version, e.g.
# "Ver.1.03", "12.1"). The untouched camera original is the first thing every
# duplicate keeper rule prefers.
EDITOR_SOFTWARE_PATTERN = (r"photoshop|picasa|gimp|lightroom|snapseed|instagram|windows photo|photo gallery|paint|"
                           r"adobe|google|iphoto|aperture|acdsee|pixelmator|vsco|facetune|picsart")

# Preferred source folder when choosing which copy of a duplicate to keep,
# lowest first: cloud-export dumps (e.g. AmazonPhotos), then folders named only
# by date ("Party 10-26-08", "2008_11_27"), then descriptive album names.
KEEP_FOLDER_RANK = [(r"^amazonphotos", 0), (r"\d{1,4}[-_.]\d{1,2}[-_.]\d{2,4}", 1)]

# Web app
WEBAPP_HOST = os.environ.get("MOMENTWAVE_BIND", "127.0.0.1")   # 0.0.0.0 to reach it from other devices
WEBAPP_PORT = int(os.environ.get("MOMENTWAVE_PORT", 8420))
# systemd user unit that runs the web app (e.g. momentwave.service). Lets Settings -> Data location stop the
# app, move the library and start it again; without it, moving is done from the command line.
WEBAPP_SERVICE = os.environ.get("MOMENTWAVE_SERVICE", "")
# Set when a reverse proxy (Caddy, nginx, a tunnel) sits in front of the app:
# trusts its X-Forwarded-For/Proto headers (one hop) and marks the login
# cookie Secure so it's only ever sent over HTTPS.
BEHIND_PROXY = _flag("MOMENTWAVE_BEHIND_PROXY")
SECURE_COOKIES = _flag("MOMENTWAVE_SECURE_COOKIES", BEHIND_PROXY)
# Address lookups (typing an address to set GPS) use OpenStreetMap Nominatim.
GEOCODER_USER_AGENT = os.environ.get("MOMENTWAVE_GEOCODER_UA", f"Momentwave/{VERSION} (self-hosted photo library)")
