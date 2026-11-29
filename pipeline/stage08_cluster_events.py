"""Stage 8 (runs before the physical move stages): cluster photos/videos into
events by date gap + GPS jump, and assign each event a label -- preferring a
human-assigned source folder name, falling back to date + offline-geocoded
place, falling back to just a date range.

Geocoding is batched into a single call against one RGeocoder instance
(mode=1, no internal multiprocessing pool) -- calling reverse_geocoder's
module-level `search()` once per event respawns a multiprocessing pool on
every call, which is disastrously slow across hundreds of events.
"""
import argparse
import datetime as dt
import math
import re
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
from pipeline.common import db
from pipeline.common import settings
from pipeline.common.naming import looks_human_assigned

STAGE_NAME = "08_cluster_events"

# Settings page values (pipeline/common/settings.py), loaded at the start of main(). These defaults match config.py's
# old constants so importing this module elsewhere behaves as before.
OPTS = {"gap_hours": config.EVENT_GAP_HOURS, "gps_jump_km": config.EVENT_GPS_JUMP_KM,
        "folder_threshold": config.FOLDER_LABEL_COHERENCE_THRESHOLD, "label_source": "folder_place_date",
        "date_style": "range"}


def load_options(conn) -> None:
    OPTS.update(gap_hours=settings.get(conn, "event_gap_hours"), gps_jump_km=settings.get(conn, "event_gps_jump_km"),
                folder_threshold=settings.get(conn, "folder_label_percent") / 100,
                label_source=settings.get(conn, "album_label_source"),
                date_style=settings.get(conn, "album_date_style"))

_SANITIZE_RE = re.compile(r"[^A-Za-z0-9]+")


def sanitize_label_part(name: str) -> str:
    cleaned = _SANITIZE_RE.sub("-", name.strip()).strip("-")
    return cleaned or "event"


def haversine_km(lat1, lon1, lat2, lon2) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlambda / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def build_clusters(members: list[dict]) -> list[list[dict]]:
    """members sorted by capture_datetime ascending."""
    clusters = []
    current = []
    last_gps = None
    for m in members:
        cdt = dt.datetime.fromisoformat(m["capture_datetime"])
        split = False
        if current:
            prev_dt = dt.datetime.fromisoformat(current[-1]["capture_datetime"])
            if (cdt - prev_dt).total_seconds() > OPTS["gap_hours"] * 3600:
                split = True
            elif last_gps and m["gps_lat"] is not None:
                dist = haversine_km(last_gps[0], last_gps[1], m["gps_lat"], m["gps_lon"])
                if dist > OPTS["gps_jump_km"]:
                    split = True
        if split:
            clusters.append(current)
            current = []
        current.append(m)
        if m["gps_lat"] is not None:
            last_gps = (m["gps_lat"], m["gps_lon"])
    if current:
        clusters.append(current)
    return clusters


def summarize_cluster(media_type: str, cluster: list[dict]) -> dict:
    start = min(m["capture_datetime"] for m in cluster)
    end = max(m["capture_datetime"] for m in cluster)
    date_part = settings.album_date_part(OPTS["date_style"], start, end)

    folder_counts = Counter(m["original_folder_name"] for m in cluster)
    top_folder, top_count = folder_counts.most_common(1)[0]
    folder_label = None
    if (OPTS["label_source"] == "folder_place_date" and top_count / len(cluster) >= OPTS["folder_threshold"]
            and looks_human_assigned(top_folder)):
        folder_label = f"{date_part}_{sanitize_label_part(top_folder)}"

    gps_members = [m for m in cluster if m["gps_lat"] is not None]
    centroid = None
    if gps_members:
        centroid = (
            sum(m["gps_lat"] for m in gps_members) / len(gps_members),
            sum(m["gps_lon"] for m in gps_members) / len(gps_members),
        )

    return {
        "media_type": media_type,
        "members": cluster,
        "date_part": date_part,
        "folder_label": folder_label,
        "centroid": centroid,
        "start_dt": start,
        "end_dt": end,
        "place_name": None,
        "label": None,
        "label_source": None,
        "is_scan_batch": 0,
        "family_root": None,
    }


def resolve_labels(summaries: list[dict], skip_geocode: bool) -> None:
    """Fills in .label/.label_source/.place_name in place, batching all
    geocode lookups into a single query."""
    needs_geocode_idx = []
    for i, s in enumerate(summaries):
        if s["label"]:
            continue  # scan-batch summaries arrive already labeled -- leave them alone
        if s["folder_label"]:
            s["label"], s["label_source"] = s["folder_label"], "original_folder_name"
        elif s["centroid"] and not skip_geocode and OPTS["label_source"] != "date_only":
            needs_geocode_idx.append(i)
        else:
            s["label"], s["label_source"] = s["date_part"], "auto_date_only"

    if not needs_geocode_idx:
        return

    try:
        import reverse_geocoder as rg

        geocoder = rg.RGeocoder(mode=1, verbose=False)
        coords = [summaries[i]["centroid"] for i in needs_geocode_idx]
        results = geocoder.query(coords)
    except Exception as e:
        print(f"  WARN: batch geocoding failed ({e}), falling back to date-only labels", file=sys.stderr)
        for i in needs_geocode_idx:
            s = summaries[i]
            s["label"], s["label_source"] = s["date_part"], "auto_date_only"
        return

    for i, result in zip(needs_geocode_idx, results):
        s = summaries[i]
        place = f"{result['name']}-{result['admin1']}"
        s["place_name"] = place
        s["label"] = f"{s['date_part']}_{sanitize_label_part(place)}"
        s["label_source"] = "auto_date_place"


def collect_summaries(conn, media_type: str) -> list[dict]:
    # event_id IS NULL matters, not just status='metadata_done': if a run
    # gets killed after this stage assigns event_id but before organize
    # (05/06) moves the status past 'metadata_done', a rerun would otherwise
    # still see these rows as "still needing clustering" and build a second,
    # duplicate set of events for the same files (found via exactly this
    # happening from a manually-interrupted run).
    rows = conn.execute(
        "SELECT id, original_folder_name, capture_datetime, gps_lat, gps_lon FROM files "
        "WHERE media_type=? AND status='metadata_done' AND capture_datetime IS NOT NULL "
        "AND is_scan_batch=0 AND event_id IS NULL "
        "ORDER BY capture_datetime ASC",
        (media_type,),
    ).fetchall()
    members = [dict(r) for r in rows]
    if not members:
        return []
    return [summarize_cluster(media_type, c) for c in build_clusters(members)]


_WORD_RE = re.compile(r"[_\-]+")


def humanize_folder_name(name: str) -> str:
    words = [w for w in _WORD_RE.split(name.strip()) if w]
    return " ".join(w if w.isdigit() else w.capitalize() for w in words) or name


def collect_scan_batch_summaries(conn, media_type: str) -> list[dict]:
    """Digitized old prints (anything under a source "historical/<family>/"
    folder -- see stage01_scan.py) skip date/GPS clustering entirely --
    their file mtime is scan date, not capture date, so it can't tell one
    physical photo album from another (or, just as badly, merge two
    unrelated albums scanned back-to-back). Their own immediate source
    folder -- a person or event name someone already sorted them into -- is
    the only reliable grouping signal, so one event per distinct (family,
    folder name) pair, always, regardless of scan date."""
    rows = conn.execute(
        "SELECT id, original_folder_name, family_root, capture_datetime FROM files "
        "WHERE media_type=? AND status='metadata_done' AND is_scan_batch=1 AND event_id IS NULL",
        (media_type,),
    ).fetchall()
    if not rows:
        return []

    groups: dict[tuple, list[dict]] = {}
    for r in rows:
        groups.setdefault((r["family_root"], r["original_folder_name"]), []).append(dict(r))

    summaries = []
    for (family_root, folder_name), members in groups.items():
        dates = [m["capture_datetime"] for m in members if m["capture_datetime"]]
        summaries.append({
            "media_type": media_type,
            "members": members,
            "start_dt": min(dates) if dates else "",
            "end_dt": max(dates) if dates else "",
            "centroid": None,
            "place_name": None,
            "label": humanize_folder_name(folder_name),
            "label_source": "scan_batch_folder",
            "is_scan_batch": 1,
            "family_root": family_root,
        })
    return summaries


def write_events(conn, summaries: list[dict]) -> int:
    count = 0
    for s in summaries:
        cur = conn.execute(
            "INSERT INTO events (media_type, label, label_source, start_datetime, end_datetime, "
            "centroid_lat, centroid_lon, place_name, file_count, is_scan_batch, family_root) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                s["media_type"], s["label"], s["label_source"], s["start_dt"], s["end_dt"],
                s["centroid"][0] if s["centroid"] else None,
                s["centroid"][1] if s["centroid"] else None,
                s["place_name"], len(s["members"]), s.get("is_scan_batch", 0), s.get("family_root"),
            ),
        )
        event_id = cur.lastrowid
        ids = [m["id"] for m in s["members"]]
        conn.executemany("UPDATE files SET event_id=? WHERE id=?", [(event_id, fid) for fid in ids])
        count += 1
    conn.commit()
    return count


def write_unknown_date_events(conn) -> int:
    count = 0
    for media_type in ("photo", "video"):
        unknown_rows = conn.execute(
            "SELECT id FROM files WHERE media_type=? AND status='metadata_done' "
            "AND capture_datetime IS NULL AND is_scan_batch=0 AND event_id IS NULL",
            (media_type,),
        ).fetchall()
        if not unknown_rows:
            continue
        cur = conn.execute(
            "INSERT INTO events (media_type, label, label_source, start_datetime, end_datetime, file_count) "
            "VALUES (?, ?, 'auto_date_only', '', '', ?)",
            (media_type, config.UNKNOWN_DATE_LABEL, len(unknown_rows)),
        )
        event_id = cur.lastrowid
        conn.executemany("UPDATE files SET event_id=? WHERE id=?", [(event_id, r["id"]) for r in unknown_rows])
        count += 1
    conn.commit()
    return count


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-geocode", action="store_true", help="Skip offline reverse geocoding (faster, date-only labels)")
    args = parser.parse_args()

    with db.get_conn() as conn:
        db.stage_start(conn, STAGE_NAME)
        load_options(conn)
        print(f"  settings: new album after {OPTS['gap_hours']}h or {OPTS['gps_jump_km']}km, "
              f"names from {OPTS['label_source']}, dates as {OPTS['date_style']}")
        try:
            all_summaries = []
            for media_type in ("photo", "video"):
                summaries = collect_summaries(conn, media_type)
                print(f"  {media_type}: {len(summaries)} candidate clusters")
                all_summaries.extend(summaries)

                scan_summaries = collect_scan_batch_summaries(conn, media_type)
                if scan_summaries:
                    print(f"  {media_type}: {len(scan_summaries)} historical-scan folder(s)")
                all_summaries.extend(scan_summaries)

            resolve_labels(all_summaries, args.no_geocode)
            total_events = write_events(conn, all_summaries)
            total_events += write_unknown_date_events(conn)

            db.stage_progress(conn, STAGE_NAME, total_events)
            db.stage_complete(conn, STAGE_NAME)
            print(f"Event clustering complete: {total_events} events created.")
        except Exception as e:
            db.stage_failed(conn, STAGE_NAME, str(e))
            raise


if __name__ == "__main__":
    main()
