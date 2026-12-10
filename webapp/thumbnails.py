"""On-demand, cached thumbnail/poster-frame generation."""
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config

THUMB_SIZE = 480

try:   # HEIC photos are converted to JPEG on import (stage 05b); this lets the trashed .heic originals show in Trash
    import pillow_heif
    pillow_heif.register_heif_opener()
except ImportError:
    pass


def thumb_path(file_id: int) -> Path:
    return config.THUMBS_ROOT / f"{file_id}.jpg"


def ensure_photo_thumbnail(file_id: int, source_path: str) -> Path | None:
    dest = thumb_path(file_id)
    if dest.exists():
        return dest
    config.THUMBS_ROOT.mkdir(parents=True, exist_ok=True)
    try:
        from PIL import Image, ImageFile

        # Some real-world JPEGs are missing a few trailing bytes but are
        # otherwise perfectly viewable -- PIL's strict decoder rejects them
        # outright, which we learned the hard way flags a lot of fine photos
        # as "corrupt". Load whatever image data is actually present instead.
        ImageFile.LOAD_TRUNCATED_IMAGES = True

        from PIL import ImageOps

        with Image.open(source_path) as img:
            # Upright, like the browser shows the full photo -- without this,
            # photos still carrying an EXIF Orientation flag sit sideways in grids.
            img = ImageOps.exif_transpose(img).convert("RGB")
            img.thumbnail((THUMB_SIZE, THUMB_SIZE))
            img.save(dest, "JPEG", quality=82)
        return dest
    except Exception:
        return None


def face_thumb_path(face_id: int) -> Path:
    return config.FACE_THUMBS_ROOT / f"{face_id}.jpg"


def ensure_face_thumbnail(face_id: int, source_path: str, region_x: float, region_y: float,
                           region_w: float, region_h: float) -> Path | None:
    """Crops the photo to its face region, padded by 60% on each side so the
    review grid shows a recognizable head-and-shoulders crop rather than a
    tight, hard-to-place bounding box."""
    dest = face_thumb_path(face_id)
    if dest.exists():
        return dest
    config.FACE_THUMBS_ROOT.mkdir(parents=True, exist_ok=True)
    try:
        from PIL import Image, ImageFile

        from PIL import ImageOps

        ImageFile.LOAD_TRUNCATED_IMAGES = True

        with Image.open(source_path) as img:
            # Face regions are measured on the upright (EXIF-applied) image.
            img = ImageOps.exif_transpose(img).convert("RGB")
            iw, ih = img.size
            pad = 0.6
            x = (region_x - region_w * pad) * iw
            y = (region_y - region_h * pad) * ih
            w = region_w * (1 + 2 * pad) * iw
            h = region_h * (1 + 2 * pad) * ih
            left = max(0, int(x))
            top = max(0, int(y))
            right = min(iw, int(x + w))
            bottom = min(ih, int(y + h))
            if right <= left or bottom <= top:
                crop = img
            else:
                crop = img.crop((left, top, right, bottom))
            crop.thumbnail((THUMB_SIZE, THUMB_SIZE))
            crop.save(dest, "JPEG", quality=85)
        return dest
    except Exception:
        return None


def ensure_video_thumbnail(file_id: int, source_path: str, duration_seconds: float | None = None) -> Path | None:
    dest = thumb_path(file_id)
    if dest.exists():
        return dest
    config.THUMBS_ROOT.mkdir(parents=True, exist_ok=True)
    # A fixed 1-second seek produces nothing at all for a clip shorter than
    # that -- ffmpeg has no 1-second mark to seek to. Never noticed before
    # since "Short clips" used to mean <90s; now that it means <3s, most of
    # these really are sub-1-second and every one of them failed silently
    # (broken-image icon, no error surfaced anywhere). Scale the seek point
    # down for short clips instead of assuming a full second exists.
    seek = max(0.0, duration_seconds * 0.1) if duration_seconds and duration_seconds < 1.2 else 1.0
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-ss", str(seek), "-i", source_path, "-frames:v", "1",
             "-vf", f"scale='min({THUMB_SIZE},iw)':-1", str(dest)],
            capture_output=True, timeout=30,
        )
        if not dest.exists() and seek > 0:
            # Fallback: grab the very first frame if the computed seek
            # still somehow landed past the end.
            subprocess.run(
                ["ffmpeg", "-y", "-i", source_path, "-frames:v", "1",
                 "-vf", f"scale='min({THUMB_SIZE},iw)':-1", str(dest)],
                capture_output=True, timeout=30,
            )
        return dest if dest.exists() else None
    except Exception:
        return None
