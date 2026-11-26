"""Stage 2: extract EXIF/QuickTime metadata (photos+videos) and codec info (videos).

Batches exiftool calls (many files per invocation) for photos+videos to
amortize process startup cost across 148k files. ffprobe has no batch mode,
so video codec inspection runs one-per-file across a thread pool.

Idempotent: only processes rows still at status='scanned'; a crash mid-run
leaves the rest at 'scanned' for the next invocation to pick up.
"""
import argparse
import datetime as dt
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
from pipeline.common import db
from pipeline.common.dates import resolve_capture_date

STAGE_NAME = "02_extract_metadata"
EXIFTOOL_BATCH_SIZE = 300
FFPROBE_WORKERS = 8

EXIF_TAGS = [
    "-DateTimeOriginal", "-CreateDate", "-MediaCreateDate", "-TrackCreateDate",
    "-GPSLatitude", "-GPSLongitude",
]


def run_exiftool_batch(paths: list[str]) -> dict[str, dict]:
    """Returns {path: exif_dict}."""
    cmd = ["exiftool", "-j", "-n"] + EXIF_TAGS + paths
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    except subprocess.TimeoutExpired:
        print(f"  WARN: exiftool batch timed out ({len(paths)} files)", file=sys.stderr)
        return {}
    if not result.stdout:
        return {}
    try:
        entries = json.loads(result.stdout)
    except json.JSONDecodeError:
        print(f"  WARN: exiftool batch produced unparseable JSON", file=sys.stderr)
        return {}
    return {e["SourceFile"]: e for e in entries}


def run_ffprobe(path: str) -> dict:
    cmd = [
        "ffprobe", "-v", "quiet", "-print_format", "json",
        "-show_streams", "-show_format", path,
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        data = json.loads(result.stdout) if result.stdout else {}
    except (subprocess.TimeoutExpired, json.JSONDecodeError):
        return {}

    video_codec = audio_codec = None
    width = height = None
    for stream in data.get("streams", []):
        if stream.get("codec_type") == "video" and video_codec is None:
            video_codec = stream.get("codec_name")
            width = stream.get("width")
            height = stream.get("height")
        elif stream.get("codec_type") == "audio" and audio_codec is None:
            audio_codec = stream.get("codec_name")

    fmt = data.get("format", {})
    duration = fmt.get("duration")
    container = fmt.get("format_name")

    return {
        "video_codec": video_codec,
        "audio_codec": audio_codec,
        "container": container,
        "duration_seconds": float(duration) if duration else None,
        "width": width,
        "height": height,
    }


def process_batch(conn, rows) -> int:
    paths = [r["original_path"] for r in rows]
    exif_by_path = run_exiftool_batch(paths)

    video_rows = [r for r in rows if r["media_type"] == "video"]
    ffprobe_by_path = {}
    if video_rows:
        with ThreadPoolExecutor(max_workers=FFPROBE_WORKERS) as pool:
            futures = {pool.submit(run_ffprobe, r["original_path"]): r["original_path"] for r in video_rows}
            for fut in as_completed(futures):
                ffprobe_by_path[futures[fut]] = fut.result()

    for r in rows:
        path = r["original_path"]
        exif = exif_by_path.get(path, {})
        mtime = dt.datetime.fromisoformat(r["mtime_raw"]) if r["mtime_raw"] else None
        capture_dt, source = resolve_capture_date(exif, mtime)

        gps_lat = exif.get("GPSLatitude")
        gps_lon = exif.get("GPSLongitude")

        video_info = ffprobe_by_path.get(path, {})

        conn.execute(
            """UPDATE files SET
                 capture_datetime = ?, capture_date_source = ?,
                 gps_lat = ?, gps_lon = ?,
                 video_codec = ?, audio_codec = ?, container = ?,
                 duration_seconds = ?, width = ?, height = ?,
                 status = 'metadata_done', updated_at = datetime('now')
               WHERE id = ?""",
            (
                capture_dt, source, gps_lat, gps_lon,
                video_info.get("video_codec"), video_info.get("audio_codec"),
                video_info.get("container"), video_info.get("duration_seconds"),
                video_info.get("width"), video_info.get("height"),
                r["id"],
            ),
        )
    conn.commit()
    return len(rows)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, help="Process at most N files (subset testing)")
    args = parser.parse_args()

    with db.get_conn() as conn:
        db.stage_start(conn, STAGE_NAME)
        try:
            total = 0
            while True:
                query = "SELECT id, original_path, media_type, mtime_raw FROM files WHERE status='scanned' AND media_type IN ('photo','video') LIMIT ?"
                batch_limit = EXIFTOOL_BATCH_SIZE
                if args.limit:
                    batch_limit = min(batch_limit, args.limit - total)
                    if batch_limit <= 0:
                        break
                rows = conn.execute(query, (batch_limit,)).fetchall()
                if not rows:
                    break
                n = process_batch(conn, rows)
                total += n
                db.stage_progress(conn, STAGE_NAME, total)
                print(f"  ...{total} files processed", flush=True)
            db.stage_complete(conn, STAGE_NAME)
            print(f"Metadata extraction complete: {total} files processed.")
        except Exception as e:
            db.stage_failed(conn, STAGE_NAME, str(e))
            raise


if __name__ == "__main__":
    main()
