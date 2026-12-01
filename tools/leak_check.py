#!/usr/bin/env python3
"""Pre-publish check: secrets, personal paths and private terms must not be in the repo.

    python3 tools/leak_check.py [--terms DIR]

DIR (default $MOMENTWAVE_PRIVATE_TERMS) holds *.txt files kept OUTSIDE the repo,
one private term per line (family names, places, album titles, home
coordinates...). Every tracked-or-not file under the repo is searched; any hit
prints and exits 1. Generic checks (keys, tokens, home paths, emails, LAN
addresses, precise coordinates, databases/media) always run.
"""
import argparse
import os
import re
import zipfile
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKIP_DIRS = {".git", "__pycache__", ".venv", ".pytest_cache"}
TEXT_EXT = {".py", ".js", ".html", ".css", ".md", ".txt", ".json", ".example", ".toml", ".cfg", ".ini", ".sh",
            ".yml", ".yaml", ".svg", ".gitignore", ""}
BINARY_OK = {".png", ".ico", ".jpg"}          # icons + reviewed screenshots
FORBIDDEN_EXT = {".db", ".sqlite", ".sqlite3", ".log", ".csv", ".bak", ".heic", ".mov", ".mp4", ".avi", ".env"}
# words in the private lists that are also ordinary English / code words
COMMON = set("""the and for with from that this white small little mark port hall york black union fire department
park lake road street house home beach city north south east west new center church grand river hill
view main old bay field rock ridge brook green spring valley creek point island mill state camp""".split())

# The maintainer's company name and GitHub account are public on purpose.
ALLOWED_PHRASES = ["Zachary Spalding Technology Services", "zspalding12083"]

GENERIC = [
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("aws key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("github token", re.compile(r"gh[pousr]_[A-Za-z0-9]{30,}")),
    ("api key / secret assignment", re.compile(r"(?i)(api[_-]?key|secret|token|password)\s*[:=]\s*['\"][^'\"\s]{12,}['\"]")),
    ("home path", re.compile(r"/home/(?!user\b|you\b)[a-z][a-z0-9_-]+/|/Users/[A-Za-z]+/")),
    ("email", re.compile(r"[A-Za-z0-9._%+-]+@(?!example\.|anthropic\.com|users\.noreply)[A-Za-z0-9.-]+\.[a-z]{2,}")),
    ("LAN address", re.compile(r"\b(?:10\.\d{1,3}|192\.168|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}\b")),
    ("precise coordinates", re.compile(r"\b-?\d{1,3}\.\d{5,}\s*,\s*-?\d{1,3}\.\d{5,}\b")),
]


def load_terms(d: Path):
    words, phrases = set(), set()
    for f in sorted(d.glob("*.txt")):
        for line in f.read_text(errors="replace").splitlines():
            t = line.split("#")[0].strip().lower()
            if len(t) < 3 or t in COMMON:
                continue
            (phrases if (" " in t or "_" in t or "-" in t or "." in t) else words).add(t)
    return words, phrases


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--terms", default=os.environ.get("MOMENTWAVE_PRIVATE_TERMS"))
    args = ap.parse_args()
    words, phrases = (load_terms(Path(args.terms)) if args.terms else (set(), set()))
    if args.terms and not (words or phrases):
        sys.exit(f"no terms in {args.terms}; refusing to call the repo clean")
    word_re = re.compile(r"[A-Za-z][A-Za-z'-]{2,}")
    phrase_res = [(ph, re.compile(r"(?<![a-z0-9])" + re.escape(ph) + r"(?![a-z0-9])")) for ph in sorted(phrases)]
    hits = []
    for p in sorted(ROOT.rglob("*")):
        if any(part in SKIP_DIRS for part in p.parts) or not p.is_file():
            continue
        rel = p.relative_to(ROOT)
        ext = p.suffix.lower()
        if ext in FORBIDDEN_EXT or p.name in ("settings.env", "saved_places.json", ".web_secret_key"):
            hits.append(f"{rel}: forbidden file type")
            continue
        if ext in BINARY_OK:
            continue
        if ext == ".docx":
            # Word files (docs/): check the text and properties inside, not the zip bytes.
            # Images inside are screenshots like docs/screenshots and are reviewed by eye.
            with zipfile.ZipFile(p) as z:
                xml = " ".join(z.read(n).decode("utf-8", "replace") for n in z.namelist() if n.endswith(".xml"))
            text = "\n".join(re.sub(r"<[^>]+>", " ", x) for x in re.split(r"</w:p>|</dc:\w+>", xml))
        elif ext not in TEXT_EXT and p.name not in ("LICENSE",):
            hits.append(f"{rel}: unexpected binary/unknown file")
            continue
        elif rel == Path("tools/leak_check.py"):
            continue
        else:
            text = p.read_text(errors="replace")
        for n, line in enumerate(text.splitlines(), 1):
            for allowed in ALLOWED_PHRASES:  # public on purpose
                line = re.sub(re.escape(allowed), "", line, flags=re.I)
            low = line.lower()
            for label, rx in GENERIC:
                if rx.search(line):
                    hits.append(f"{rel}:{n}: {label}: {line.strip()[:120]}")
            for w in word_re.findall(line):
                if w.lower() in words:
                    hits.append(f"{rel}:{n}: private term {w!r}: {line.strip()[:120]}")
            for ph, rx in phrase_res:
                if rx.search(low):
                    hits.append(f"{rel}:{n}: private phrase {ph!r}: {line.strip()[:120]}")
    if hits:
        print("LEAK CHECK FAILED -- fix these before publishing:")
        print("\n".join(hits))
        sys.exit(1)
    print(f"leak check clean ({len(words)} private words, {len(phrases)} phrases, {len(GENERIC)} generic rules)")


if __name__ == "__main__":
    main()
