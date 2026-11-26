"""Heuristics for deciding whether a source folder name is a human-assigned
event label (e.g. "Christmas 2008", "Beach trip 06") vs an auto-generated /
device / service dump name (e.g. "AmazonPhotos(26)", "2012_04_29", "IMG_1234").
"""
import re

_AUTO_PATTERNS = [
    r"^\d{4}[-_]\d{2}[-_]\d{2}$",       # 2012_04_29
    r"^\d{8}$",                          # 20120429
    r"^\d{4}[-_]\d{2}$",                 # 2012_04 (year-month dump)
    r"amazonphotos\(\d+\)",
    r"^new pics ?\d*$",
    r"^uploaded[\s_-]",
    r"^upload(ed)?[\s_-]?\d",
    r"^dcim$",
    r"^100(apple|canon|olympus|media)",
    r"^\d+apple$",
    r"^img_?\d*$",
    r"^mvi_?\d*$",
    r"^photos?\d*$",
    r"^pictures?\d*$",
    r"^camera ?(roll|uploads)?$",
    r"^backup ?\d*$",
    r"^iphone( pics)?( \d.*)?$",
    r"^android$",
    r"^dropbox$",
    r"^google photos$",
    r"^picasa",
    r"^stuff$",
    r"^videos?$",
    r"^pics?$",
    r"^pictures?$",
]
_AUTO_RE = re.compile("|".join(f"(?:{p})" for p in _AUTO_PATTERNS), re.IGNORECASE)


def looks_human_assigned(folder_name: str) -> bool:
    if not folder_name:
        return False
    name = folder_name.strip()
    if _AUTO_RE.search(name):
        return False
    alpha_chars = sum(1 for c in name if c.isalpha())
    if alpha_chars < 4:
        return False
    return True


_GENERIC_CAMERA_RE = re.compile(r"^(img|mvi|dsc|dscn|p)_?\d+(\s?\(\d+\))?$", re.IGNORECASE)


def is_generic_camera_name(stem: str) -> bool:
    return bool(_GENERIC_CAMERA_RE.match(stem.strip()))
