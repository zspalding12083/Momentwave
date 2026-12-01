"""Checksum record of every library file, to catch silent corruption (bit rot).

    python3 tools/checksums.py                     # hash new files, re-verify everything
    python3 tools/checksums.py --budget-minutes 30 # re-verify the longest-unchecked files for 30 min
    python3 tools/checksums.py --report            # show open problems, change nothing
    python3 tools/checksums.py --accept 1234       # file 1234 was changed on purpose: take its new hash

The record lives in its own database, config.CHECKSUM_DB, so it survives
if media_library.db is damaged; media_library.db is only read.

How a changed hash is judged. The app edits files on purpose (GPS, face tags,
rotation). exiftool runs with -P, which keeps the modified date even though the
bytes change, so "same date, different hash" alone would flag every such edit.
Instead each record keeps the file's inode, size, mtime and ctime:

  CORRUPT     inode, size, mtime and ctime all unchanged, hash differs.
              Nothing wrote to the file through the filesystem: this is rot
              (or a disk / controller fault). Restore it from a backup.
  SUSPICIOUS  inode, size and mtime unchanged, ctime changed, hash differs.
              Something touched the file's metadata and kept its dates. Usually
              a tool that preserves times; look at the photo, then --accept it
              or restore it.
  edited      a new inode, size or mtime: a normal edit. The new hash becomes
              the baseline (listed in the run summary, not an alert).
  MISSING     the library database says the file is there; the disk doesn't.

Copying the library to another disk gives every file a new inode, so the first
run after a copy rehashes everything as "edited". Run a full verify *before*
copying so the source is known good.

Each run writes <library>/_checksum_reports/checksums-<date>.json and exits 1 when there
are open problems. With --email (the cron job uses it) it also sends an email
when there are open problems or the run itself fails, using the SMTP settings in
config.ALERTS_ENV (pipeline/common/alerts.py; also on the web app's Settings
page; --test-email checks them).
"""
import argparse
import datetime as dt
import hashlib
import json
import os
import sqlite3
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import config  # noqa: E402
from pipeline.common import alerts  # noqa: E402

LIVE = ("moved", "converted", "remuxed", "skipped_ok")
CHECK_DB = config.CHECKSUM_DB
OUT_DIR = config.ORG_ROOT / "_checksum_reports"
WORKERS = 6

SCHEMA = """
CREATE TABLE IF NOT EXISTS checksums (
    file_id        INTEGER NOT NULL,
    role           TEXT NOT NULL,          -- 'main' (what the app shows) or 'original' (a converted video's source)
    path           TEXT NOT NULL,
    sha256         TEXT NOT NULL,
    size_bytes     INTEGER NOT NULL,
    inode          INTEGER NOT NULL,
    mtime_ns       INTEGER NOT NULL,
    ctime_ns       INTEGER NOT NULL,
    first_hashed   TEXT NOT NULL,
    last_verified  TEXT NOT NULL,
    PRIMARY KEY (file_id, role)
);
CREATE INDEX IF NOT EXISTS idx_checksums_verified ON checksums(last_verified);
CREATE TABLE IF NOT EXISTS problems (
    id             INTEGER PRIMARY KEY,
    file_id        INTEGER NOT NULL,
    role           TEXT NOT NULL,
    path           TEXT,
    kind           TEXT NOT NULL,          -- CORRUPT / SUSPICIOUS / MISSING / UNREADABLE
    expected       TEXT,
    found          TEXT,
    detected_at    TEXT NOT NULL,
    resolved_at    TEXT,
    resolution     TEXT
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY, started TEXT, finished TEXT, summary TEXT
);
"""


def now():
    return dt.datetime.now().isoformat(timespec="seconds")


def sha256_of(path):
    with open(path, "rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def library_files():
    """{(file_id, role): path} for every live file, from media_library.db (read-only)."""
    lib = sqlite3.connect(f"file:{config.DB_PATH}?mode=ro", uri=True)
    out = {}
    q = f"SELECT id, current_path, conversion_output_path FROM files WHERE status IN ({','.join('?' * len(LIVE))})"
    for fid, cur, conv in lib.execute(q, LIVE):
        if conv:
            out[(fid, "main")] = conv
            if cur and cur != conv and os.path.exists(cur):
                out[(fid, "original")] = cur
        elif cur:
            out[(fid, "main")] = cur
    lib.close()
    return out


def stat_sig(path):
    st = os.stat(path)
    return st.st_size, st.st_ino, st.st_mtime_ns, st.st_ctime_ns


def work(item):
    """Runs in a worker thread: stat + hash. Returns (key, path, sig, hash, error)."""
    key, path = item
    try:
        sig = stat_sig(path)
        return key, path, sig, sha256_of(path), None
    except FileNotFoundError:
        return key, path, None, None, "missing"
    except OSError as e:
        return key, path, None, None, f"unreadable: {e}"


def open_problem(db, key, path, kind, expected=None, found=None):
    """Record a problem once (an open one of the same kind isn't duplicated)."""
    if db.execute("SELECT 1 FROM problems WHERE file_id=? AND role=? AND kind=? AND resolved_at IS NULL",
                  (*key, kind)).fetchone():
        return False
    db.execute("INSERT INTO problems (file_id, role, path, kind, expected, found, detected_at) VALUES (?,?,?,?,?,?,?)",
               (*key, path, kind, expected, found, now()))
    return True


def resolve(db, key, resolution, kinds=("MISSING", "UNREADABLE")):
    db.execute(f"UPDATE problems SET resolved_at=?, resolution=? WHERE file_id=? AND role=? AND resolved_at IS NULL "
               f"AND kind IN ({','.join('?' * len(kinds))})", (now(), resolution, *key, *kinds))


def run(db, budget_minutes):
    started = now()
    t0 = time.monotonic()
    files = library_files()
    known = {(r[0], r[1]): r for r in db.execute(
        "SELECT file_id, role, path, sha256, size_bytes, inode, mtime_ns, ctime_ns FROM checksums")}

    # Work list: new files and anything whose path or stat changed first (cheap
    # to spot, must be handled), then the longest-unverified rest until the budget.
    urgent, rest = [], []
    for key, path in files.items():
        rec = known.get(key)
        if rec is None or rec[2] != path:
            urgent.append((key, path))
            continue
        try:
            size, ino, mt, ct = stat_sig(path)
        except OSError:
            urgent.append((key, path))
            continue
        if (size, ino, mt, ct) != tuple(rec[4:8]):
            urgent.append((key, path))
        else:
            rest.append((key, path))
    order = {(r[0], r[1]): r[2] for r in db.execute("SELECT file_id, role, last_verified FROM checksums")}
    rest.sort(key=lambda kp: order.get(kp[0], ""))

    counts = dict(new=0, verified=0, edited=0, moved=0, CORRUPT=0, SUSPICIOUS=0, MISSING=0, UNREADABLE=0)
    found_now = []
    bytes_done = 0
    deadline = t0 + budget_minutes * 60 if budget_minutes else None

    def handle(res):
        nonlocal bytes_done
        key, path, sig, digest, err = res
        rec = known.get(key)
        ts = now()
        if err:
            kind = "MISSING" if err == "missing" else "UNREADABLE"
            counts[kind] += 1
            if open_problem(db, key, path, kind, rec[3] if rec else None, err):
                found_now.append(dict(file_id=key[0], role=key[1], path=path, kind=kind, detail=err))
            return
        size, ino, mt, ct = sig
        bytes_done += size
        resolve(db, key, "file readable again")
        if rec is None:
            counts["new"] += 1
            db.execute("INSERT INTO checksums VALUES (?,?,?,?,?,?,?,?,?,?)", (*key, path, digest, size, ino, mt, ct, ts, ts))
            return
        old_path, old_hash, old_size, old_ino, old_mt, old_ct = rec[2:8]
        if digest == old_hash:
            counts["moved" if path != old_path else "verified"] += 1
        else:
            same_file = (size, ino, mt) == (old_size, old_ino, old_mt)
            if same_file:
                kind = "CORRUPT" if ct == old_ct else "SUSPICIOUS"
                counts[kind] += 1
                if open_problem(db, key, path, kind, old_hash, digest):
                    found_now.append(dict(file_id=key[0], role=key[1], path=path, kind=kind,
                                          expected=old_hash, found=digest))
                # Keep the old (good) hash as the baseline until someone decides.
                db.execute("UPDATE checksums SET path=?, last_verified=? WHERE file_id=? AND role=?", (path, ts, *key))
                return
            counts["edited"] += 1
        db.execute("UPDATE checksums SET path=?, sha256=?, size_bytes=?, inode=?, mtime_ns=?, ctime_ns=?, last_verified=? "
                   "WHERE file_id=? AND role=?", (path, digest, size, ino, mt, ct, ts, *key))

    with ThreadPoolExecutor(WORKERS) as pool:
        for res in pool.map(work, urgent):
            handle(res)
        db.commit()
        # Budgeted part: feed in chunks so we can stop on time.
        i, chunk = 0, WORKERS * 8
        while i < len(rest) and not (deadline and time.monotonic() > deadline):
            for res in pool.map(work, rest[i:i + chunk]):
                handle(res)
            i += chunk
            if i % (chunk * 50) == 0:
                db.commit()
                print(f"  {i:,}/{len(rest):,} verified, {bytes_done / 1e9:,.0f} GB", flush=True)
        db.commit()
        skipped = len(rest) - min(i, len(rest))

    # Files that left the library (trashed) drop out of the record.
    gone = [k for k in known if k not in files]
    db.executemany("DELETE FROM checksums WHERE file_id=? AND role=?", gone)
    db.executemany("UPDATE problems SET resolved_at=?, resolution='no longer in library' "
                   "WHERE file_id=? AND role=? AND resolved_at IS NULL", [(now(), *k) for k in gone])

    secs = time.monotonic() - t0
    summary = dict(counts, removed_from_library=len(gone), not_reached_this_run=skipped,
                   gb_hashed=round(bytes_done / 1e9, 1), minutes=round(secs / 60, 1))
    db.execute("INSERT INTO runs (started, finished, summary) VALUES (?,?,?)", (started, now(), json.dumps(summary)))
    db.commit()
    return summary, found_now


def open_problems(db):
    return [dict(id=r[0], file_id=r[1], role=r[2], path=r[3], kind=r[4], expected=r[5], found=r[6], detected_at=r[7])
            for r in db.execute("SELECT id, file_id, role, path, kind, expected, found, detected_at FROM problems "
                                "WHERE resolved_at IS NULL ORDER BY detected_at")]


def accept(db, file_id):
    n = 0
    for role, path in db.execute("SELECT role, path FROM checksums WHERE file_id=?", (file_id,)).fetchall():
        size, ino, mt, ct = stat_sig(path)
        db.execute("UPDATE checksums SET sha256=?, size_bytes=?, inode=?, mtime_ns=?, ctime_ns=?, last_verified=? "
                   "WHERE file_id=? AND role=?", (sha256_of(path), size, ino, mt, ct, now(), file_id, role))
        n += 1
    db.execute("UPDATE problems SET resolved_at=?, resolution='accepted as intended' WHERE file_id=? AND resolved_at IS NULL",
               (now(), file_id))
    db.commit()
    return n


def alert(subject, body):
    if not alerts.enabled():
        print(f"email alerts are turned off; not sent: {subject}")
        return
    try:
        alerts.send(subject, body)
        print(f"emailed: {subject}")
    except Exception as e:  # never let a mail problem hide the check's own result
        print(f"EMAIL FAILED ({e}): {subject}", file=sys.stderr)


def problems_email(summary, found_now, problems):
    new_keys = {(p["file_id"], p["role"], p["kind"]) for p in found_now}
    lines = [f"The Momentwave checksum check has {len(problems)} open problem(s), "
             f"{len(found_now)} new this run.", ""]
    for p in problems:
        tag = "NEW " if (p["file_id"], p["role"], p["kind"]) in new_keys else ""
        lines.append(f"  {tag}{p['kind']:<10} file {p['file_id']} ({p['role']})  {p['path']}  since {p['detected_at'][:10]}")
    lines += ["", "CORRUPT: the bytes changed while nothing wrote to the file. Restore it from your backup.",
              "SUSPICIOUS: the bytes changed but the dates were kept. Look at it, then",
              "  python3 tools/checksums.py --accept FILE_ID   (if it's fine) or restore it.",
              "MISSING / UNREADABLE: the library expects the file but can't read it.",
              "", "Run summary: " + json.dumps(summary),
              "Details: README, File checks, or python3 tools/checksums.py --report"]
    subject = (f"Momentwave: {len(found_now)} new file problem(s)" if found_now
               else f"Momentwave: {len(problems)} file problem(s) still open")
    return subject, "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--budget-minutes", type=float, default=0,
                    help="stop re-verifying after this long (new/changed files are always handled); 0 = verify all")
    ap.add_argument("--report", action="store_true", help="list open problems and the last run; change nothing")
    ap.add_argument("--accept", type=int, metavar="FILE_ID", help="take a file's current content as its new baseline")
    ap.add_argument("--email", action="store_true", help="email when there are open problems or the run fails")
    ap.add_argument("--test-email", action="store_true", help="send a test email using the mail settings, then stop")
    args = ap.parse_args()

    if args.test_email:
        alerts.send("Momentwave: test alert", "Test email from tools/checksums.py. Alerts will arrive like this.")
        print("test email sent")
        return 0

    db = sqlite3.connect(CHECK_DB)
    db.executescript(SCHEMA)

    if args.accept:
        print(f"accepted {accept(db, args.accept)} file(s) for id {args.accept}")
        return 0

    if not args.report:
        try:
            summary, found_now = run(db, args.budget_minutes)
        except Exception:
            if args.email:
                alert("Momentwave: checksum check FAILED to run", traceback.format_exc())
            raise
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        out = OUT_DIR / f"checksums-{dt.date.today().isoformat()}.json"
        problems = open_problems(db)
        out.write_text(json.dumps(dict(summary=summary, new_problems=found_now, open_problems=problems), indent=1))
        print("summary:", ", ".join(f"{k} {v:,}" if isinstance(v, int) else f"{k} {v}" for k, v in summary.items()))
        print(f"report: {out}")
        if args.email and problems:
            alert(*problems_email(summary, found_now, problems))
    else:
        last = db.execute("SELECT finished, summary FROM runs ORDER BY id DESC LIMIT 1").fetchone()
        total, oldest = db.execute("SELECT count(*), min(last_verified) FROM checksums").fetchone()
        print(f"{total:,} files on record; oldest verification {oldest}")
        if last:
            print(f"last run {last[0]}: {last[1]}")
        problems = open_problems(db)

    for p in problems:
        print(f"  {p['kind']:<10} file {p['file_id']} ({p['role']}) {p['path']}  since {p['detected_at']}")
    if not problems:
        print("no open problems")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
