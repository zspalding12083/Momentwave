"""Capture-date resolution with sanity clamping.

Tries EXIF/QuickTime date fields in priority order, then falls back to the
file's last-modified time. Any candidate outside a plausible range (camera
clocks reset to garbage values are common -- e.g. a file observed with an
mtime resolving to the year 2446) is rejected and the next candidate tried.
"""
import datetime as dt
from typing import Optional

import config

_CANDIDATE_FIELDS = [
    ("DateTimeOriginal", "exif_datetime_original"),
    ("CreateDate", "exif_create_date"),
    ("MediaCreateDate", "exif_media_create_date"),
    ("TrackCreateDate", "exif_track_create_date"),
]

_EXIF_FORMATS = ("%Y:%m:%d %H:%M:%S", "%Y:%m:%d %H:%M:%S%z")


def _parse_exif_dt(value: str) -> Optional[dt.datetime]:
    if not value:
        return None
    value = value.strip()
    if value.startswith("0000") or not value:
        return None
    for fmt in _EXIF_FORMATS:
        try:
            parsed = dt.datetime.strptime(value[: len(fmt) + 2], fmt)
            return parsed.replace(tzinfo=None)
        except ValueError:
            continue
    return None


def _in_sane_range(candidate: dt.datetime) -> bool:
    lower = dt.datetime(config.MIN_SANE_YEAR, 1, 1)
    upper = dt.datetime.now() + dt.timedelta(days=1)
    return lower <= candidate <= upper


def resolve_capture_date(exif_json: dict, mtime: dt.datetime) -> tuple[Optional[str], str]:
    """Returns (iso_datetime_or_None, source_label)."""
    for field, source in _CANDIDATE_FIELDS:
        raw = exif_json.get(field)
        if not raw:
            continue
        parsed = _parse_exif_dt(str(raw))
        if parsed and _in_sane_range(parsed):
            return parsed.isoformat(), source

    if mtime and _in_sane_range(mtime):
        return mtime.isoformat(), "file_mtime"

    return None, "unknown"
