"""One-off remediation: re-encode already-converted videos that came out of
stage07's full_reencode() carrying a full-range ("yuvj420p"/"pc") color tag.

MJPEG sources are full-range by JPEG convention; stage07's original
-pix_fmt yuv420p fix only corrected chroma subsampling, not color range, so
these files kept the deprecated full-range tag. Desktop/ffmpeg-based players
decode them fine (lenient), but iOS/Safari's hardware decoder silently
refuses to play them at all -- exactly the same failure mode stage07's own
-pix_fmt comment already describes, just from the color-range half of it
rather than the chroma half. Now that stage07 encodes with
scale=out_range=tv + -color_range tv, this script re-runs that corrected
command against every existing full_reencode output that still has the old
tag, replacing the file in place. Never touches the original source file.
"""
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
from pipeline.common import db
from pipeline.stage07_convert_videos import full_reencode

STAGE_NAME = "15_fix_full_range_videos"


def probe_color_range(path: str) -> str | None:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=color_range", "-of", "csv=p=0", path],
            capture_output=True, text=True, timeout=15,
        )
        return out.stdout.strip() or None
    except (subprocess.TimeoutExpired, OSError):
        return None


def probe_duration(path: str) -> float | None:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
            capture_output=True, text=True, timeout=15,
        )
        val = out.stdout.strip()
        return float(val) if val and val != "N/A" else None
    except (subprocess.TimeoutExpired, OSError, ValueError):
        return None


def find_candidates(conn) -> list:
    rows = conn.execute(
        "SELECT id, current_path, conversion_output_path FROM files "
        "WHERE status='converted' AND conversion_action='full_reencode' "
        "AND current_path IS NOT NULL AND conversion_output_path IS NOT NULL"
    ).fetchall()
    candidates = []
    for r in rows:
        if not Path(r["conversion_output_path"]).exists():
            continue
        if probe_color_range(r["conversion_output_path"]) == "pc":
            candidates.append(r)
    return candidates


def fix_one(conn, r) -> bool:
    src = Path(r["current_path"])
    dest = Path(r["conversion_output_path"])
    if not src.exists():
        conn.execute(
            "UPDATE files SET error_message=? WHERE id=?",
            (f"range-fix skipped: original source missing at {src}", r["id"]),
        )
        conn.commit()
        return False

    tmp = dest.with_suffix(".rangefix.tmp.mp4")
    tmp.unlink(missing_ok=True)
    ok = full_reencode(src, tmp)
    if not ok or not tmp.exists():
        tmp.unlink(missing_ok=True)
        return False

    new_duration = probe_duration(str(tmp))
    if not new_duration or new_duration < 1.0:
        tmp.unlink(missing_ok=True)
        return False

    tmp.replace(dest)
    conn.execute(
        "UPDATE files SET duration_seconds=?, updated_at=datetime('now') WHERE id=?",
        (new_duration, r["id"]),
    )
    conn.commit()
    return True


def main():
    with db.get_conn() as conn:
        db.stage_start(conn, STAGE_NAME)
        try:
            print("Scanning already-converted videos for the deprecated full-range tag...")
            candidates = find_candidates(conn)
            print(f"Found {len(candidates)} affected video(s). Re-encoding...")
            fixed = 0
            failed = 0
            for i, r in enumerate(candidates, 1):
                if fix_one(conn, r):
                    fixed += 1
                else:
                    failed += 1
                    print(f"  FAILED: file {r['id']} ({r['current_path']})")
                if i % 10 == 0 or i == len(candidates):
                    db.stage_progress(conn, STAGE_NAME, i)
                    print(f"  ...{i}/{len(candidates)} processed ({fixed} fixed, {failed} failed)", flush=True)
            db.stage_complete(conn, STAGE_NAME)
            print(f"Done: {fixed} fixed, {failed} failed out of {len(candidates)} candidates.")
        except Exception as e:
            db.stage_failed(conn, STAGE_NAME, str(e))
            raise


if __name__ == "__main__":
    main()
