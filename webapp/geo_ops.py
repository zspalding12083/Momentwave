"""Photo and video locations: look up a street address and write its
coordinates into the files selected on an album page -- GPS EXIF for photos,
the QuickTime GPSCoordinates tags (Keys and UserData, what phones and most
players read) for videos.

By default photos that already carry GPS (usually from the phone that took
them) are left alone -- that fix is more precise than a street address --
unless the user ticks "also replace existing locations". Like
set_event_date(), this is a deliberate user edit, so it rewrites the files
in place (via exiftool, keeping each file's modification time). The DB is
only updated for files whose new GPS actually reads back from the file, so
formats exiftool can't write (e.g. BMP) are reported instead of silently
recorded as located.
"""
import json
import os
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

import config

DONE_STATUSES = ("moved", "converted", "remuxed", "skipped_ok")
BATCH_SIZE = 400
# exiftool rewrites a whole video to add a tag, so keep those batches small
# enough to finish well inside one exiftool call's timeout.
VIDEO_BATCH_SIZE = 10

# OpenStreetMap's free geocoder. Its usage policy asks for an identifying
# User-Agent and at most one request per second (a person typing an address
# now and then is far below that).
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
USER_AGENT = config.GEOCODER_USER_AGENT


def geocode(address: str) -> list[dict]:
    """Returns up to 5 candidate matches: [{lat, lon, display_name}]."""
    query = urllib.parse.urlencode({"q": address, "format": "jsonv2", "limit": 5})
    req = urllib.request.Request(f"{NOMINATIM_URL}?{query}", headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=15) as resp:
        results = json.load(resp)
    return [
        {"lat": float(r["lat"]), "lon": float(r["lon"]), "display_name": r.get("display_name", "")}
        for r in results
    ]


# Places offered as one-tap picks in the Set location dialog, with their
# coordinates already looked up -- picking one needs no address search.
# Edit <library>/saved_places.json to add or change them (example: saved_places.example.json).
SAVED_PLACES_FILE = config.ORG_ROOT / "saved_places.json"


def saved_places() -> list[dict]:
    try:
        return json.loads(SAVED_PLACES_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def find_saved_place(text: str):
    """The saved place whose name or address is exactly `text` (any case)."""
    text = text.strip().lower()
    for p in saved_places():
        if text in (p["name"].lower(), p["address"].lower()):
            return p
    return None


# ------------------------------------------------- album location sections
# Photos within this distance of a section's first photo join that section.
SECTION_RADIUS_M = 300
# Reverse-geocoded section names, cached so each spot is looked up once
# (OpenStreetMap asks for at most one request per second).
PLACE_NAME_CACHE = config.ORG_ROOT / "place_names_cache.json"
MAX_LOOKUPS_PER_PAGE = 5


def _distance_m(lat1, lon1, lat2, lon2) -> float:
    import math
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = (math.sin((p2 - p1) / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2)
    return 6371000 * 2 * math.asin(math.sqrt(a))


def _reverse_name(lat: float, lon: float):
    """Short name for a spot ("Town Library, Springfield" or
    "Main Street, Springfield") from OpenStreetMap, or None if it can't be had."""
    query = urllib.parse.urlencode({"lat": lat, "lon": lon, "format": "jsonv2", "zoom": 17})
    req = urllib.request.Request(
        f"https://nominatim.openstreetmap.org/reverse?{query}", headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            r = json.load(resp)
    except Exception:
        return None
    addr = r.get("address") or {}
    place = r.get("name") or addr.get("road")
    town = next((addr[k] for k in ("village", "town", "hamlet", "city", "suburb", "county") if addr.get(k)), None)
    return ", ".join(x for x in (place, town) if x) or None


def _section_name(lat, lon, cache: dict, lookups_left: list) -> str:
    near = min(((_distance_m(lat, lon, p["lat"], p["lon"]), p["name"]) for p in saved_places()), default=None)
    if near and near[0] <= SECTION_RADIUS_M:
        return near[1]
    key = f"{lat:.3f},{lon:.3f}"
    if key not in cache and lookups_left[0] > 0:
        if lookups_left[0] < MAX_LOOKUPS_PER_PAGE:
            time.sleep(1)  # OpenStreetMap: at most one request per second
        lookups_left[0] -= 1
        name = _reverse_name(lat, lon)
        if name:
            cache[key] = name
    return cache.get(key) or f"Near {lat:.4f}, {lon:.4f}"


def location_sections(files):
    """Splits an album's files (already in display order) into sections by
    where they were taken, for the album page. Returns [(name, [files])] in
    order of each place's first photo, with "No location" last -- or None
    when the photos don't span 2+ places, so the page stays one grid."""
    sections = []  # [lat, lon, files]
    unplaced = []
    for f in files:
        lat, lon = f["gps_lat"], f["gps_lon"]
        if lat is None or lon is None or (lat == 0 and lon == 0):
            unplaced.append(f)
            continue
        home = next((s for s in sections if _distance_m(lat, lon, s[0], s[1]) <= SECTION_RADIUS_M), None)
        if home:
            home[2].append(f)
        else:
            sections.append([lat, lon, [f]])
    if len(sections) < 2:
        return None

    try:
        cache = json.loads(PLACE_NAME_CACHE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cache = {}
    before = dict(cache)
    lookups_left = [MAX_LOOKUPS_PER_PAGE]
    result = [(_section_name(lat, lon, cache, lookups_left), members) for lat, lon, members in sections]
    if cache != before:
        try:
            PLACE_NAME_CACHE.write_text(json.dumps(cache, indent=1), encoding="utf-8")
        except OSError:
            pass
    if unplaced:
        result.append(("No location", unplaced))
    return result


def _missing_gps(row) -> bool:
    return row["gps_lat"] is None or row["gps_lon"] is None or (row["gps_lat"] == 0 and row["gps_lon"] == 0)


def _selected_files(conn, file_ids: list[int]) -> list:
    """Live photos and videos among file_ids. `path` is the file actually
    kept and played -- for a converted video that's the .mp4, not the
    original it was made from."""
    if not file_ids:
        return []
    marks = ",".join("?" * len(file_ids))
    return conn.execute(
        f"SELECT id, media_type, gps_lat, gps_lon, "
        f"  CASE WHEN media_type='video' THEN COALESCE(conversion_output_path, current_path) "
        f"       ELSE current_path END AS path "
        f"FROM files WHERE id IN ({marks}) "
        f"AND media_type IN ('photo','video') AND status IN {DONE_STATUSES}",
        list(file_ids),
    ).fetchall()


def location_counts(conn, file_ids: list[int]) -> dict:
    rows = _selected_files(conn, file_ids)
    return {"total": len(rows), "missing": sum(1 for r in rows if _missing_gps(r))}


def _safe_argfile_path(p: str) -> bool:
    # exiftool reads its argfile one argument per line, so a file name with a
    # line break (or one starting with "-") could smuggle in extra options.
    return bool(p) and "\n" not in p and "\r" not in p and not p.startswith("-")


def _run_exiftool(args: list[str], paths: list[str]) -> subprocess.CompletedProcess:
    # Paths go through an argfile (-@) rather than the command line so a
    # 5000-photo album doesn't hit the OS argument-length limit. Odd names
    # that can't go in an argfile safely are passed after "--" instead.
    odd = [p for p in paths if not _safe_argfile_path(p)]
    paths = [p for p in paths if _safe_argfile_path(p)]
    for p in odd:
        subprocess.run(["exiftool", *args, "--", p], capture_output=True, text=True, timeout=120)
    with tempfile.NamedTemporaryFile("w", suffix=".args", delete=False, encoding="utf-8") as f:
        f.write("\n".join(paths) + "\n")
        argfile = f.name
    try:
        return subprocess.run(["exiftool", *args, "-@", argfile], capture_output=True, text=True, timeout=600)
    finally:
        os.unlink(argfile)


def _write_batch(paths: list[str], lat: float, lon: float) -> set[str]:
    """Writes GPS to each path; returns the paths whose GPS now reads back
    as (lat, lon)."""
    # -m: go ahead despite *minor* problems in the file (exiftool still
    # refuses on serious ones). Without it, any photo with slightly damaged
    # camera maker notes -- e.g. "Truncated MakerNotes directory" on some
    # Olympus JPEGs -- silently refused the GPS write.
    _run_exiftool(
        [
            "-m", "-overwrite_original", "-P", "-n",
            f"-GPSLatitude={abs(lat)}", f"-GPSLatitudeRef={'N' if lat >= 0 else 'S'}",
            f"-GPSLongitude={abs(lon)}", f"-GPSLongitudeRef={'E' if lon >= 0 else 'W'}",
        ],
        paths,
    )
    ok = _read_back(paths, lat, lon)
    # Formats without an EXIF block (GIF) take the GPS as XMP, which has no
    # Ref tags -- the sign must ride on the value, or a western longitude
    # lands in the east and the read-back above rejects it.
    retry = [p for p in paths if p not in ok]
    if retry:
        _run_exiftool(
            ["-m", "-overwrite_original", "-P", "-n", f"-XMP:GPSLatitude={lat}", f"-XMP:GPSLongitude={lon}"],
            retry,
        )
        ok |= _read_back(retry, lat, lon)
    return ok


def _write_video_batch(paths: list[str], lat: float, lon: float) -> set[str]:
    """Same as _write_batch, for videos. The value is "lat lon alt" with
    signed degrees (-n); exiftool's read-back composites GPSLatitude /
    GPSLongitude from it, so _read_back works unchanged. Tested on this
    library's MP4s: the GPS reads back and the video still decodes end to
    end at its original length."""
    value = f"{lat} {lon} 0"
    _run_exiftool(
        ["-m", "-overwrite_original", "-P", "-n",
         f"-Keys:GPSCoordinates={value}", f"-UserData:GPSCoordinates={value}"],
        paths,
    )
    return _read_back(paths, lat, lon)


def _read_back(paths: list[str], lat: float, lon: float) -> set[str]:
    result = _run_exiftool(["-j", "-n", "-GPSLatitude", "-GPSLongitude"], paths)
    try:
        entries = json.loads(result.stdout or "[]")
    except json.JSONDecodeError:
        return set()
    ok = set()
    for e in entries:
        try:
            if abs(float(e["GPSLatitude"]) - lat) < 1e-5 and abs(float(e["GPSLongitude"]) - lon) < 1e-5:
                ok.add(e["SourceFile"])
        except (KeyError, TypeError, ValueError):
            continue
    return ok


def set_files_location(conn, file_ids: list[int], lat: float, lon: float, overwrite: bool = False) -> tuple[bool, str]:
    if not (-90 <= lat <= 90 and -180 <= lon <= 180) or (lat == 0 and lon == 0):
        return False, "invalid coordinates"
    rows = _selected_files(conn, file_ids)
    if not rows:
        return False, "no photos or videos selected"
    targets = [r for r in rows if overwrite or _missing_gps(r)]
    skipped = len(rows) - len(targets)
    by_path = {r["path"]: r["id"] for r in targets if r["path"] and Path(r["path"]).exists()}
    photo_paths = [r["path"] for r in targets if r["media_type"] == "photo" and r["path"] in by_path]
    video_paths = [r["path"] for r in targets if r["media_type"] == "video" and r["path"] in by_path]

    written = 0
    for paths, size, write in ((photo_paths, BATCH_SIZE, _write_batch),
                               (video_paths, VIDEO_BATCH_SIZE, _write_video_batch)):
        for i in range(0, len(paths), size):
            ok = write(paths[i:i + size], lat, lon)
            for p in ok:
                conn.execute(
                    "UPDATE files SET gps_lat=?, gps_lon=?, updated_at=datetime('now') WHERE id=?",
                    (lat, lon, by_path[p]),
                )
            conn.commit()
            written += len(ok)

    kinds = {r["media_type"] for r in rows}
    noun = "file(s)" if len(kinds) > 1 else ("video(s)" if kinds == {"video"} else "photo(s)")
    msg = f"Location saved to {written} {noun}."
    if skipped:
        msg += f" {skipped} already had a location and were left alone."
    failed = len(targets) - written
    if failed:
        msg += f" {failed} couldn't be written (missing file or a format that can't hold GPS, like BMP)."
    return True, msg
