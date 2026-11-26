"""In-place photo rotation for the lightbox's rotate buttons.

Unlike the pipeline (which never overwrites a source file), this is a
deliberate user-initiated edit -- like rotating in any photo app -- so it
rewrites the file in place. Normalizes any existing EXIF orientation into
pixels first (so repeated rotates don't compound with a stale orientation
flag), applies the requested turn, keeps the original EXIF blob (GPS, dates,
camera info) attached to the output, copies the XMP (ratings, keywords, face
regions), IPTC and ICC profile across from the original via exiftool (PIL's
save would drop them), and resets the orientation tag to "normal" since the
pixels are now actually upright.
"""
import os
import subprocess
from pathlib import Path

from PIL import Image, ImageFile, ImageOps

# Some real-world JPEGs are missing a few trailing bytes but are otherwise
# perfectly viewable -- PIL's strict decoder rejects them outright. Load
# whatever image data is actually present instead of erroring out.
ImageFile.LOAD_TRUNCATED_IMAGES = True


def _save_keeping_metadata(img: Image.Image, path: Path, fmt: str, exif_bytes) -> bool:
    """Writes img over path without losing the original file's metadata.
    The pixels go to a temp file beside it first; exiftool copies the XMP
    block (whole, so extended XMP survives too), IPTC and ICC profile from
    the untouched original and resets the orientation, and only then does
    the temp file replace the original -- if any step fails the original
    stays as it was."""
    tmp = path.with_name(f".rotating-{path.name}")
    try:
        save_kwargs = {}
        if exif_bytes:
            save_kwargs["exif"] = exif_bytes
        if fmt in ("JPEG", "JPG"):
            save_kwargs["quality"] = 95
        img.save(tmp, format=fmt, **save_kwargs)
        for args in (
            ["-tagsFromFile", str(path), "-xmp", "-iptc", "-icc_profile"],
            # A separate pass: the XMP block copy above and a tag write to
            # the same group in one command don't mix.
            ["-Orientation=1", "-XMP-tiff:Orientation="],
        ):
            # -m: some cameras (e.g. Olympus E-1) write maker notes with bad
            # offsets, which exiftool treats as a [minor] error and refuses
            # to save otherwise.
            result = subprocess.run(
                ["exiftool", "-overwrite_original", "-m", "-n", *args, str(tmp)],
                capture_output=True, timeout=30,
            )
            if result.returncode != 0:
                return False
        os.replace(tmp, path)
        return True
    except Exception:
        return False
    finally:
        tmp.unlink(missing_ok=True)


def normalize_orientation(path: Path) -> bool:
    """Bakes the file's own EXIF Orientation tag into its pixels (a
    deterministic fix -- no content-based guessing) and resets the tag to
    normal. Used by pipeline/autofix_orientation.py's batch pass."""
    try:
        with Image.open(path) as img:
            fmt = img.format or "JPEG"
            exif_bytes = img.info.get("exif")
            upright = ImageOps.exif_transpose(img)
            if upright is None:
                return False  # orientation was already 1; nothing to do
    except Exception:
        return False

    return _save_keeping_metadata(upright, path, fmt, exif_bytes)


# The pixel transforms ImageOps.exif_transpose applies for each EXIF
# Orientation value, as names understood by transform_box.
ORIENTATION_OPS = {
    2: ["flip_h"], 3: ["rot180"], 4: ["flip_v"], 5: ["transpose"],
    6: ["cw"], 7: ["transverse"], 8: ["ccw"],
}

# Where each op sends a normalized (u, v) point of the old pixels.
_POINT_MAPS = {
    "cw": lambda u, v: (1 - v, u),
    "ccw": lambda u, v: (v, 1 - u),
    "rot180": lambda u, v: (1 - u, 1 - v),
    "flip_h": lambda u, v: (1 - u, v),
    "flip_v": lambda u, v: (u, 1 - v),
    "transpose": lambda u, v: (v, u),
    "transverse": lambda u, v: (1 - v, 1 - u),
}


def transform_box(x: float, y: float, w: float, h: float, ops) -> tuple[float, float, float, float]:
    """Maps a normalized top-left-corner box (the faces table's convention)
    through a sequence of pixel ops, returning the box on the new pixels."""
    corners = [(x, y), (x + w, y + h)]
    for op in ops:
        corners = [_POINT_MAPS[op](u, v) for u, v in corners]
    (u1, v1), (u2, v2) = corners
    return min(u1, u2), min(v1, v2), abs(u2 - u1), abs(v2 - v1)


def rotate_photo_file(path: Path, direction: str) -> list[str] | None:
    """Returns the ops applied to the stored pixels (any baked-in EXIF
    orientation, then the turn) so callers can move face boxes to match,
    or None on failure."""
    try:
        with Image.open(path) as img:
            fmt = img.format or "JPEG"
            exif_bytes = img.info.get("exif")
            orientation = img.getexif().get(0x0112) or 1
            upright = ImageOps.exif_transpose(img)
            angle = -90 if direction == "cw" else 90
            rotated = upright.rotate(angle, expand=True)
    except Exception:
        return None

    if not _save_keeping_metadata(rotated, path, fmt, exif_bytes):
        return None
    return ORIENTATION_OPS.get(orientation, []) + [direction]
