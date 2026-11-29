"""Stage 19: give short clips -- nearly all of them Live Photo videos -- the
people and GPS location of the still photo they were taken with.

Face detection only runs on photos (stage13). A Live Photo's clip shows the
same moment as its photo, so instead of running a second detector on video
frames, each clip of MAX_SECONDS or less is matched to its photo and copies
the photo's named people. That makes "people" search find the clip too.
Longer videos aren't Live Photos; people in them are tagged by hand in the
viewer ("+ Tag person").

Matching: filenames can't be trusted (IMG_1234 numbers repeat across years
and folders), so a clip's candidates are the live photos captured within
MAX_TIME_GAP seconds of it, and the one whose perceptual hash is closest to
the clip's frame wins -- provided it's within MAX_PHASH_DISTANCE (measured
on this library: true pairs are mostly 8-16 bits apart; unrelated pictures
~32). Clips with no candidate close enough are left alone.

What a link copies:
  - each named (not ignored) person on the photo who isn't already on the
    clip, as a 'detected' face row with the photo's face box (a Live
    Photo's frame has the same framing), no embedding (so it never joins a
    face cluster), and written_back=1 (videos never get face metadata
    written into the file -- see faces_ops._build_region_payload).
    Names copied before are remembered in live_clip_copied_names and never
    copied again, so removing one from a clip by hand sticks.
  - the photo's GPS, only if the clip has none. Database only -- the video
    file itself is not modified.

Idempotent and incremental: re-run any time (e.g. after naming more faces)
to pick up new names; existing links are reused, not recomputed.

  python3 pipeline/stage19_pair_live_clips.py            # apply
  python3 pipeline/stage19_pair_live_clips.py --dry-run  # report only
"""
import argparse
import bisect
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline.common import db

STAGE_NAME = "19_pair_live_clips"
DONE_STATUSES = ("moved", "converted", "remuxed", "skipped_ok")
MAX_SECONDS = 3.0
MAX_TIME_GAP = 3.0
MAX_PHASH_DISTANCE = 20


def _hamming(a: str, b: str) -> int:
    return bin(int(a, 16) ^ int(b, 16)).count("1")


def _parse(dt: str) -> datetime:
    return datetime.fromisoformat(dt[:19])


def link_new_clips(conn) -> int:
    """Finds a photo for every short clip that has no link yet."""
    clips = conn.execute(
        f"SELECT id, capture_datetime, phash FROM files "
        f"WHERE media_type='video' AND status IN {DONE_STATUSES} AND duration_seconds <= ? "
        f"AND capture_datetime IS NOT NULL AND phash IS NOT NULL "
        f"AND id NOT IN (SELECT video_id FROM live_clip_links)",
        (MAX_SECONDS,),
    ).fetchall()
    if not clips:
        return 0
    photos = conn.execute(
        f"SELECT id, capture_datetime, phash FROM files "
        f"WHERE media_type='photo' AND status IN {DONE_STATUSES} "
        f"AND capture_datetime IS NOT NULL AND phash IS NOT NULL ORDER BY capture_datetime"
    ).fetchall()
    times = [_parse(p["capture_datetime"]) for p in photos]
    linked = 0
    for v in clips:
        t = _parse(v["capture_datetime"])
        lo = bisect.bisect_left(times, t.fromtimestamp(t.timestamp() - MAX_TIME_GAP))
        best = None
        for j in range(lo, len(photos)):
            gap = (times[j] - t).total_seconds()
            if gap > MAX_TIME_GAP:
                break
            if abs(gap) > MAX_TIME_GAP:
                continue
            d = _hamming(v["phash"], photos[j]["phash"])
            # closest picture first; closest in time breaks a tie
            key = (d, abs(gap))
            if best is None or key < best[0]:
                best = (key, photos[j]["id"])
        if best and best[0][0] <= MAX_PHASH_DISTANCE:
            conn.execute(
                "INSERT INTO live_clip_links (video_id, photo_id, phash_distance) VALUES (?, ?, ?)",
                (v["id"], best[1], best[0][0]),
            )
            linked += 1
    return linked


def copy_people(conn) -> int:
    rows = conn.execute(
        f"SELECT l.video_id, fc.person_name, fc.region_x, fc.region_y, fc.region_w, fc.region_h "
        f"FROM live_clip_links l "
        f"JOIN files v ON v.id = l.video_id AND v.status IN {DONE_STATUSES} "
        f"JOIN files p ON p.id = l.photo_id AND p.status IN {DONE_STATUSES} "
        f"JOIN faces fc ON fc.file_id = l.photo_id AND fc.person_name IS NOT NULL AND fc.ignored = 0 "
        f"WHERE NOT EXISTS (SELECT 1 FROM live_clip_copied_names c "
        f"                  WHERE c.video_id = l.video_id AND c.person_name = fc.person_name) "
        f"AND NOT EXISTS (SELECT 1 FROM faces x WHERE x.file_id = l.video_id "
        f"                AND x.person_name = fc.person_name AND x.ignored = 0) "
        f"GROUP BY l.video_id, fc.person_name"
    ).fetchall()
    for r in rows:
        conn.execute(
            "INSERT INTO faces (file_id, source, person_name, region_x, region_y, region_w, region_h, "
            "ignored, written_back) VALUES (?, 'detected', ?, ?, ?, ?, ?, 0, 1)",
            (r["video_id"], r["person_name"], r["region_x"], r["region_y"], r["region_w"], r["region_h"]),
        )
        conn.execute(
            "INSERT OR IGNORE INTO live_clip_copied_names (video_id, person_name) VALUES (?, ?)",
            (r["video_id"], r["person_name"]),
        )
    return len(rows)


def copy_gps(conn) -> int:
    rows = conn.execute(
        f"SELECT l.video_id, p.gps_lat, p.gps_lon FROM live_clip_links l "
        f"JOIN files v ON v.id = l.video_id AND v.status IN {DONE_STATUSES} "
        f"JOIN files p ON p.id = l.photo_id "
        f"WHERE v.gps_lat IS NULL AND p.gps_lat IS NOT NULL AND p.gps_lon IS NOT NULL"
    ).fetchall()
    for r in rows:
        conn.execute(
            "UPDATE files SET gps_lat=?, gps_lon=?, updated_at=datetime('now') WHERE id=?",
            (r["gps_lat"], r["gps_lon"], r["video_id"]),
        )
        conn.execute("UPDATE live_clip_links SET gps_copied=1 WHERE video_id=?", (r["video_id"],))
    return len(rows)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    with db.get_conn() as conn:
        db.stage_start(conn, STAGE_NAME)
        try:
            linked = link_new_clips(conn)
            people = copy_people(conn)
            gps = copy_gps(conn)
            total = conn.execute("SELECT COUNT(*) FROM live_clip_links").fetchone()[0]
            if args.dry_run:
                conn.rollback()
                print("DRY RUN -- nothing saved.")
            else:
                conn.commit()
            db.stage_complete(conn, STAGE_NAME)
            print(f"Live clips: {linked} newly paired ({total} paired in all), "
                  f"{people} people copied, {gps} GPS locations copied.")
        except Exception as e:
            conn.rollback()
            db.stage_failed(conn, STAGE_NAME, str(e))
            raise


if __name__ == "__main__":
    main()
