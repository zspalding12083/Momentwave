"""Stage 7: bring every video to a uniform MP4 (H.264+AAC) format, doing the
cheapest thing that gets there for each file (checked via ffprobe data
recorded in stage 2, not by extension):

  none_needed         already .mp4 + H.264 + (AAC or no audio)   -> nothing to do
  remux               H.264 + (AAC or no audio), wrong container -> lossless `ffmpeg -c copy` to .mp4
  audio_only_reencode H.264 video, non-AAC audio                -> `-c:v copy -c:a aac`
  full_reencode        anything else                             -> libx264 CRF20/preset slow + AAC 128k
                                                                     (settings match convert_videos.sh),
                                                                     with an error-tolerant re-encode and
                                                                     raw-stream-copy fallback for corrupt files.

Originals are NEVER deleted or overwritten -- a converted/remuxed file is
always a new file alongside the (already renamed/moved) original. Checks
free disk space before every conversion and halts cleanly (safe to resume)
if it drops below config.MIN_FREE_GB.
"""
import argparse
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
from pipeline.common import db
from pipeline.common.fsops import unique_dest

STAGE_NAME = "07_convert_videos"

AAC_OK = {"aac", None}


class LowDiskSpace(Exception):
    pass


def check_disk_space():
    free_gb = shutil.disk_usage(config.ORG_ROOT).free / 1e9
    if free_gb < config.MIN_FREE_GB:
        raise LowDiskSpace(f"free space {free_gb:.1f}GB below floor {config.MIN_FREE_GB}GB")


def decide_action(ext: str, video_codec: str | None, audio_codec: str | None) -> str:
    h264_ok = video_codec == "h264"
    audio_ok = audio_codec in AAC_OK
    if h264_ok and audio_ok and ext.lower() == "mp4":
        return "none_needed"
    if h264_ok and audio_ok:
        return "remux"
    if h264_ok and not audio_ok:
        return "audio_only_reencode"
    return "full_reencode"


def run_ffmpeg(args: list[str], timeout: int = 3600) -> bool:
    try:
        result = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "warning", "-nostdin"] + args,
                                 capture_output=True, timeout=timeout)
        return result.returncode == 0
    except subprocess.TimeoutExpired:
        return False


# Pick the main video track and the first audio track explicitly. Left to itself ffmpeg chooses the "best" audio
# stream, and on iPhone 16 clips that is the spatial-audio (APAC) track it cannot decode, so the re-encode fails
# ("Decoding requested, but no decoder found"). The normal AAC track is always audio stream 0. (2026-11-23)
MAP = ["-map", "0:v:0", "-map", "0:a:0?"]


def remux(src: Path, dest: Path) -> bool:
    return run_ffmpeg(["-i", str(src), "-c", "copy", "-map_metadata", "0", "-movflags", "+faststart", "-y", str(dest)])


def audio_reencode(src: Path, dest: Path) -> bool:
    return run_ffmpeg([
        "-i", str(src), "-c:v", "copy", "-c:a", "aac", "-b:a", config.CONVERT_AUDIO_BITRATE,
        "-map_metadata", "0", "-movflags", "+faststart", "-y", str(dest),
    ])


def full_reencode(src: Path, dest: Path) -> bool:
    # -pix_fmt yuv420p forces standard 8-bit 4:2:0 chroma regardless of the
    # source's own sampling -- without it, libx264 preserves whatever the
    # source used (many old camcorders shot MJPEG in 4:2:2), producing an
    # H.264 "High 4:2:2"/10-bit profile that Safari/iOS can't decode at all.
    # The file is perfectly intact; it just silently fails everywhere that
    # isn't ffmpeg-based, reporting as "corrupt" with no server-side error.
    #
    # scale=out_range=tv + -color_range tv fixes a second, separate instance
    # of the same failure mode: MJPEG sources are full-range ("yuvj420p"/
    # "pc") by JPEG convention, and -pix_fmt alone only fixes chroma
    # subsampling, not color range -- it leaves the full-range tag intact,
    # which iOS/Safari's hardware decoder also silently refuses to play.
    # scale's in_range defaults to auto-detecting the source's own tag, so
    # already-limited-range sources (the common case) pass through
    # unchanged; only genuinely full-range sources get remapped.
    return run_ffmpeg([
        "-i", str(src), *MAP,
        "-vf", "scale=out_range=tv",
        "-c:v", "libx264", "-crf", str(config.CONVERT_CRF), "-preset", config.CONVERT_PRESET,
        "-pix_fmt", "yuv420p", "-color_range", "tv",
        "-c:a", "aac", "-b:a", config.CONVERT_AUDIO_BITRATE,
        "-movflags", "+faststart", "-map_metadata", "0", "-y", str(dest),
    ])


def error_tolerant_reencode(src: Path, dest: Path) -> bool:
    return run_ffmpeg([
        "-err_detect", "ignore_err", "-fflags", "+genpts+discardcorrupt+igndts",
        "-i", str(src), *MAP,
        "-vf", "scale=out_range=tv",
        "-c:v", "libx264", "-crf", str(config.CONVERT_CRF), "-preset", config.CONVERT_PRESET,
        "-pix_fmt", "yuv420p", "-color_range", "tv",
        "-c:a", "aac", "-b:a", config.CONVERT_AUDIO_BITRATE,
        "-movflags", "+faststart", "-y", str(dest),
    ])


def raw_stream_copy(src: Path, dest: Path) -> bool:
    ok = run_ffmpeg([
        "-err_detect", "ignore_err", "-fflags", "+genpts+discardcorrupt",
        "-i", str(src), "-c", "copy", "-movflags", "+faststart", "-y", str(dest),
    ])
    if not ok:
        return False
    verify = subprocess.run(["ffprobe", "-v", "error", str(dest)], capture_output=True, timeout=60)
    return verify.returncode == 0


def attempt_repair_and_convert(src: Path, dest: Path) -> bool:
    """Fallback chain for a failed full_reencode, adapted from convert_videos.sh
    (steps requiring untrunc/recover_mp4 are skipped -- not assumed installed)."""
    if error_tolerant_reencode(src, dest):
        try:
            out_duration = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(dest)],
                capture_output=True, text=True, timeout=60,
            ).stdout.strip()
            if out_duration and float(out_duration) > 1.0:
                return True
        except (ValueError, subprocess.TimeoutExpired):
            pass
        dest.unlink(missing_ok=True)

    repaired = config.ORG_ROOT / "_repaired_tmp" / src.name
    repaired.parent.mkdir(parents=True, exist_ok=True)
    if raw_stream_copy(src, repaired):
        ok = full_reencode(repaired, dest)
        repaired.unlink(missing_ok=True)
        return ok
    repaired.unlink(missing_ok=True)
    return False


def process_row(conn, r) -> None:
    src = Path(r["current_path"])
    action = decide_action(r["ext"], r["video_codec"], r["audio_codec"])

    if action == "none_needed":
        conn.execute(
            "UPDATE files SET conversion_action='none_needed', conversion_output_path=?, status='skipped_ok', "
            "renamed_filename=?, updated_at=datetime('now') WHERE id=?",
            (str(src), src.name, r["id"]),
        )
        conn.commit()
        return

    check_disk_space()
    dest = unique_dest(src.with_suffix(".mp4"), conn)
    ok = False
    if action == "remux":
        ok = remux(src, dest)
        final_status = "remuxed"
    elif action == "audio_only_reencode":
        ok = audio_reencode(src, dest)
        final_status = "converted"
    else:
        ok = full_reencode(src, dest)
        if not ok:
            dest.unlink(missing_ok=True)
            print(f"    repairing corrupt file: {src.name}")
            ok = attempt_repair_and_convert(src, dest)
        final_status = "converted"

    if ok:
        conn.execute(
            "UPDATE files SET conversion_action=?, conversion_output_path=?, status=?, updated_at=datetime('now') "
            "WHERE id=?",
            (action, str(dest), final_status, r["id"]),
        )
    else:
        dest.unlink(missing_ok=True)
        conn.execute(
            "UPDATE files SET status='error', error_message=?, conversion_action=? WHERE id=?",
            (f"{action} failed, original kept at {src}", action, r["id"]),
        )
    conn.commit()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()

    with db.get_conn() as conn:
        db.stage_start(conn, STAGE_NAME)
        try:
            total = 0
            while True:
                lim = 50 if not args.limit else min(50, args.limit - total)
                if lim <= 0:
                    break
                rows = conn.execute(
                    "SELECT id, current_path, ext, video_codec, audio_codec FROM files "
                    "WHERE media_type='video' AND status='moved' LIMIT ?",
                    (lim,),
                ).fetchall()
                if not rows:
                    break
                for r in rows:
                    process_row(conn, r)
                total += len(rows)
                db.stage_progress(conn, STAGE_NAME, total)
                print(f"  ...{total} videos converted/checked", flush=True)
            db.stage_complete(conn, STAGE_NAME)
            print(f"Video conversion complete: {total} videos processed.")
        except LowDiskSpace as e:
            db.stage_failed(conn, STAGE_NAME, f"halted: {e}")
            print(f"HALTED: {e}. Free up space and rerun to resume.", file=sys.stderr)
            sys.exit(2)
        except Exception as e:
            db.stage_failed(conn, STAGE_NAME, str(e))
            raise


if __name__ == "__main__":
    main()
