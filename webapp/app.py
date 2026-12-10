"""Local-network web app for reviewing duplicates and flagged content.

Flask + server-rendered Jinja2 + vanilla JS (no build step, no node/npm).
Binds to config.WEBAPP_HOST (127.0.0.1 by default; 0.0.0.0 to reach it from a phone or tablet on the LAN).
"""
import calendar
import datetime as dt
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import shutil
import socket
import sqlite3
from collections import defaultdict
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flask import (Flask, abort, g, jsonify, redirect, render_template, render_template_string, request,
                   send_file, url_for)

import config
from pipeline.common import db
from pipeline.common import alerts
from pipeline.common import settings as settings_mod
from webapp import activity, auth, bulk_dedup, clip_search, faces_ops, geo_ops, move_ops, photo_edit, share_ops, thumbnails, trash_ops

app = Flask(__name__)

# Cache-busting for static assets: a plain browser refresh does not
# necessarily re-fetch cached JS/CSS, so a bug fix in app.js can silently
# keep failing for a viewer running the stale cached copy (this happened:
# the video-playback cache-bust fix itself needed this to actually land).
# Version by mtime so it updates automatically whenever the files change.
_STATIC_DIR = Path(__file__).resolve().parent / "static"


def _static_version() -> str:
    try:
        return str(int(max(p.stat().st_mtime for p in _STATIC_DIR.glob("*"))))
    except ValueError:
        return "0"


_STATIC_VERSION = _static_version()


@app.context_processor
def inject_static_version():
    try:
        conn = get_db()
        name, review_cats = settings_mod.get(conn, "app_name"), settings_mod.review_categories(conn)
    except Exception:   # never let a settings problem break every page
        name, review_cats = settings_mod.BY_KEY["app_name"]["default"], list(settings_mod.REVIEW_CATEGORIES)
    return {"static_version": _STATIC_VERSION, "app_version": config.VERSION, "app_name": name,
            "review_cats": review_cats}


DONE_STATUSES = ("moved", "converted", "remuxed", "skipped_ok")


def get_db():
    if "db" not in g:
        g.db = db.connect()
    return g.db


auth.init_app(app, get_db)


# Home-screen / bookmark icons. iPhones and browsers ask for these at the site root, often before (or without)
# logging in, so auth.py lets these endpoints through like static files. Drawn by maintenance/make_icons.py.
@app.route("/apple-touch-icon.png", endpoint="touch_icon")
@app.route("/apple-touch-icon-precomposed.png", endpoint="touch_icon_pre")
def touch_icon():
    return send_file(_STATIC_DIR / "apple-touch-icon.png", mimetype="image/png", max_age=86400)


@app.route("/favicon.ico", endpoint="favicon")
def favicon():
    return send_file(_STATIC_DIR / "favicon.ico", mimetype="image/x-icon", max_age=86400)

_schema_conn = db.connect()
share_ops.ensure_schema(_schema_conn)
# a chosen cover photo per album (else the earliest photo).
_schema_conn.executescript(
    "CREATE TABLE IF NOT EXISTS album_covers ("
    " event_id INTEGER PRIMARY KEY REFERENCES events(id),"
    " file_id INTEGER NOT NULL REFERENCES files(id),"
    " set_at TEXT NOT NULL DEFAULT (datetime('now')));"
)
_schema_conn.commit()
_schema_conn.close()


@app.teardown_appcontext
def close_db(exception=None):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def primary_path(row) -> str | None:
    return row["conversion_output_path"] or row["current_path"]


def _page_arg() -> int:
    """?page=N, falling back to 1 for anything that isn't a positive number."""
    try:
        return max(1, int(request.args.get("page", 1)))
    except (TypeError, ValueError):
        return 1


def _admin_only(what: str):
    """None for admins; otherwise a 403 JSON response saying who can do this."""
    if g.get("current_user") and g.current_user.get("is_admin"):
        return None
    return jsonify({"ok": False, "error": f"Only an admin account can {what}."}), 403


@app.after_request
def _security_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    resp.headers.setdefault("Content-Security-Policy",
                            "frame-ancestors 'self'; object-src 'none'; base-uri 'self'; form-action 'self'")
    # Share pages: don't tell other sites which link someone came from.
    resp.headers.setdefault("Referrer-Policy", "no-referrer" if request.path.startswith("/s/") else "same-origin")
    return resp


def human_size(n: int) -> str:
    if not n:
        return "0 B"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


app.jinja_env.filters["human_size"] = human_size

# Total-file denominator, and a "done so far" count derived straight from
# files/sidecars state (not pipeline_state.files_processed, which only
# reflects the most recent invocation's own counter and undercounts after a
# stage has been interrupted and resumed more than once).
STAGE_TOTAL_QUERIES = {
    "01_scan": None,
    "02_extract_metadata": "SELECT COUNT(*) c FROM files WHERE media_type IN ('photo','video')",
    "03_hash_exact": "SELECT COUNT(*) c FROM files WHERE media_type IN ('photo','video')",
    "04_classify_junk": "SELECT COUNT(*) c FROM files WHERE media_type IN ('junk','unresolved','sidecar')",
    "08_cluster_events": None,
    "05_organize_photos": "SELECT COUNT(*) c FROM files WHERE media_type='photo'",
    "06_organize_videos": "SELECT COUNT(*) c FROM files WHERE media_type='video'",
    "07_convert_videos": "SELECT COUNT(*) c FROM files WHERE media_type='video'",
    "11_renumber": None,
    "09_dedup_near": "SELECT COUNT(*) c FROM files WHERE media_type IN ('photo','video')",
    "10_classify_content": "SELECT COUNT(*) c FROM files WHERE media_type='photo'",
}

STAGE_DONE_QUERIES = {
    "02_extract_metadata": "SELECT COUNT(*) c FROM files WHERE media_type IN ('photo','video') AND status!='scanned'",
    "03_hash_exact": "SELECT COUNT(*) c FROM files WHERE media_type IN ('photo','video') AND sha256 IS NOT NULL",
    "04_classify_junk": (
        "SELECT (SELECT COUNT(*) FROM files WHERE media_type IN ('junk','unresolved') AND status='junk_reported') "
        "+ (SELECT COUNT(*) FROM sidecars) AS c"
    ),
    "05_organize_photos": "SELECT COUNT(*) c FROM files WHERE media_type='photo' AND status NOT IN ('scanned','metadata_done')",
    "06_organize_videos": "SELECT COUNT(*) c FROM files WHERE media_type='video' AND status NOT IN ('scanned','metadata_done')",
    "07_convert_videos": (
        "SELECT COUNT(*) c FROM files WHERE media_type='video' "
        "AND status NOT IN ('scanned','metadata_done','moved')"
    ),
    "09_dedup_near": "SELECT COUNT(*) c FROM files WHERE media_type IN ('photo','video') AND phash IS NOT NULL",
    "10_classify_content": "SELECT COUNT(DISTINCT file_id) c FROM classifications WHERE category='meme'",
}


def stage_rows_with_progress(conn):
    stages = conn.execute("SELECT * FROM pipeline_state ORDER BY stage_name").fetchall()
    out = []
    for s in stages:
        row = dict(s)
        total_query = STAGE_TOTAL_QUERIES.get(s["stage_name"])
        total = conn.execute(total_query).fetchone()["c"] if total_query else None
        row["total"] = total

        done_query = STAGE_DONE_QUERIES.get(s["stage_name"])
        done = conn.execute(done_query).fetchone()["c"] if done_query else s["files_processed"]
        row["done"] = done

        if total:
            row["pct"] = min(100, round(100 * done / total)) if total else 0
        else:
            row["pct"] = 100 if s["status"] == "completed" else 0
        out.append(row)
    return out


def _dashboard_counts(conn):
    # photos/videos reflect what's actually in the library *right now* --
    # not every row ever scanned. Counting media_type alone (the old query)
    # never shrinks as things get deleted, since it includes purged/
    # trashed/errored rows too -- after a rescan or a bunch of cleanup, the
    # number on the dashboard didn't match the real library size at all.
    counts = {
        "photos": conn.execute(
            f"SELECT COUNT(*) c FROM files WHERE media_type='photo' AND status IN {DONE_STATUSES}"
        ).fetchone()["c"],
        "videos": conn.execute(
            f"SELECT COUNT(*) c FROM files WHERE media_type='video' AND status IN {DONE_STATUSES}"
        ).fetchone()["c"],
        "junk": conn.execute(
            "SELECT COUNT(*) c FROM files WHERE media_type IN ('junk','unresolved') "
            "AND status NOT IN ('source_missing','purged')"
        ).fetchone()["c"],
        "errors": conn.execute("SELECT COUNT(*) c FROM files WHERE status='error'").fetchone()["c"],
        "unresolved_dupes": conn.execute(
            "SELECT COUNT(*) c FROM dedup_groups WHERE resolved_at IS NULL"
        ).fetchone()["c"],
        "trashed": conn.execute("SELECT COUNT(*) c FROM files WHERE status='trashed'").fetchone()["c"],
    }
    review_counts = {}
    for cat in settings_mod.review_categories(conn):   # only the queues turned on in Settings
        # Matches review_category()'s own filters (min_score=0.5, and only
        # files still actually in the live library) -- without both, this
        # counted every scored photo including ones long since deleted,
        # nowhere close to the actual flagged queue the Review page shows.
        review_counts[cat] = conn.execute(
            f"SELECT COUNT(*) c FROM classifications cl JOIN files f ON f.id = cl.file_id "
            f"WHERE cl.category=? AND cl.review_status='unreviewed' AND cl.score >= 0.5 AND f.status IN {DONE_STATUSES}",
            (cat,),
        ).fetchone()["c"]
    return counts, review_counts


def _pipeline_process_running() -> bool:
    """A run_pipeline.py process is alive -- true between stages too, when no
    stage is marked in_progress for a moment (the dashboard used to slow its
    polling right then and miss the next stage until a manual refresh)."""
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                if b"run_pipeline.py" in f.read():
                    return True
        except OSError:
            continue
    return False


@app.route("/api/pipeline_status")
def api_pipeline_status():
    conn = get_db()
    stages = stage_rows_with_progress(conn)
    any_running = any(s["status"] == "in_progress" for s in stages) or _pipeline_process_running()
    counts, review_counts = _dashboard_counts(conn)
    return jsonify({"stages": stages, "any_running": any_running, "counts": counts, "review_counts": review_counts})


PROJECT_ROOT = Path(__file__).resolve().parent.parent


@app.route("/api/rescan", methods=["POST"])
def api_rescan():
    denied = _admin_only("start a rescan")
    if denied:
        return denied
    conn = get_db()
    busy = conn.execute("SELECT stage_name FROM pipeline_state WHERE status='in_progress'").fetchall()
    if busy:
        names = ", ".join(r["stage_name"] for r in busy)
        return jsonify({"ok": False, "error": f"Pipeline already running ({names}) -- try again once it finishes."}), 409

    log_path = PROJECT_ROOT / "rescan.log"
    with open(log_path, "a") as log_file:
        subprocess.Popen(
            ["python3", "run_pipeline.py"],
            cwd=str(PROJECT_ROOT),
            stdout=log_file, stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    activity.log(conn, "rescan_started", detail="triggered from dashboard")
    return jsonify({"ok": True})


# ---------------------------------------------------------------- dashboard
CHECKSUM_DB = config.CHECKSUM_DB
CHECKSUM_STALE_DAYS = 10   # meant to run weekly from cron (README); warn if it hasn't for longer than that


def checksum_status():
    """Open problems from tools/checksums.py's record (bit rot, missing
    files), for the dashboard banner. None when there's no record yet.
    Read-only and cheap: the problems table is tiny."""
    if not CHECKSUM_DB.exists():
        return None
    try:
        ck = sqlite3.connect(f"file:{CHECKSUM_DB}?mode=ro", uri=True, timeout=2)
        problems = ck.execute(
            "SELECT file_id, role, path, kind, detected_at FROM problems "
            "WHERE resolved_at IS NULL ORDER BY detected_at").fetchall()
        last = ck.execute("SELECT finished FROM runs ORDER BY id DESC LIMIT 1").fetchone()
        ck.close()
    except sqlite3.Error:
        return None
    last_run = last[0] if last else None
    stale = (not last_run or
             dt.datetime.fromisoformat(last_run) < dt.datetime.now() - dt.timedelta(days=CHECKSUM_STALE_DAYS))
    return {"problems": [dict(file_id=r[0], role=r[1], path=r[2], kind=r[3], detected_at=r[4]) for r in problems],
            "last_run": last_run, "stale": stale}


@app.route("/")
def dashboard():
    conn = get_db()
    stages = stage_rows_with_progress(conn)
    counts, review_counts = _dashboard_counts(conn)
    today = dt.date.today()
    return render_template(
        "dashboard.html", stages=stages, counts=counts, review_counts=review_counts,
        otd_day=today, otd_list=on_this_day_groups(conn, today),
        checksums=checksum_status(), checksum_summary=_checksum_summary(),
    )


# ---------------------------------------------------------------- on this day
def on_this_day_groups(conn, day: dt.date):
    """Live files captured on day's month-day in years before day's year,
    as [{year, years_ago, files, albums}] newest year first. Skips
    file_mtime dates (not real capture dates) and historical scan batches
    (their dates are mostly when they got scanned). On Feb 28 of a
    non-leap year, Feb 29 photos are included too so they still turn up."""
    month_days = [day.strftime("%m-%d")]
    if month_days[0] == "02-28" and not calendar.isleap(day.year):
        month_days.append("02-29")
    rows = conn.execute(
        "SELECT f.id, f.media_type, f.capture_datetime, f.renamed_filename, f.event_id, "
        "       f.duration_seconds, f.gps_lat, "
        "       e.label AS event_label "
        "FROM files f LEFT JOIN events e ON e.id = f.event_id "
        f"WHERE f.status IN {DONE_STATUSES} "
        "  AND f.capture_date_source IS NOT 'file_mtime' "
        f"  AND substr(f.capture_datetime, 6, 5) IN ({','.join('?' * len(month_days))}) "
        "  AND substr(f.capture_datetime, 1, 4) < ? "
        "  AND COALESCE(e.is_scan_batch, 0) = 0 "
        "ORDER BY substr(f.capture_datetime, 1, 4) DESC, f.capture_datetime ASC, f.id ASC",
        (*month_days, f"{day.year:04d}"),
    ).fetchall()
    groups = []
    for r in rows:
        year = int(r["capture_datetime"][:4])
        if not groups or groups[-1]["year"] != year:
            groups.append({"year": year, "years_ago": day.year - year, "files": [], "albums": []})
        g_ = groups[-1]
        g_["files"].append(r)
        if r["event_id"] is not None:
            album = next((a for a in g_["albums"] if a["id"] == r["event_id"]), None)
            if album:
                album["count"] += 1
            else:
                g_["albums"].append({"id": r["event_id"], "label": r["event_label"], "count": 1})
    return groups


@app.route("/on-this-day")
def on_this_day():
    conn = get_db()
    today = dt.date.today()
    try:
        day = dt.date.fromisoformat(request.args.get("date", ""))
    except ValueError:
        day = today
    groups = on_this_day_groups(conn, day)
    return render_template(
        "on_this_day.html", day=day, today=today, groups=groups,
        total=sum(len(g_["files"]) for g_ in groups),
        prev_day=day - dt.timedelta(days=1), next_day=day + dt.timedelta(days=1),
    )


@app.route("/errors")
def errors_view():
    conn = get_db()
    rows = conn.execute(
        "SELECT id, media_type, renamed_filename, original_path, error_message, updated_at "
        "FROM files WHERE status='error' ORDER BY updated_at DESC"
    ).fetchall()
    return render_template("errors.html", rows=rows)


@app.route("/junk")
def junk_view():
    conn = get_db()
    # Only files still actually sitting on disk. 'purged' is junk we
    # deleted ourselves; 'source_missing' is junk whose source file turned
    # out to already be gone -- discovered by checking existence directly,
    # since the source folders got cleaned up outside the app and nothing
    # here watches for that. Either way there's nothing left to show.
    rows = conn.execute(
        "SELECT f.id, f.ext, f.original_path, f.media_type, j.reason FROM files f "
        "LEFT JOIN junk_report j ON j.file_id = f.id "
        "WHERE f.media_type IN ('junk','unresolved') AND f.status NOT IN ('purged','source_missing') "
        "ORDER BY f.ext, f.original_path"
    ).fetchall()
    by_ext = conn.execute(
        "SELECT ext, COUNT(*) c FROM files WHERE media_type IN ('junk','unresolved') "
        "AND status NOT IN ('purged','source_missing') GROUP BY ext ORDER BY c DESC"
    ).fetchall()
    gone_count = conn.execute(
        "SELECT COUNT(*) c FROM files WHERE media_type IN ('junk','unresolved') "
        "AND status IN ('purged','source_missing')"
    ).fetchone()["c"]
    return render_template("junk.html", rows=rows, by_ext=by_ext, purged_count=gone_count)


# ---------------------------------------------------------------- duplicates
_BASE_NAME_RE = settings_mod.TIMESTAMP_NAME_RE   # any Settings-page "File names" pattern, plus _N


def _same_name_near_group_ids(conn, media_type: str) -> set:
    """Near groups where at least two live members share the same capture
    timestamp base name and differ only by the pipeline's "_N" collision
    suffix (e.g. 2009-06-10_18-16-23.jpg / 2009-06-10_18-16-23_1.jpg) --
    the same shot imported twice from different source folders. These are
    the near-duplicates actually worth reviewing; the rest (similar-looking
    but differently-timed shots) are hidden by default."""
    rows = conn.execute(
        "SELECT g.id gid, f.renamed_filename fn FROM dedup_groups g JOIN files f ON f.dedup_group_id = g.id "
        f"WHERE g.group_type='near' AND g.media_type=? AND g.resolved_at IS NULL AND f.status IN {DONE_STATUSES}",
        (media_type,),
    ).fetchall()
    bases: dict = {}
    keep = set()
    for r in rows:
        m = _BASE_NAME_RE.match(r["fn"] or "")
        if not m:
            continue
        seen = bases.setdefault(r["gid"], set())
        if m.group(1) in seen:
            keep.add(r["gid"])
        seen.add(m.group(1))
    return keep


@app.route("/duplicates")
def duplicates_list():
    conn = get_db()
    media_type = request.args.get("media_type", "photo")
    group_type = request.args.get("group_type", "exact")
    show_all = request.args.get("all") == "1"
    groups = conn.execute(
        # Only live members count: once one is deleted it moves to Trash, so
        # previewing it (lowest id) gave a broken thumbnail, and the stored
        # member_count / size still included it.
        f"SELECT g.id, g.group_type, "
        f"  (SELECT COUNT(*) FROM files f WHERE f.dedup_group_id = g.id AND f.status IN {DONE_STATUSES}) AS member_count, "
        f"  (SELECT f.id FROM files f WHERE f.dedup_group_id = g.id AND f.status IN {DONE_STATUSES} ORDER BY f.id LIMIT 1) AS sample_file_id, "
        f"  (SELECT f.renamed_filename FROM files f WHERE f.dedup_group_id = g.id AND f.status IN {DONE_STATUSES} ORDER BY f.id LIMIT 1) AS sample_filename, "
        f"  (SELECT COALESCE(SUM(f2.size_bytes),0) FROM files f2 WHERE f2.dedup_group_id = g.id AND f2.status IN {DONE_STATUSES}) AS total_bytes "
        "FROM dedup_groups g WHERE g.media_type=? AND g.group_type=? AND g.resolved_at IS NULL "
        "ORDER BY sample_filename ASC",
        (media_type, group_type),
    ).fetchall()
    counts = conn.execute(
        "SELECT group_type, COUNT(*) c FROM dedup_groups WHERE media_type=? AND resolved_at IS NULL GROUP BY group_type",
        (media_type,),
    ).fetchall()
    group_counts = {"exact": 0, "near": 0}
    for r in counts:
        group_counts[r["group_type"]] = r["c"]

    near_total = group_counts["near"]
    if group_type == "near" and not show_all:
        keep = _same_name_near_group_ids(conn, media_type)
        groups = [g for g in groups if g["id"] in keep]
        group_counts["near"] = len(keep)
    groups, spread = _flagged_last(conn, groups, group_type)
    likely_different = {gid for gid, sp in spread.items() if _likely_different(sp)}
    groups = groups[:200]
    return render_template(
        "duplicates_list.html", groups=groups, media_type=media_type,
        group_type=group_type, group_counts=group_counts, show_all=show_all, near_total=near_total,
        likely_different=likely_different,
    )


@app.route("/duplicates/resolve_all_exact", methods=["POST"])
def duplicates_resolve_all_exact():
    denied = _admin_only("resolve every duplicate at once")
    if denied:
        return denied
    conn = get_db()
    body = request.get_json(force=True)
    media_type = body.get("media_type", "photo")
    if media_type not in ("photo", "video"):
        return jsonify({"ok": False, "error": "invalid media type"}), 400

    stage_name = f"bulk_resolve_exact_{media_type}"
    busy = conn.execute(
        "SELECT 1 FROM pipeline_state WHERE stage_name=? AND status='in_progress'", (stage_name,)
    ).fetchone()
    if busy:
        return jsonify({"ok": False, "error": "already running"}), 409

    log_path = PROJECT_ROOT / f"{stage_name}.log"
    with open(log_path, "a") as log_file:
        subprocess.Popen(
            ["python3", "-m", "webapp.bulk_dedup", "--media-type", media_type],
            cwd=str(PROJECT_ROOT),
            stdout=log_file, stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    activity.log(conn, "bulk_resolve_exact_started", detail=media_type)
    return jsonify({"ok": True})


@app.route("/duplicates/resolve_all_exact/status")
def duplicates_resolve_all_exact_status():
    conn = get_db()
    media_type = request.args.get("media_type", "photo")
    stage_name = f"bulk_resolve_exact_{media_type}"
    row = conn.execute(
        "SELECT status, files_processed FROM pipeline_state WHERE stage_name=?", (stage_name,)
    ).fetchone()
    remaining = conn.execute(
        "SELECT COUNT(*) c FROM dedup_groups WHERE group_type='exact' AND media_type=? AND resolved_at IS NULL",
        (media_type,),
    ).fetchone()["c"]
    running = bool(row) and row["status"] == "in_progress"
    groups_done = row["files_processed"] if row else 0
    return jsonify({"running": running, "remaining": remaining, "groups_done": groups_done})


@app.route("/duplicates/resolve_selected", methods=["POST"])
def duplicates_resolve_selected():
    conn = get_db()
    body = request.get_json(force=True)
    group_ids = [int(g) for g in body.get("group_ids", [])]
    if not group_ids:
        return jsonify({"ok": False, "error": "no groups selected"}), 400

    # Only ever bulk-resolves *exact* groups (byte-identical, matched by
    # checksum -- keeping any one member is safe). Silently skips anything
    # else passed in, since "near" groups need an actual look at which copy
    # is best, not an arbitrary keep-first choice -- select mode is only
    # ever shown on the exact tab, so this should never actually filter
    # anything in normal use; it's a defensive backstop, not a UI path.
    valid_ids = [
        r["id"] for r in conn.execute(
            f"SELECT id FROM dedup_groups WHERE id IN ({','.join('?' * len(group_ids))}) "
            f"AND group_type='exact' AND resolved_at IS NULL",
            group_ids,
        ).fetchall()
    ]
    groups_done = 0
    files_trashed = 0
    for group_id in valid_ids:
        try:
            files_trashed += bulk_dedup.resolve_exact_group(conn, group_id)
        except Exception as e:  # one bad file must not fail the whole selection
            conn.rollback()
            app.logger.warning("resolve_selected: skipped group %s: %s", group_id, e)
            continue
        groups_done += 1
    activity.log(conn, "bulk_resolve_selected", detail=f"{groups_done} groups, {files_trashed} files")
    return jsonify({"ok": True, "groups_done": groups_done, "files_trashed": files_trashed})


@app.route("/duplicates/keep_all_selected", methods=["POST"])
def duplicates_keep_all_selected():
    conn = get_db()
    body = request.get_json(force=True)
    group_ids = [int(g) for g in body.get("group_ids", [])]
    if not group_ids:
        return jsonify({"ok": False, "error": "no groups selected"}), 400

    # Just marks the groups resolved with nothing deleted -- no "which is
    # better" judgment involved, so this is safe for exact AND near groups,
    # same reasoning as delete_selected below.
    valid_ids = [
        r["id"] for r in conn.execute(
            f"SELECT id FROM dedup_groups WHERE id IN ({','.join('?' * len(group_ids))}) AND resolved_at IS NULL",
            group_ids,
        ).fetchall()
    ]
    for group_id in valid_ids:
        conn.execute("UPDATE dedup_groups SET resolved_at=datetime('now') WHERE id=?", (group_id,))
    conn.commit()
    activity.log(conn, "bulk_keep_all_selected", detail=f"{len(valid_ids)} groups")
    return jsonify({"ok": True, "groups_done": len(valid_ids)})


@app.route("/duplicates/delete_selected", methods=["POST"])
def duplicates_delete_selected():
    conn = get_db()
    body = request.get_json(force=True)
    group_ids = [int(g) for g in body.get("group_ids", [])]
    if not group_ids:
        return jsonify({"ok": False, "error": "no groups selected"}), 400

    # Unlike resolve (which arbitrarily keeps one member -- only safe for
    # byte-identical "exact" groups), deleting every copy makes no
    # quality/which-is-better judgment call either way, so this doesn't
    # need the same exact-only restriction. Still scoped to whatever the
    # caller selected, same as resolve_selected.
    valid_ids = [
        r["id"] for r in conn.execute(
            f"SELECT id FROM dedup_groups WHERE id IN ({','.join('?' * len(group_ids))}) AND resolved_at IS NULL",
            group_ids,
        ).fetchall()
    ]
    groups_done = 0
    files_trashed = 0
    for group_id in valid_ids:
        files_trashed += bulk_dedup.delete_all_in_group(conn, group_id)
        groups_done += 1
    activity.log(conn, "bulk_delete_selected", detail=f"{groups_done} groups, {files_trashed} files")
    return jsonify({"ok": True, "groups_done": groups_done, "files_trashed": files_trashed})


# A "similar" group whose photos were taken this far apart (place or time)
# is very likely two different photos that just look alike, not a duplicate.
FALSE_MATCH_METERS = 1000
FALSE_MATCH_SECONDS = 86400


def _group_spread(conn, group_ids) -> dict:
    """{group_id: (max distance in m or None, time span in s or None)} over
    each group's live members."""
    import datetime as _dt
    ids = list(group_ids)
    if not ids:
        return {}
    pts, times = defaultdict(list), defaultdict(list)
    for i in range(0, len(ids), 900):
        chunk = ids[i:i + 900]
        for r in conn.execute(
            f"SELECT dedup_group_id g, gps_lat la, gps_lon lo, capture_datetime d FROM files "
            f"WHERE dedup_group_id IN ({','.join('?' * len(chunk))}) AND status IN {DONE_STATUSES}",
            chunk,
        ):
            if r["la"] is not None and r["lo"] is not None and (r["la"], r["lo"]) != (0, 0):
                pts[r["g"]].append((r["la"], r["lo"]))
            if r["d"]:
                try:
                    times[r["g"]].append(_dt.datetime.fromisoformat(r["d"]))
                except ValueError:
                    pass
    out = {}
    for g in ids:
        p = pts[g]
        far = max((geo_ops._distance_m(*a, *b) for n, a in enumerate(p) for b in p[n + 1:]), default=None)
        t = times[g]
        span = (max(t) - min(t)).total_seconds() if len(t) > 1 else None
        out[g] = (far, span)
    return out


def _likely_different(spread) -> bool:
    far, span = spread
    return (far is not None and far > FALSE_MATCH_METERS) or (span is not None and span > FALSE_MATCH_SECONDS)


def _flagged_last(conn, rows, group_type: str):
    """Similar groups that are probably different photos go to the end, so
    real duplicates get reviewed first. Exact groups are left as they are."""
    if group_type != "near":
        return rows, {}
    spread = _group_spread(conn, [r["id"] for r in rows])
    return sorted(rows, key=lambda r: _likely_different(spread[r["id"]])), spread


def _next_unresolved_group_id(conn, media_type: str, group_type: str, exclude_id: int, show_all: bool = False):
    """Same ordering as duplicates_list (filename ASC) so auto-advance lands
    wherever that group would appear next in the list -- and for near groups,
    within the same set the list was showing: the default filtered set
    (same-timestamp-name pairs), or every near group with show_all ("Show
    all similar groups")."""
    rows = conn.execute(
        "SELECT g.id, "
        f"  (SELECT f.renamed_filename FROM files f WHERE f.dedup_group_id = g.id AND f.status IN {DONE_STATUSES} ORDER BY f.id LIMIT 1) AS sample_filename "
        "FROM dedup_groups g WHERE g.media_type=? AND g.group_type=? AND g.resolved_at IS NULL AND g.id!=? "
        "ORDER BY sample_filename ASC",
        (media_type, group_type, exclude_id),
    ).fetchall()
    if group_type == "near" and not show_all:
        keep = _same_name_near_group_ids(conn, media_type)
        rows = [r for r in rows if r["id"] in keep]
    rows, _ = _flagged_last(conn, rows, group_type)
    return rows[0]["id"] if rows else None


@app.route("/duplicates/<int:group_id>/next_unresolved")
def duplicate_next_unresolved(group_id):
    """Read-only lookup for the lightbox: after deleting a group's
    second-to-last member (trash_file's own dedup-group sync already marks
    the group resolved once <=1 live member is left), the lightbox needs to
    know whether to keep browsing this group or move on -- this answers
    that without re-running (or faking) a resolve action."""
    conn = get_db()
    group = conn.execute("SELECT media_type, group_type FROM dedup_groups WHERE id=?", (group_id,)).fetchone()
    if not group:
        abort(404)
    next_id = _next_unresolved_group_id(conn, group["media_type"], group["group_type"], group_id,
                                        show_all=request.args.get("all") == "1")
    return jsonify({"next_group_id": next_id})


@app.route("/duplicates/<int:group_id>")
def duplicate_detail(group_id):
    conn = get_db()
    group = conn.execute("SELECT * FROM dedup_groups WHERE id=?", (group_id,)).fetchone()
    if not group:
        abort(404)
    members = conn.execute(
        "SELECT f.*, e.label AS event_label FROM files f LEFT JOIN events e ON e.id = f.event_id "
        "WHERE f.dedup_group_id=? AND f.status NOT IN ('trashed','purged') ORDER BY f.capture_datetime",
        (group_id,)
    ).fetchall()
    # Pre-pick the largest file as the copy to keep (for the same shot, the
    # bigger file is the higher resolution / quality one; no dimensions are
    # recorded to compare directly), and say so when the photos were taken
    # far apart in place or time.
    best_id = best_reason = None
    if len(members) > 1:
        if group["group_type"] == "exact":
            # Same picture in every copy -- keep the one carrying the user's own
            # additions, or for resized/re-saved copies the biggest one.
            best_id, best_reason = bulk_dedup.keeper_for_group(conn, group_id, [m["id"] for m in members])
        else:
            # Similar group: the unedited original, not just the biggest file.
            best_id, best_reason = bulk_dedup.pick_original(conn, [m["id"] for m in members])
    far, span = _group_spread(conn, [group_id])[group_id]
    apart = None
    if group["group_type"] == "near" and _likely_different((far, span)):
        bits = []
        if far is not None and far > FALSE_MATCH_METERS:
            bits.append(f"{far / 1000:.1f} km apart")
        if span is not None and span > FALSE_MATCH_SECONDS:
            bits.append(f"{span / 86400:.0f} days apart")
        apart = " and ".join(bits)
    return render_template("duplicate_detail.html", group=group, members=members, primary_path=primary_path,
                           show_all=request.args.get("all") == "1", best_id=best_id,
                           best_reason=best_reason, apart=apart)


@app.route("/duplicates/<int:group_id>/resolve", methods=["POST"])
def duplicate_resolve(group_id):
    conn = get_db()
    body = request.get_json(force=True)
    action = body.get("action")

    group_row = conn.execute("SELECT media_type, group_type FROM dedup_groups WHERE id=?", (group_id,)).fetchone()

    def _resolved_response(resolved: bool):
        next_id = None
        if resolved and group_row:
            next_id = _next_unresolved_group_id(conn, group_row["media_type"], group_row["group_type"], group_id,
                                                show_all=bool(body.get("all")))
        return jsonify({"ok": True, "resolved": resolved, "next_group_id": next_id})

    if action == "keep_all":
        conn.execute("UPDATE dedup_groups SET resolved_at=datetime('now') WHERE id=?", (group_id,))
        conn.commit()
        activity.log(conn, "dedup_keep_all", detail=f"group {group_id}")
        return _resolved_response(True)

    if action == "keep_one":
        keep_id = body["keep_file_id"]
        members = conn.execute("SELECT id FROM files WHERE dedup_group_id=?", (group_id,)).fetchall()
        if group_row and group_row["group_type"] == "exact":
            bulk_dedup.transfer_additions(conn, keep_id, [m["id"] for m in members])
        for m in members:
            if m["id"] != keep_id:
                trash_ops.trash_file(conn, m["id"])
                activity.log(conn, "delete", m["id"], detail=f"dedup group {group_id}, kept {keep_id}")
        conn.execute(
            "UPDATE dedup_groups SET resolved_at=datetime('now'), kept_file_id=? WHERE id=?",
            (keep_id, group_id),
        )
        conn.commit()
        return _resolved_response(True)

    if action == "delete_selected":
        bulk_dedup.before_trashing(conn, group_id, body.get("delete_file_ids", []))
        for fid in body.get("delete_file_ids", []):
            trash_ops.trash_file(conn, fid)
            activity.log(conn, "delete", fid, detail=f"dedup group {group_id}")
        remaining = conn.execute(
            "SELECT COUNT(*) c FROM files WHERE dedup_group_id=? AND status!='trashed'", (group_id,)
        ).fetchone()["c"]
        resolved = remaining <= 1
        if resolved:
            conn.execute("UPDATE dedup_groups SET resolved_at=datetime('now') WHERE id=?", (group_id,))
            conn.commit()
        return _resolved_response(resolved)

    if action == "delete_all":
        members = conn.execute("SELECT id FROM files WHERE dedup_group_id=?", (group_id,)).fetchall()
        for m in members:
            trash_ops.trash_file(conn, m["id"])
            activity.log(conn, "delete", m["id"], detail=f"dedup group {group_id}, delete all")
        conn.execute(
            "UPDATE dedup_groups SET resolved_at=datetime('now') WHERE id=?", (group_id,)
        )
        conn.commit()
        return _resolved_response(True)

    return jsonify({"ok": False, "error": "unknown action"}), 400


# ------------------------------------------------------------------ review
CATEGORIES = ("meme", "text_only", "medical")


@app.route("/review/<category>")
def review_category(category):
    conn = get_db()
    if category not in settings_mod.review_categories(conn):   # unknown, or turned off in Settings
        abort(404)
    min_score = float(request.args.get("min_score", 0.5))
    page = _page_arg()
    per_page = 200
    rows = conn.execute(
        f"SELECT c.file_id, c.score, f.current_path, f.media_type, f.size_bytes, f.capture_datetime, f.renamed_filename "
        f"FROM classifications c JOIN files f ON f.id = c.file_id "
        f"WHERE c.category=? AND c.review_status='unreviewed' AND c.score >= ? AND f.status IN {DONE_STATUSES} "
        f"ORDER BY c.score DESC LIMIT ? OFFSET ?",
        (category, min_score, per_page, (page - 1) * per_page),
    ).fetchall()
    return render_template("review.html", category=category, rows=rows, min_score=min_score, page=page)


@app.route("/review/<category>/bulk", methods=["POST"])
def review_bulk(category):
    if category not in CATEGORIES:
        abort(404)
    conn = get_db()
    body = request.get_json(force=True)
    for fid in body.get("keep_file_ids", []):
        conn.execute(
            "UPDATE classifications SET review_status='kept' WHERE file_id=? AND category=?", (fid, category)
        )
        activity.log(conn, "review_keep", fid, detail=category)
    for fid in body.get("ignore_file_ids", []):
        conn.execute(
            "UPDATE classifications SET review_status='ignored' WHERE file_id=? AND category=?", (fid, category)
        )
        activity.log(conn, "review_ignore", fid, detail=f"{category}: not a match")
    for fid in body.get("delete_file_ids", []):
        trash_ops.trash_file(conn, fid)
        conn.execute(
            "UPDATE classifications SET review_status='deleted' WHERE file_id=? AND category=?", (fid, category)
        )
        activity.log(conn, "delete", fid, detail=f"review:{category}")
    conn.commit()
    return jsonify({"ok": True})


# ------------------------------------------------------------------ browse
@app.route("/browse")
def browse_events():
    conn = get_db()
    media_type = request.args.get("media_type", "photo")
    # "No GPS" toggle: only albums with at least one live file lacking a
    # location (each tile then says how many), to find what needs Set location.
    no_gps = request.args.get("nogps") == "1"
    events = conn.execute(
        f"SELECT * FROM ("
        f"  SELECT e.*, "
        f"    (SELECT COUNT(*) FROM files f WHERE f.event_id = e.id AND f.status IN {DONE_STATUSES}) AS live_count, "
        f"    (SELECT COUNT(*) FROM files f WHERE f.event_id = e.id AND f.status IN {DONE_STATUSES} "
        f"       AND f.gps_lat IS NULL) AS no_gps_count, "
        # The chosen cover (album_covers) while it's still live in this album,
        # else the earliest photo.
        f"    COALESCE((SELECT f.id FROM album_covers ac JOIN files f ON f.id = ac.file_id "
        f"              WHERE ac.event_id = e.id AND f.event_id = e.id AND f.status IN {DONE_STATUSES}), "
        f"      (SELECT f.id FROM files f WHERE f.event_id = e.id AND f.status IN {DONE_STATUSES} "
        f"       ORDER BY f.capture_datetime LIMIT 1)) AS sample_file_id "
        f"  FROM events e WHERE e.media_type=? AND e.is_scan_batch=0"
        f") WHERE live_count > 0 {'AND no_gps_count > 0 ' if no_gps else ''}"
        f"ORDER BY start_datetime DESC",
        (media_type,),
    ).fetchall()

    view = request.args.get("view")
    if view == "holidays":
        # Every holiday album across all years, one section per holiday,
        # oldest first so each section reads as a year-by-year run.
        year_groups = [(name, []) for name, _ in HOLIDAYS]
        for e in reversed(events):
            name = holiday_for(e["label"])
            if name:
                next(lst for n, lst in year_groups if n == name).append(e)
        year_groups = [(n, lst) for n, lst in year_groups if lst]
        return render_template("browse_events.html", year_groups=year_groups, media_type=media_type, view=view,
                               no_gps=no_gps)

    year_groups = []
    current_year = None
    current_list = None
    for e in events:
        year = e["start_datetime"][:4] if e["start_datetime"] else "Unknown"
        if year != current_year:
            current_year = year
            current_list = []
            year_groups.append((year, current_list))
        current_list.append(e)

    return render_template("browse_events.html", year_groups=year_groups, media_type=media_type, view=view,
                           no_gps=no_gps)


# Matched against album labels, first hit wins -- so Christmas Eve and
# Christmas Day have to come before the generic Christmas season.
HOLIDAYS = [
    ("Halloween", re.compile(r"hall?oween", re.I)),
    ("Thanksgiving", re.compile(r"thanksgiving", re.I)),
    ("Christmas Eve", re.compile(r"christmas[\s_-]*eve(?![a-z])", re.I)),
    ("Christmas Day", re.compile(r"christmas[\s_-]*day", re.I)),
    ("Christmas", re.compile(r"christmas|xmas", re.I)),
]


def holiday_for(label: str) -> str | None:
    return next((name for name, pat in HOLIDAYS if pat.search(label or "")), None)


# Catch-all albums (a whole year of everyday photos) get split into one
# section per day instead of by place, since they're all at the house anyway.
DATE_SECTION_LABEL = re.compile(r"around[\s_-]*(the[\s_-]*)?house", re.I)


def date_sections(files):
    """[(heading, [files])] by capture day, undated last; None when the
    files all fall on one day."""
    sections = []
    undated = []
    for f in files:
        day = (f["capture_datetime"] or "")[:10]
        try:
            heading = dt.date.fromisoformat(day).strftime("%a, %b %-d, %Y")
        except ValueError:
            undated.append(f)
            continue
        if sections and sections[-1][0] == heading:
            sections[-1][1].append(f)
        else:
            sections.append((heading, [f]))
    if len(sections) + bool(undated) < 2:
        return None
    if undated:
        sections.append(("No date", undated))
    return sections


@app.route("/browse/scans")
def browse_scan_events():
    """Digitized old prints, kept out of the normal date-sorted Browse
    entirely -- their event "date" is really just when they got scanned,
    which has no place on a real timeline and would otherwise show up
    interleaved with actual dated albums. Sorted by label (the folder name
    someone already sorted them into) since date-order has no meaning here."""
    conn = get_db()
    events = conn.execute(
        "SELECT * FROM ("
        "  SELECT e.*, "
        "    (SELECT COUNT(*) FROM files f WHERE f.event_id = e.id AND f.status IN "
        f"     {DONE_STATUSES}) AS live_count, "
        f"    COALESCE((SELECT f.id FROM album_covers ac JOIN files f ON f.id = ac.file_id "
        f"              WHERE ac.event_id = e.id AND f.event_id = e.id AND f.status IN {DONE_STATUSES}), "
        "      (SELECT f.id FROM files f WHERE f.event_id = e.id AND f.status IN "
        f"       {DONE_STATUSES} ORDER BY f.id LIMIT 1)) AS sample_file_id "
        "  FROM events e WHERE e.is_scan_batch=1"
        # Empty "To-Sort..." holding albums stay listed so there's always a
        # place to move unsorted scans into, even before the first one lands.
        f") WHERE live_count > 0 OR {trash_ops.HOLDING_ALBUM_SQL} "
        "ORDER BY family_root IS NULL, family_root ASC, label ASC"
    ).fetchall()
    # Split by family archive (historical/<family>/ in the source tree):
    # tabs to pick one, and per-family sections when showing all.
    families = []
    for e in events:
        if e["family_root"] not in families:
            families.append(e["family_root"])
    family = request.args.get("family")
    if family:
        events = [e for e in events if (e["family_root"] or "unsorted") == family]
    family_groups = []
    for e in events:
        if not family_groups or family_groups[-1][0] != e["family_root"]:
            family_groups.append((e["family_root"], []))
        family_groups[-1][1].append(e)
    return render_template(
        "browse_scans.html", family_groups=family_groups, families=families, family=family,
    )


@app.route("/browse/<int:event_id>")
def browse_event_detail(event_id):
    conn = get_db()
    event = conn.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
    if not event:
        abort(404)
    files = conn.execute(
        f"SELECT * FROM files WHERE event_id=? AND status IN {DONE_STATUSES} ORDER BY capture_datetime",
        (event_id,),
    ).fetchall()
    # "No GPS only": just the files with no location. Prev/Next then skip to
    # the neighbouring albums that still have some, so you can work through
    # them in a row.
    no_gps = request.args.get("nogps") == "1"
    total_files = len(files)
    no_gps_count = sum(1 for f in files if f["gps_lat"] is None)
    if no_gps:
        files = [f for f in files if f["gps_lat"] is None]
    live_filter = f"(SELECT COUNT(*) FROM files f2 WHERE f2.event_id = e.id AND f2.status IN {DONE_STATUSES}) > 0"
    if no_gps:
        live_filter += (f" AND EXISTS (SELECT 1 FROM files f3 WHERE f3.event_id = e.id "
                        f"AND f3.status IN {DONE_STATUSES} AND f3.gps_lat IS NULL)")
    if event["is_scan_batch"]:
        # Scan-batch events have no meaningful date to compare on -- their
        # "timeline" is alphabetical by label (the folder name) within the
        # same family archive, matching how /browse/scans lists them.
        prev_event = conn.execute(
            f"SELECT id, label FROM events e WHERE is_scan_batch=1 AND family_root IS ? AND label < ? AND {live_filter} "
            f"ORDER BY label DESC LIMIT 1",
            (event["family_root"], event["label"]),
        ).fetchone()
        next_event = conn.execute(
            f"SELECT id, label FROM events e WHERE is_scan_batch=1 AND family_root IS ? AND label > ? AND {live_filter} "
            f"ORDER BY label ASC LIMIT 1",
            (event["family_root"], event["label"]),
        ).fetchone()
    else:
        prev_event = conn.execute(
            f"SELECT id, label FROM events e WHERE media_type=? AND is_scan_batch=0 AND start_datetime < ? AND {live_filter} "
            f"ORDER BY start_datetime DESC LIMIT 1",
            (event["media_type"], event["start_datetime"]),
        ).fetchone()
        next_event = conn.execute(
            f"SELECT id, label FROM events e WHERE media_type=? AND is_scan_batch=0 AND start_datetime > ? AND {live_filter} "
            f"ORDER BY start_datetime ASC LIMIT 1",
            (event["media_type"], event["start_datetime"]),
        ).fetchone()
    # Split into sections by where photos were taken when they span 2+
    # places; files are re-ordered to match so the lightbox's next/prev
    # follows the page.
    if not event["is_scan_batch"] and DATE_SECTION_LABEL.search(event["label"]):
        sections = date_sections(files)
    else:
        sections = geo_ops.location_sections(files)
    if sections:
        files = [f for _, members in sections for f in members]
    return render_template(
        "browse_event_detail.html", event=event, files=files, sections=sections,
        prev_event=prev_event, next_event=next_event,
        no_gps=no_gps, total_files=total_files, no_gps_count=no_gps_count,
    )


SHORT_VIDEO_MAX_SECONDS = 3


@app.route("/browse/short")
def browse_short_videos():
    conn = get_db()
    page = _page_arg()
    per_page = 60
    total = conn.execute(
        f"SELECT COUNT(*) c FROM files WHERE media_type='video' AND status IN {DONE_STATUSES} "
        f"AND duration_seconds IS NOT NULL AND duration_seconds < ?",
        (SHORT_VIDEO_MAX_SECONDS,),
    ).fetchone()["c"]
    files = conn.execute(
        f"SELECT * FROM files WHERE media_type='video' AND status IN {DONE_STATUSES} "
        f"AND duration_seconds IS NOT NULL AND duration_seconds < ? "
        f"ORDER BY duration_seconds ASC LIMIT ? OFFSET ?",
        (SHORT_VIDEO_MAX_SECONDS, per_page, (page - 1) * per_page),
    ).fetchall()
    has_more = page * per_page < total
    return render_template(
        "short_videos.html", files=files, page=page, has_more=has_more,
        total=total, max_seconds=SHORT_VIDEO_MAX_SECONDS,
    )


@app.route("/browse/vertical")
def browse_vertical_videos():
    # Portrait orientation (height > width) is the near-universal format for
    # TikTok/Reels/Shorts-style content -- there's no reliable filename or
    # metadata tag that says "this came from TikTok", but aspect ratio is a
    # strong, cheap proxy that empirically catches exactly this content here.
    conn = get_db()
    page = _page_arg()
    per_page = 60
    total = conn.execute(
        f"SELECT COUNT(*) c FROM files WHERE media_type='video' AND status IN {DONE_STATUSES} "
        f"AND width IS NOT NULL AND height IS NOT NULL AND height > width"
    ).fetchone()["c"]
    files = conn.execute(
        f"SELECT * FROM files WHERE media_type='video' AND status IN {DONE_STATUSES} "
        f"AND width IS NOT NULL AND height IS NOT NULL AND height > width "
        f"ORDER BY capture_datetime DESC LIMIT ? OFFSET ?",
        (per_page, (page - 1) * per_page),
    ).fetchall()
    has_more = page * per_page < total
    return render_template(
        "vertical_videos.html", files=files, page=page, has_more=has_more, total=total,
    )


@app.route("/search")
def search_view():
    conn = get_db()
    media_type = request.args.get("media_type", "all")
    people_raw = request.args.get("people", "").strip()
    # Match names regardless of how they were typed ("alice novak")
    # by mapping each to its stored spelling up front -- the faces lookup
    # below stays an exact match so it can use idx_faces_person.
    people = []
    if people_raw:
        stored = {r["person_name"].lower(): r["person_name"] for r in conn.execute(
            "SELECT DISTINCT person_name FROM faces WHERE person_name IS NOT NULL")}
        for p in (p.strip() for p in people_raw.split(",")):
            name = stored.get(p.lower(), p)
            if p and name not in people:
                people.append(name)
    place = request.args.get("place", "").strip()
    event_q = request.args.get("event", "").strip()
    description = request.args.get("description", "").strip()
    # "Short clips only" -- the same under-SHORT_VIDEO_MAX_SECONDS cut as
    # /browse/short, but combinable with people/place/event/description.
    # Short clips are videos by definition, so it overrides the media type.
    short = request.args.get("short") == "1"
    if short:
        media_type = "video"
    # "No GPS only" -- files with no location, to find what still needs one.
    no_gps = request.args.get("nogps") == "1"
    page = _page_arg()
    per_page = 300
    # newest / oldest by capture date (undated historical scans always last),
    # or "match" (best description match first -- only meaningful with a
    # description; defaults to it there, and to newest otherwise).
    sort = request.args.get("sort") or ("match" if description else "newest")
    if sort not in ("newest", "oldest", "match"):
        sort = "newest"
    if sort == "match" and not description:
        sort = "newest"

    # Picking Photos or Videos on its own is a search too (every video,
    # newest first) -- "All" with nothing else typed stays an empty form.
    has_query = bool(people or place or event_q or description or short or no_gps
                     or media_type in ("photo", "video"))

    where = [f"f.status IN {DONE_STATUSES}"]
    params: list = []

    if media_type in ("photo", "video"):
        where.append("f.media_type=?")
        params.append(media_type)

    if short:
        where.append("f.duration_seconds IS NOT NULL AND f.duration_seconds < ?")
        params.append(SHORT_VIDEO_MAX_SECONDS)

    if no_gps:
        where.append("f.gps_lat IS NULL")

    if people:
        # "multiple people" means photos with ALL of them together, not
        # any one of them -- the far more useful search when you're
        # actually trying to find e.g. a specific shot of Alice and Dave
        # together, not every photo of either one individually.
        placeholders = ",".join("?" * len(people))
        where.append(
            f"f.id IN (SELECT file_id FROM faces WHERE ignored=0 AND person_name IN ({placeholders}) "
            f"GROUP BY file_id HAVING COUNT(DISTINCT person_name) = ?)"
        )
        params.extend(people)
        params.append(len(people))

    if place:
        where.append(
            "f.event_id IN (SELECT id FROM events WHERE place_name LIKE ?)"
        )
        params.append(f"%{place}%")

    if event_q:
        where.append(
            "f.event_id IN (SELECT id FROM events WHERE label LIKE ?)"
        )
        params.append(f"%{event_q}%")

    clip_scores = {}
    if description:
        candidate_ids = {r["id"] for r in conn.execute(
            f"SELECT f.id FROM files f WHERE {' AND '.join(where)}", params)}
        clip_scores = clip_search.search(conn, description, candidate_ids)
        if not clip_scores:
            # Either nothing scored above threshold, or embeddings aren't
            # ready yet -- either way there's nothing to show, and running
            # the structural filters with an empty "IN ()" would be a SQL
            # error, not just zero rows.
            return render_template(
                "search.html", results=[], total=0, page=1, has_more=False,
                has_query=True, media_type=media_type, people=people,
                place=place, event_q=event_q, description=description, sort=sort,
                short=short, short_max=SHORT_VIDEO_MAX_SECONDS, no_gps=no_gps,
            )
        placeholders = ",".join("?" * len(clip_scores))
        where.append(f"f.id IN ({placeholders})")
        params.extend(clip_scores.keys())

    results = []
    total = 0
    has_more = False
    if has_query:
        where_sql = " AND ".join(where)
        if description:
            # Relevance ranking (the CLIP score) isn't expressible as a
            # plain SQL ORDER BY, and the candidate set is already capped
            # small by clip_search -- fetch it all and paginate in Python
            # instead of pushing LIMIT/OFFSET down to SQL.
            all_rows = conn.execute(f"SELECT f.* FROM files f WHERE {where_sql}", params).fetchall()
            if sort == "match":
                all_rows = sorted(all_rows, key=lambda r: clip_scores.get(r["id"], 0), reverse=True)
            else:
                newest = sort == "newest"
                dated = sorted((r for r in all_rows if not r["is_scan_batch"]),
                               key=lambda r: r["capture_datetime"] or "", reverse=newest)
                undated = sorted((r for r in all_rows if r["is_scan_batch"]),
                                 key=lambda r: r["capture_datetime"] or "", reverse=newest)
                all_rows = dated + undated
            total = len(all_rows)
            start = (page - 1) * per_page
            results = all_rows[start:start + per_page]
            has_more = start + per_page < total
        else:
            total = conn.execute(
                f"SELECT COUNT(*) c FROM files f WHERE {where_sql}", params
            ).fetchone()["c"]
            results = conn.execute(
                f"SELECT f.* FROM files f WHERE {where_sql} ORDER BY f.is_scan_batch ASC, "
                f"f.capture_datetime {'ASC' if sort == 'oldest' else 'DESC'} LIMIT ? OFFSET ?",
                params + [per_page, (page - 1) * per_page],
            ).fetchall()
            has_more = page * per_page < total

    return render_template(
        "search.html", results=results, total=total, page=page, has_more=has_more,
        has_query=has_query, media_type=media_type, people=people,
        place=place, event_q=event_q, description=description, sort=sort,
        short=short, short_max=SHORT_VIDEO_MAX_SECONDS, no_gps=no_gps,
    )


@app.route("/files/bulk_delete", methods=["POST"])
def files_bulk_delete():
    conn = get_db()
    body = request.get_json(force=True)
    detail = body.get("detail", "browse bulk delete")
    deleted = 0
    for fid in body.get("file_ids", []):
        if trash_ops.trash_file(conn, fid):
            activity.log(conn, "delete", fid, detail=detail)
            deleted += 1
    return jsonify({"ok": True, "deleted": deleted})


@app.route("/api/events")
def api_events():
    conn = get_db()
    media_type = request.args.get("media_type", "photo")
    # Excludes emptied albums (every member deleted) -- without this, an
    # album like a fully-deleted "Post-Secret-Images" event stayed forever
    # in the move-to-album picker even though it no longer has anything in
    # it, same live-file check the main Browse list already uses.
    rows = conn.execute(
        f"SELECT * FROM (SELECT id, label, start_datetime, end_datetime, is_scan_batch, "
        f"(SELECT COUNT(*) FROM files f WHERE f.event_id = e.id AND f.status IN {DONE_STATUSES}) AS live_count "
        f"FROM events e WHERE media_type=?) "
        # ...except empty historical "To-Sort..." holding albums, kept so
        # unsorted scans always have somewhere to go.
        f"WHERE live_count > 0 OR (is_scan_batch=1 AND {trash_ops.HOLDING_ALBUM_SQL}) "
        f"ORDER BY label",
        (media_type,),
    ).fetchall()
    events = [dict(r) for r in rows]
    # file_ids (the files about to be moved) lets the picker suggest albums
    # dated near them and leave out the album they're already in.
    ids = [int(x) for x in request.args.get("file_ids", "").split(",") if x.strip().isdigit()][:2000]
    if not ids:
        return jsonify(events)
    placeholders = ",".join("?" * len(ids))
    sel = conn.execute(
        f"SELECT capture_datetime, event_id FROM files WHERE id IN ({placeholders})", ids
    ).fetchall()
    dates = sorted(r["capture_datetime"] for r in sel if r["capture_datetime"])
    return jsonify({
        "events": events,
        "near_date": dates[len(dates) // 2] if dates else None,
        "current_event_ids": sorted({r["event_id"] for r in sel if r["event_id"] is not None}),
    })


@app.route("/events/<int:event_id>/set_cover", methods=["POST"])
def event_set_cover(event_id):
    """pick the photo the album list shows for this album."""
    conn = get_db()
    body = request.get_json(force=True)
    try:
        file_id = int(body.get("file_id"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "No photo given."}), 400
    ev = conn.execute("SELECT label FROM events WHERE id=?", (event_id,)).fetchone()
    if not ev:
        abort(404)
    f = conn.execute(
        f"SELECT id FROM files WHERE id=? AND event_id=? AND status IN {DONE_STATUSES}", (file_id, event_id)
    ).fetchone()
    if not f:
        return jsonify({"ok": False, "error": "That photo isn't in this album."}), 409
    conn.execute(
        "INSERT INTO album_covers (event_id, file_id) VALUES (?, ?) "
        "ON CONFLICT(event_id) DO UPDATE SET file_id=excluded.file_id, set_at=datetime('now')",
        (event_id, file_id),
    )
    conn.commit()
    activity.log(conn, "album_cover", file_id, detail=f"cover of {ev['label']} (event {event_id})")
    return jsonify({"ok": True})


@app.route("/events/<int:event_id>/rename", methods=["POST"])
def event_rename(event_id):
    conn = get_db()
    body = request.get_json(force=True)
    old_label_row = conn.execute("SELECT label FROM events WHERE id=?", (event_id,)).fetchone()
    if not old_label_row:
        abort(404)
    ok, result = move_ops.rename_event(conn, event_id, body.get("label", ""))
    if not ok:
        return jsonify({"ok": False, "error": result}), 409
    activity.log(conn, "event_rename", detail=f"{old_label_row['label']} -> {result}")
    twin = _rename_twin_album(conn, event_id, old_label_row["label"], result)
    return jsonify({"ok": True, "label": result, "twin": twin})


def _rename_twin_album(conn, event_id, old_label, new_label):
    """renaming a photo album also renames its video album
    (same old name), and vice versa, so the two stay paired. If an album of
    the other type already has the new name, the twin's files join it (the
    emptied twin is removed by delete_event_if_empty). Returns a short note."""
    if old_label == new_label:
        return None
    me = conn.execute("SELECT media_type FROM events WHERE id=?", (event_id,)).fetchone()
    other = "video" if me["media_type"] == "photo" else "photo"
    twin = conn.execute("SELECT id FROM events WHERE media_type=? AND label=?", (other, old_label)).fetchone()
    if not twin:
        return None
    ok, res = move_ops.rename_event(conn, twin["id"], new_label)
    if ok:
        activity.log(conn, "event_rename", detail=f"{old_label} -> {res} ({other} album, renamed with its {me['media_type']} album)")
        return f"{other} album renamed too"
    target = conn.execute("SELECT id FROM events WHERE media_type=? AND label=?", (other, new_label)).fetchone()
    if not target:
        return None
    n = 0
    for r in conn.execute("SELECT id FROM files WHERE event_id=? AND status IN ('moved','converted','remuxed','skipped_ok')", (twin["id"],)).fetchall():
        if move_ops.move_file_to_event(conn, r["id"], target["id"]):
            activity.log(conn, "move_to_album", r["id"], detail=f"event {twin['id']} -> event {target['id']} ({other} album {old_label} joined {new_label} with its {me['media_type']} album)")
            n += 1
    conn.commit()
    move_ops.recompute_event_bounds(conn, target["id"])
    return f"{n} {other} files joined the existing {other} album"


@app.route("/events/<int:event_id>/set_date", methods=["POST"])
def event_set_date(event_id):
    conn = get_db()
    body = request.get_json(force=True)
    ok, result = move_ops.set_event_date(conn, event_id, body.get("date", ""))
    if not ok:
        return jsonify({"ok": False, "error": result}), 400
    activity.log(conn, "event_set_date", detail=f"event {event_id} -> {body.get('date')} ({result})")
    return jsonify({"ok": True, "detail": result})


@app.route("/files/set_date", methods=["POST"])
def files_set_date():
    conn = get_db()
    body = request.get_json(force=True)
    try:
        file_ids = [int(i) for i in body.get("file_ids") or []]
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "bad file list"}), 400
    ok, result = move_ops.set_files_date(conn, file_ids, body.get("date", ""))
    if not ok:
        return jsonify({"ok": False, "error": result}), 400
    activity.log(conn, "files_set_date", detail=f"{len(file_ids)} selected -> {body.get('date')} ({result})")
    return jsonify({"ok": True, "detail": result})


# postJSON() throws on non-2xx, so these report problems as ok:false.
@app.route("/files/geocode", methods=["POST"])
def files_geocode():
    body = request.get_json(force=True)
    address = (body.get("address") or "").strip()
    if not address:
        return jsonify({"ok": False, "error": "enter an address"})
    saved = geo_ops.find_saved_place(address)
    try:
        matches = ([{"lat": saved["lat"], "lon": saved["lon"], "display_name": f'{saved["name"]} -- {saved["address"]}'}]
                   if saved else geo_ops.geocode(address))
    except Exception:
        return jsonify({"ok": False, "error": "couldn't reach the address lookup service -- is the internet up?"})
    if not matches:
        return jsonify({"ok": False, "error": "no match found for that address -- try adding the town or zip"})
    counts = geo_ops.location_counts(get_db(), [int(i) for i in body.get("file_ids") or []])
    return jsonify({"ok": True, "matches": matches, **counts})


@app.route("/api/saved_places")
def api_saved_places():
    return jsonify([{"name": p["name"], "address": p["address"]} for p in geo_ops.saved_places()])


@app.route("/files/set_location", methods=["POST"])
def files_set_location():
    conn = get_db()
    body = request.get_json(force=True)
    try:
        lat, lon = float(body["lat"]), float(body["lon"])
        file_ids = [int(i) for i in body.get("file_ids") or []]
    except (KeyError, TypeError, ValueError):
        return jsonify({"ok": False, "error": "missing coordinates"})
    ok, result = geo_ops.set_files_location(conn, file_ids, lat, lon, bool(body.get("overwrite")))
    if not ok:
        return jsonify({"ok": False, "error": result})
    place = (body.get("place") or "").strip()[:200]
    activity.log(conn, "set_location", detail=f"{len(file_ids)} selected -> {place} ({lat:.5f}, {lon:.5f}): {result}")
    return jsonify({"ok": True, "detail": result})


@app.route("/files/move_to_event", methods=["POST"])
def files_move_to_event():
    conn = get_db()
    body = request.get_json(force=True)
    file_ids = body.get("file_ids", [])
    if not file_ids:
        return jsonify({"ok": False, "error": "no files selected"}), 400

    event_id = body.get("event_id")
    new_label = (body.get("new_event_label") or "").strip()

    if not event_id and new_label:
        first = conn.execute("SELECT media_type FROM files WHERE id=?", (file_ids[0],)).fetchone()
        if not first:
            return jsonify({"ok": False, "error": "file not found"}), 404
        event_id = move_ops.create_event(conn, first["media_type"], new_label)

    if not event_id:
        return jsonify({"ok": False, "error": "choose an album or name a new one"}), 400

    moved = 0
    source_ids = set()
    for fid in file_ids:
        row = conn.execute("SELECT event_id FROM files WHERE id=?", (fid,)).fetchone()
        source = row["event_id"] if row else None
        if move_ops.move_file_to_event(conn, fid, event_id):
            # Source album in the detail too, so a move can be undone from
            # the Activity log alone.
            activity.log(conn, "move_to_album", fid, detail=f"event {source} -> event {event_id}")
            if source is not None:
                source_ids.add(source)
            moved += 1
    # The albums the files left need their count/date range refreshed as
    # well -- otherwise they kept showing the pre-move count and dates.
    for ev in source_ids | {event_id}:
        move_ops.recompute_event_bounds(conn, ev)
    return jsonify({"ok": True, "moved": moved, "event_id": event_id})


# --------------------------------------------------------------- thumbnail
ROTATION_REVIEW_DISMISSED = config.ORG_ROOT / "facerot_dismissed.json"


def _read_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


@app.route("/review/rotation")
def rotation_review():
    # Photos pipeline/face_rotation_scan.py thinks are sideways or upside
    # down (faces only upright after a turn) that weren't confident enough
    # to turn automatically -- each tile previews the suggested turn.
    conn = get_db()
    candidates = _read_json(config.ORG_ROOT / "facerot_candidates.json", [])
    applied = {i for i, _ in _read_json(config.ORG_ROOT / "facerot_applied.json", {}).get("done", [])}
    dismissed = set(_read_json(ROTATION_REVIEW_DISMISSED, []))
    turned = {r["file_id"] for r in conn.execute(
        "SELECT DISTINCT file_id FROM activity_log WHERE action LIKE 'rotate_%' AND file_id IS NOT NULL"
    )}
    pending = [c for c in candidates if c[0] not in applied | dismissed | turned]
    pending.sort(key=lambda c: -(c[2] - c[3]))
    live = {r["id"] for r in conn.execute(
        f"SELECT id FROM files WHERE status IN {DONE_STATUSES} AND id IN ({','.join('?' * len(pending)) or 'NULL'})",
        [c[0] for c in pending],
    )}
    files = [{"id": c[0], "turn": c[1]} for c in pending if c[0] in live]
    return render_template("rotation_review.html", files=files)


@app.route("/review/rotation/dismiss", methods=["POST"])
def rotation_review_dismiss():
    ids = [int(i) for i in request.get_json(force=True).get("file_ids", [])]
    dismissed = set(_read_json(ROTATION_REVIEW_DISMISSED, []))
    dismissed.update(ids)
    ROTATION_REVIEW_DISMISSED.write_text(json.dumps(sorted(dismissed)))
    return jsonify({"ok": True, "count": len(ids)})


@app.route("/thumbnail/<int:file_id>")
def thumbnail(file_id):
    conn = get_db()
    row = conn.execute(
        "SELECT status, media_type, current_path, conversion_output_path, duration_seconds FROM files WHERE id=?",
        (file_id,),
    ).fetchone()
    if not row or row["status"] == "purged":
        abort(404)
    path = primary_path(row)
    if not path or not Path(path).exists():
        abort(404)
    if row["media_type"] == "photo":
        thumb = thumbnails.ensure_photo_thumbnail(file_id, path)
    else:
        thumb = thumbnails.ensure_video_thumbnail(file_id, path, row["duration_seconds"])
    if not thumb:
        abort(404)
    return send_file(thumb, mimetype="image/jpeg")


@app.route("/file/<int:file_id>")
def full_file(file_id):
    conn = get_db()
    row = conn.execute("SELECT status, current_path, conversion_output_path FROM files WHERE id=?", (file_id,)).fetchone()
    if not row or row["status"] in ("trashed", "purged"):
        # Defense in depth: a deleted file's path columns should already be
        # cleared/pointing nowhere, but never serve by path alone without
        # checking status too -- a stale path could otherwise coincidentally
        # resolve to a completely different, live file (this happened for
        # real with a purged video whose leftover conversion_output_path
        # matched another file's actual location).
        abort(404)
    path = primary_path(row)
    if not path or not Path(path).exists():
        abort(404)
    return send_file(path)


@app.route("/files/<int:file_id>/delete", methods=["POST"])
def file_delete(file_id):
    conn = get_db()
    group = conn.execute("SELECT dedup_group_id FROM files WHERE id=?", (file_id,)).fetchone()
    if group:  # deleting one copy of a same-picture group: its GPS / face names go to the copy kept
        bulk_dedup.before_trashing(conn, group["dedup_group_id"], [file_id])
    ok = trash_ops.trash_file(conn, file_id)
    if ok:
        activity.log(conn, "delete", file_id, detail="viewer")
    return jsonify({"ok": ok})


@app.route("/files/<int:file_id>/rotate", methods=["POST"])
def file_rotate(file_id):
    conn = get_db()
    body = request.get_json(force=True)
    direction = "ccw" if body.get("direction") == "ccw" else "cw"

    row = conn.execute("SELECT media_type, current_path FROM files WHERE id=?", (file_id,)).fetchone()
    if not row or row["media_type"] != "photo" or not row["current_path"]:
        return jsonify({"ok": False, "error": "not a rotatable photo"}), 400
    path = Path(row["current_path"])
    if not path.exists():
        return jsonify({"ok": False, "error": "file missing"}), 404

    ops = photo_edit.rotate_photo_file(path, direction)
    ok = ops is not None
    if ok:
        thumbnails.thumb_path(file_id).unlink(missing_ok=True)
        conn.execute(
            "UPDATE files SET size_bytes=?, sha256=NULL, phash=NULL, updated_at=datetime('now') WHERE id=?",
            (path.stat().st_size, file_id),
        )
        conn.commit()
        # Face boxes are measured on the upright (EXIF-applied) image, so
        # baking the orientation doesn't move them -- only the turn does.
        faces_ops.transform_file_regions(conn, file_id, [direction])
        activity.log(conn, f"rotate_{direction}", file_id)
    return jsonify({"ok": ok})


# ------------------------------------------------------------------ faces
@app.route("/faces")
def faces_overview():
    conn = get_db()
    # sample_face_id must come from a face whose photo is still actually
    # live -- after all the trash/purge cleanup, MIN(id) (or a pinned
    # cover) can easily land on a face whose file is long gone, and
    # face_thumb() 404s for it. The broken <img> then falls back to
    # rendering its alt text as plain visible words in the tile, which
    # reads as a UI bug even though the real cause is upstream data.
    people = conn.execute(
        "SELECT f.person_name, COUNT(DISTINCT f.file_id) c, "
        "  COALESCE("
        "    (SELECT pc.face_id FROM person_covers pc "
        f"     JOIN faces fc3 ON fc3.id = pc.face_id JOIN files f3 ON f3.id = fc3.file_id "
        f"     WHERE pc.person_name = f.person_name AND f3.status IN {DONE_STATUSES}), "
        "    (SELECT MIN(fc2.id) FROM faces fc2 JOIN files f2 ON f2.id = fc2.file_id "
        f"     WHERE fc2.person_name = f.person_name AND fc2.ignored=0 AND f2.status IN {DONE_STATUSES})"
        "  ) AS sample_face_id "
        # Only count/list live photos -- a person whose every tagged photo
        # has since been trashed/purged would otherwise get a NULL
        # sample_face_id and blow up url_for() in the template.
        "FROM faces f JOIN files fl ON fl.id = f.file_id "
        f"WHERE f.person_name IS NOT NULL AND f.ignored=0 AND fl.status IN {DONE_STATUSES} "
        "GROUP BY f.person_name ORDER BY c DESC"
    ).fetchall()
    clusters = conn.execute(
        "SELECT * FROM ("
        "  SELECT cluster_id, COUNT(*) c, "
        "    (SELECT MIN(fc2.id) FROM faces fc2 JOIN files f2 ON f2.id = fc2.file_id "
        "     WHERE fc2.cluster_id = faces.cluster_id AND fc2.source='detected' AND fc2.person_name IS NULL "
        f"     AND fc2.ignored=0 AND f2.status IN {DONE_STATUSES}) AS sample_face_id "
        "  FROM faces "
        "  WHERE source='detected' AND person_name IS NULL AND ignored=0 AND cluster_id IS NOT NULL "
        "  GROUP BY cluster_id HAVING c >= 2"
        ") WHERE sample_face_id IS NOT NULL "  # every face in the cluster is on a since-deleted photo -- nothing to review
        "ORDER BY c DESC LIMIT 200"
    ).fetchall()
    # A single crop is often too little context to recognize who a cluster
    # actually is -- a few different photos of the same person help a lot
    # more. One extra small query per cluster (up to 200 here, each a cheap
    # indexed lookup) rather than a window-function query, to keep this
    # readable.
    # Year alongside each sample -- baby photos of different kids often
    # look near-identical at a glance, but the family already knows roughly
    # when each kid was born, so a year is often the fastest way to tell
    # them apart while naming a cluster.
    cluster_samples = {}
    for c in clusters:
        sample_rows = conn.execute(
            "SELECT fc2.id, fc2.file_id, f2.capture_datetime FROM faces fc2 JOIN files f2 ON f2.id = fc2.file_id "
            "WHERE fc2.cluster_id=? AND fc2.source='detected' AND fc2.person_name IS NULL AND fc2.ignored=0 "
            f"AND f2.status IN {DONE_STATUSES} ORDER BY fc2.id LIMIT 4",
            (c["cluster_id"],),
        ).fetchall()
        cluster_samples[c["cluster_id"]] = [
            {"id": r["id"], "file_id": r["file_id"], "year": r["capture_datetime"][:4] if r["capture_datetime"] else None}
            for r in sample_rows
        ]
    singleton_count = conn.execute(
        "SELECT COUNT(*) c FROM ("
        "  SELECT cluster_id FROM faces WHERE source='detected' AND person_name IS NULL AND ignored=0 "
        "  AND cluster_id IS NOT NULL GROUP BY cluster_id HAVING COUNT(*) = 1"
        ")"
    ).fetchone()["c"]
    pending_detection = conn.execute(
        "SELECT COUNT(*) c FROM files f WHERE f.media_type='photo' AND f.status IN "
        f"{DONE_STATUSES} AND f.id NOT IN (SELECT file_id FROM faces WHERE source='detected') "
        "AND f.id IN (SELECT file_id FROM faces WHERE source='embedded_metadata' AND person_name IS NULL)"
    ).fetchone()["c"]
    return render_template(
        "faces_overview.html", people=people, clusters=clusters, cluster_samples=cluster_samples,
        singleton_count=singleton_count, pending_detection=pending_detection,
    )


@app.route("/faces/person/<path:name>")
def faces_person_detail(name):
    conn = get_db()
    rows = conn.execute(
        f"SELECT f.id, f.renamed_filename, f.capture_datetime, f.media_type, f.duration_seconds, f.gps_lat, "
        f"MIN(fc.id) AS face_id FROM faces fc "
        f"JOIN files f ON f.id = fc.file_id "
        f"WHERE fc.person_name=? AND fc.ignored=0 AND f.status IN {DONE_STATUSES} "
        f"GROUP BY f.id "
        f"ORDER BY f.capture_datetime",
        (name,),
    ).fetchall()
    return render_template("faces_person.html", person_name=name, files=rows)


@app.route("/faces/person/<path:name>/rename", methods=["POST"])
def faces_person_rename(name):
    conn = get_db()
    body = request.get_json(force=True)
    new_name = (body.get("name") or "").strip()
    if not new_name:
        return jsonify({"ok": False, "error": "enter a name"}), 400
    n = faces_ops.rename_person(conn, name, new_name)
    activity.log(conn, "face_rename", detail=f"{name} -> {new_name} ({n} photos)")
    return jsonify({"ok": True, "name": new_name, "photos_updated": n})


@app.route("/faces/person/<path:name>/set_cover", methods=["POST"])
def faces_set_cover(name):
    conn = get_db()
    body = request.get_json(force=True)
    face_id = body.get("face_id")
    row = conn.execute("SELECT id FROM faces WHERE id=? AND person_name=?", (face_id, name)).fetchone()
    if not row:
        return jsonify({"ok": False, "error": "that face doesn't belong to this person"}), 400
    conn.execute(
        "INSERT INTO person_covers (person_name, face_id) VALUES (?, ?) "
        "ON CONFLICT(person_name) DO UPDATE SET face_id=excluded.face_id",
        (name, face_id),
    )
    conn.commit()
    return jsonify({"ok": True})


@app.route("/api/known_face_names")
def api_known_face_names():
    conn = get_db()
    rows = conn.execute(
        "SELECT person_name, COUNT(*) c FROM faces WHERE person_name IS NOT NULL "
        "GROUP BY person_name ORDER BY c DESC"
    ).fetchall()
    return jsonify([r["person_name"] for r in rows])


@app.route("/files/<int:file_id>/faces_detail")
def file_faces_detail(file_id):
    conn = get_db()
    rows = conn.execute(
        "SELECT id, person_name, region_x, region_y, region_w, region_h, cluster_id FROM faces "
        "WHERE file_id=? AND ignored=0 AND NOT (person_name IS NULL AND region_w=0)",
        (file_id,),
    ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.route("/faces/<int:face_id>/name", methods=["POST"])
def face_name_single(face_id):
    conn = get_db()
    body = request.get_json(force=True)
    name = (body.get("name") or "").strip()
    if not name:
        return jsonify({"ok": False, "error": "enter a name"}), 400
    row = conn.execute("SELECT cluster_id, file_id FROM faces WHERE id=?", (face_id,)).fetchone()
    if not row:
        abort(404)
    # This is the single-face editor (naming or correcting one specific
    # face from within a photo) -- it must only ever touch this one row.
    # It used to fall through to name_cluster() whenever the face had a
    # cluster_id, which renamed *every* face in that cluster (regardless of
    # what they were already named) just because the user corrected one
    # mismatched face -- silently mass-relabeling everyone else genuinely
    # in that cluster, including overwriting embedded photo metadata for
    # every one of them. Splitting the face out of its cluster (cluster_id
    # -> NULL) keeps it from being swept up by a future whole-cluster
    # rename of the group it used to belong to.
    conn.execute(
        "UPDATE faces SET person_name=?, cluster_id=NULL, written_back=0 WHERE id=?",
        (name, face_id),
    )
    conn.commit()
    faces_ops.write_back_regions(conn, row["file_id"])
    activity.log(conn, "face_name_single", detail=f"face {face_id} -> {name}")
    return jsonify({"ok": True, "name": name})


@app.route("/faces/<int:face_id>/untag", methods=["POST"])
def face_untag_single(face_id):
    """Removes the name from one face box in the photo viewer (the box stays,
    unnamed), or with {"not_a_face": true} hides the box altogether."""
    conn = get_db()
    body = request.get_json(silent=True) or {}
    row = conn.execute("SELECT file_id, person_name FROM faces WHERE id=?", (face_id,)).fetchone()
    if not row:
        abort(404)
    not_a_face = bool(body.get("not_a_face"))
    faces_ops.untag_faces(conn, [face_id], not_a_face=not_a_face)
    what = "not a face" if not_a_face else "untagged"
    activity.log(conn, "face_untag", file_id=row["file_id"], detail=f"face {face_id} ({row['person_name'] or 'unnamed'}) {what}")
    return jsonify({"ok": True})


@app.route("/faces/person/<path:name>/untag_file", methods=["POST"])
def faces_person_untag_file(name):
    """Takes this person's name off every face of theirs in one photo -- the
    person page's per-photo remove button for a wrongly tagged photo."""
    conn = get_db()
    body = request.get_json(force=True)
    try:
        file_id = int(body["file_id"])
    except (KeyError, TypeError, ValueError):
        return jsonify({"ok": False, "error": "missing photo"}), 400
    ids = [r[0] for r in conn.execute(
        "SELECT id FROM faces WHERE file_id=? AND person_name=?", (file_id, name))]
    if not ids:
        return jsonify({"ok": False, "error": "that photo isn't tagged with this name"}), 404
    faces_ops.untag_faces(conn, ids)
    activity.log(conn, "face_untag", file_id=file_id, detail=f"{name} removed from photo ({len(ids)} face(s))")
    return jsonify({"ok": True, "faces_untagged": len(ids)})


@app.route("/files/<int:file_id>/faces/add", methods=["POST"])
def file_faces_add(file_id):
    conn = get_db()
    body = request.get_json(force=True)
    name = (body.get("name") or "").strip()
    try:
        x, y, w, h = float(body["x"]), float(body["y"]), float(body["w"]), float(body["h"])
    except (KeyError, TypeError, ValueError):
        return jsonify({"ok": False, "error": "invalid region"}), 400
    if not name or w <= 0 or h <= 0:
        return jsonify({"ok": False, "error": "enter a name and draw a box"}), 400
    file_row = conn.execute("SELECT id FROM files WHERE id=?", (file_id,)).fetchone()
    if not file_row:
        abort(404)
    cur = conn.execute(
        "INSERT INTO faces (file_id, source, person_name, region_x, region_y, region_w, region_h, "
        "ignored, written_back) VALUES (?, 'detected', ?, ?, ?, ?, ?, 0, 0)",
        (file_id, name, x, y, w, h),
    )
    conn.commit()
    faces_ops.write_back_regions(conn, file_id)
    activity.log(conn, "face_add_manual", detail=f"file {file_id} -> {name}")
    return jsonify({"ok": True, "face_id": cur.lastrowid})


@app.route("/faces/cluster/<int:cluster_id>/name", methods=["POST"])
def faces_cluster_name(cluster_id):
    conn = get_db()
    body = request.get_json(force=True)
    name = (body.get("name") or "").strip()
    if not name:
        return jsonify({"ok": False, "error": "enter a name"}), 400
    n = faces_ops.name_cluster(conn, cluster_id, name)
    activity.log(conn, "face_name_cluster", detail=f"cluster {cluster_id} -> {name} ({n} faces)")
    return jsonify({"ok": True, "faces_named": n})


@app.route("/faces/cluster/<int:cluster_id>/ignore", methods=["POST"])
def faces_cluster_ignore(cluster_id):
    conn = get_db()
    n = faces_ops.ignore_cluster(conn, cluster_id)
    activity.log(conn, "face_ignore_cluster", detail=f"cluster {cluster_id} ({n} faces)")
    return jsonify({"ok": True, "faces_ignored": n})


@app.route("/faces/singletons/ignore_all", methods=["POST"])
def faces_ignore_singletons():
    conn = get_db()
    cur = conn.execute(
        "UPDATE faces SET ignored=1 WHERE id IN ("
        "  SELECT id FROM faces WHERE source='detected' AND person_name IS NULL AND ignored=0 "
        "  AND cluster_id IN ("
        "    SELECT cluster_id FROM faces WHERE source='detected' AND person_name IS NULL AND ignored=0 "
        "    AND cluster_id IS NOT NULL GROUP BY cluster_id HAVING COUNT(*) = 1"
        "  )"
        ")"
    )
    conn.commit()
    activity.log(conn, "face_ignore_singletons", detail=f"{cur.rowcount} faces")
    return jsonify({"ok": True, "ignored": cur.rowcount})


@app.route("/files/<int:file_id>/face_names")
def file_face_names(file_id):
    conn = get_db()
    rows = conn.execute(
        "SELECT DISTINCT person_name FROM faces WHERE file_id=? AND person_name IS NOT NULL AND ignored=0 "
        "ORDER BY person_name",
        (file_id,),
    ).fetchall()
    # Piggybacks the file's size onto this same lookup (rather than a
    # second endpoint/round-trip) since the lightbox already fetches this
    # once per photo shown -- displayed alongside the filename.
    #
    # size_bytes is the ORIGINAL file's size, recorded at import time --
    # for a converted video that's the source .avi/.mov, not the (usually
    # much smaller) .mp4 actually being streamed by the player, so showing
    # it next to the filename is misleading. Stat whatever primary_path()
    # actually serves instead.
    #
    # Also the authoritative source for the filename/album shown in the
    # lightbox's top bar -- fetched here rather than trusting a `names`
    # array the caller may or may not have passed to Lightbox.open() (the
    # Faces page's "view full photo" button didn't, leaving the bar blank).
    file_row = conn.execute(
        "SELECT f.current_path, f.conversion_output_path, f.size_bytes, f.renamed_filename, "
        "f.gps_lat, f.gps_lon, f.capture_datetime, e.label AS album "
        "FROM files f LEFT JOIN events e ON e.id = f.event_id WHERE f.id=?",
        (file_id,),
    ).fetchone()
    size = None
    if file_row:
        served_path = primary_path(file_row)
        try:
            size_bytes = Path(served_path).stat().st_size if served_path else file_row["size_bytes"]
        except OSError:
            size_bytes = file_row["size_bytes"]
        size = human_size(size_bytes) if size_bytes else None
    # For the lightbox's little location map. 0,0 is what some cameras
    # write when they had no fix, not a real spot in the Gulf of Guinea.
    gps = None
    if file_row and file_row["gps_lat"] is not None and file_row["gps_lon"] is not None \
            and (file_row["gps_lat"], file_row["gps_lon"]) != (0, 0):
        gps = {"lat": file_row["gps_lat"], "lon": file_row["gps_lon"]}
    return jsonify({
        "gps": gps,
        "names": [r["person_name"] for r in rows],
        "size": size,
        "filename": file_row["renamed_filename"] if file_row else None,
        "album": file_row["album"] if file_row else None,
        # When it was taken -- the date the album sorts by, which can differ
        # from the timestamp baked into the filename after a date fix.
        "taken": _format_taken(file_row["capture_datetime"]) if file_row else None,
    })


def _format_taken(value):
    try:
        t = dt.datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return f"{t:%a %b} {t.day}, {t.year} {t.hour % 12 or 12}:{t:%M %p}"


@app.route("/faces/merge", methods=["POST"])
def faces_merge():
    conn = get_db()
    body = request.get_json(force=True)
    cluster_ids = [int(c) for c in body.get("cluster_ids", [])]
    person_names = body.get("person_names", [])
    target_name = (body.get("target_name") or "").strip() or None
    result = faces_ops.merge_identities(conn, cluster_ids, person_names, target_name)
    activity.log(conn, "face_merge", detail=f"clusters={cluster_ids} people={person_names} -> {target_name}")
    return jsonify({"ok": True, **result})


@app.route("/face_thumb/<int:face_id>")
def face_thumb(face_id):
    conn = get_db()
    row = conn.execute(
        "SELECT fc.region_x, fc.region_y, fc.region_w, fc.region_h, fc.file_id, f.current_path, "
        "f.conversion_output_path, f.media_type, f.duration_seconds, f.status "
        "FROM faces fc JOIN files f ON f.id = fc.file_id WHERE fc.id=?",
        (face_id,),
    ).fetchone()
    if not row or not row["current_path"] or row["status"] in ("trashed", "purged"):
        abort(404)
    source = row["current_path"]
    if row["media_type"] == "video":
        # Crop from the video's poster frame (a Live clip's face box is the
        # one copied from its photo, which has the same framing).
        poster = thumbnails.ensure_video_thumbnail(row["file_id"], primary_path(row), row["duration_seconds"])
        if not poster:
            abort(404)
        source = str(poster)
    thumb = thumbnails.ensure_face_thumbnail(
        face_id, source, row["region_x"], row["region_y"], row["region_w"], row["region_h"]
    )
    if not thumb:
        abort(404)
    return send_file(thumb, mimetype="image/jpeg")


# ------------------------------------------------------------------ trash
@app.route("/trash")
def trash_view():
    conn = get_db()
    rows = conn.execute("SELECT * FROM files WHERE status='trashed' ORDER BY updated_at DESC LIMIT 500").fetchall()
    return render_template("trash.html", rows=rows)


@app.route("/trash/<int:file_id>/restore", methods=["POST"])
def trash_restore(file_id):
    conn = get_db()
    trash_ops.restore_file(conn, file_id)
    activity.log(conn, "restore", file_id)
    return jsonify({"ok": True})


@app.route("/trash/empty", methods=["POST"])
def trash_empty():
    denied = _admin_only("empty the trash (it deletes files for good)")
    if denied:
        return denied
    body = request.get_json(force=True)
    if not body.get("confirm"):
        return jsonify({"ok": False, "error": "confirm flag required"}), 400
    conn = get_db()
    rows = conn.execute("SELECT id FROM files WHERE status='trashed'").fetchall()
    for r in rows:
        trash_ops.purge_file_permanently(conn, r["id"])
    activity.log(conn, "empty_trash", detail=f"{len(rows)} files purged permanently")
    return jsonify({"ok": True, "purged": len(rows)})


# ------------------------------------------------------------ links/shares
@app.route("/photo/<int:file_id>")
def photo_permalink(file_id):
    """Stable link to one photo/video for logged-in family: opens its album
    with the viewer on it (the album page reads ?open=)."""
    conn = get_db()
    row = conn.execute("SELECT status, event_id FROM files WHERE id=?", (file_id,)).fetchone()
    if not row or row["status"] not in DONE_STATUSES:
        abort(404)
    if row["event_id"] is None:
        return redirect(url_for("full_file", file_id=file_id))
    return redirect(url_for("browse_event_detail", event_id=row["event_id"], open=file_id))


def _share_url(token: str) -> str:
    return request.host_url.rstrip("/") + url_for("share_view", token=token)


@app.route("/files/<int:file_id>/share", methods=["GET", "POST"])
def file_share(file_id):
    conn = get_db()
    if request.method == "GET":
        share = share_ops.active_share(conn, file_id)
        return jsonify({"ok": True, "shared": bool(share), "url": _share_url(share["token"]) if share else None,
                        "expires": share_ops.expires_label(share["expires_at"]) if share else None})
    row = conn.execute("SELECT status FROM files WHERE id=?", (file_id,)).fetchone()
    if not row or row["status"] not in DONE_STATUSES:
        return jsonify({"ok": False, "error": "file not found"}), 404
    expiry = (request.get_json(silent=True) or {}).get("expires") or share_ops.DEFAULT_EXPIRY
    if expiry not in share_ops.EXPIRY_CHOICES:
        return jsonify({"ok": False, "error": "unknown expiry choice"}), 400
    existing = share_ops.active_token(conn, file_id)
    token = share_ops.create_share(conn, file_id, (g.current_user or {}).get("username"), expiry)
    share = share_ops.active_share(conn, file_id)
    label = share_ops.expires_label(share["expires_at"])
    if not existing:
        activity.log(conn, "share_link", file_id, detail=f"no-login share link made, expires {label}")
    return jsonify({"ok": True, "shared": True, "url": _share_url(token), "expires": label})


@app.route("/files/<int:file_id>/unshare", methods=["POST"])
def file_unshare(file_id):
    conn = get_db()
    n = share_ops.revoke_file(conn, file_id)
    if n:
        activity.log(conn, "share_stop", file_id, detail="share link turned off")
    return jsonify({"ok": True, "revoked": n})


@app.route("/shares")
def shares_view():
    conn = get_db()
    share_ops.prune_clean_copies(conn)
    return render_template("shares.html", rows=share_ops.list_active(conn), host=request.host_url.rstrip("/"),
                           expires_label=share_ops.expires_label)


@app.route("/shares/<token>/stop", methods=["POST"])
def share_stop(token):
    conn = get_db()
    fid = share_ops.revoke_token(conn, token)
    if fid:
        activity.log(conn, "share_stop", fid, detail="share link turned off")
    return jsonify({"ok": True, "revoked": int(fid is not None)})


# Public (no login): auth._guard lets exactly these three endpoints through.
_SHARE_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{ title }}</title>
<meta property="og:title" content="{{ title }}">
<meta property="og:image" content="{{ thumb }}">
<style>
  :root { color-scheme: dark; }
  body { margin:0; background:#111; color:#ddd; font:15px system-ui, sans-serif;
         min-height:100vh; display:flex; flex-direction:column; align-items:center; justify-content:center; }
  img, video { max-width:100vw; max-height:88vh; display:block; }
  p { margin:10px 16px; text-align:center; }
  a { color:#9cc3ff; }
</style></head><body>
{% if is_video %}<video src="{{ file_url }}" controls playsinline></video>
{% else %}<img src="{{ file_url }}" alt="{{ title }}">{% endif %}
<p>{{ title }} &middot; <a href="{{ file_url }}?download=1">Download</a></p>
</body></html>"""


@app.route("/s/<token>")
def share_view(token):
    conn = get_db()
    row = share_ops.resolve(conn, token)
    if not row:
        abort(404)
    conn.execute("UPDATE shares SET views=views+1 WHERE token=?", (token,))
    conn.commit()
    taken = (row["capture_datetime"] or "")[:10]
    return render_template_string(
        _SHARE_PAGE, title=f"Photo {taken}".strip() if row["media_type"] == "photo" else f"Video {taken}".strip(),
        is_video=row["media_type"] == "video",
        file_url=url_for("share_file", token=token), thumb=url_for("share_thumb", token=token, _external=True),
    )


@app.route("/s/<token>/file")
def share_file(token):
    row = share_ops.resolve(get_db(), token)
    if not row:
        abort(404)
    path = primary_path(row)
    if not path or not Path(path).exists():
        abort(404)
    # Never the original: it carries GPS (home addresses), face-tag names
    # and camera details. If a clean copy can't be made, serve nothing.
    clean = share_ops.clean_copy(row["id"], path, row["media_type"])
    if not clean:
        abort(503)
    download = request.args.get("download") == "1"
    return send_file(clean, as_attachment=download,
                     download_name=(row["renamed_filename"] or Path(path).name) if download else None)


@app.route("/s/<token>/thumb")
def share_thumb(token):
    row = share_ops.resolve(get_db(), token)
    if not row:
        abort(404)
    path = primary_path(row)
    if not path or not Path(path).exists():
        abort(404)
    if row["media_type"] == "photo":
        thumb = thumbnails.ensure_photo_thumbnail(row["id"], path)
    else:
        thumb = thumbnails.ensure_video_thumbnail(row["id"], path, row["duration_seconds"])
    if not thumb:
        abort(404)
    return send_file(thumb, mimetype="image/jpeg")


# ---------------------------------------------------------------- activity
@app.route("/settings", methods=["GET", "POST"])
def settings_view():
    """Admin choices for how NEW files get converted, sorted and named (pipeline/common/settings.py).
    Everyone can see them; only admins can change them. Each change is logged on the Activity page."""
    conn = get_db()
    message, errors = None, []
    if request.method == "POST":
        if not (g.get("current_user") and g.current_user.get("is_admin")):
            abort(403)
        user = g.current_user.get("display_name") if g.get("current_user") else None
        wanted = {}
        for d in settings_mod.DEFINITIONS:
            key = d["key"]
            if request.form.get("reset") == key:
                raw = d["default"]
            elif d["type"] == "bool":
                raw = request.form.get(key) == "on"   # an unticked checkbox isn't sent at all
            elif key in request.form:
                raw = request.form.get(key)
            else:
                continue
            try:
                wanted[key] = settings_mod.validate(key, raw)
            except ValueError as e:
                errors.append(str(e))
        changed = []
        if not errors:   # all or nothing: one bad field saves none of them
            for key, new in wanted.items():
                if new != settings_mod.get(conn, key):
                    label = settings_mod.BY_KEY[key]["label"]
                    old, new = settings_mod.set_value(conn, key, new, user)
                    changed.append(label)
                    activity.log(conn, "settings_change", None,
                                 detail=f"{label}: {settings_mod.display(key, old)} -> {settings_mod.display(key, new)}")
            message = ("Saved: " + ", ".join(changed)) if changed else "Nothing changed."
    return _render_settings(conn, message=message, errors=errors)


def _is_admin():
    return bool(g.get("current_user") and g.current_user.get("is_admin"))


def _render_settings(conn, message=None, errors=(), alert_message=None, alert_errors=(), location_extra=None):
    values = settings_mod.all_values(conn)
    groups = {}
    for d in settings_mod.DEFINITIONS:
        groups.setdefault(d["group"], []).append(d)
    alert_view = None
    if _is_admin():   # mail addresses and server settings are for admins only
        cfg = alerts.load()
        alert_view = {"cfg": {k: v for k, v in cfg.items() if k != "SMTP_PASSWORD"},
                      "has_password": bool(cfg.get("SMTP_PASSWORD")),
                      "enabled": alerts.enabled(cfg), "not_ready": alerts.problems(cfg),
                      "fields": alerts.FIELDS, "checks": checksum_status(), "summary": _checksum_summary()}
    return render_template("settings.html", groups=groups, values=values, message=message, errors=errors,
                           display=settings_mod.display, can_edit=_is_admin(),
                           alert=alert_view, alert_message=alert_message, alert_errors=alert_errors,
                           location=_location_view() if _is_admin() else None, **(location_extra or {}))


# ---------------------------------------------------------------- data location
LOCATION_TOOL = PROJECT_ROOT / "tools" / "library_location.py"
LOCATION_LOG = PROJECT_ROOT / "library-move.log"   # outside the library, which is what moves (git-ignored)
MOVE_UNIT = "momentwave-move"


def _under_systemd() -> bool:
    """The Move button needs the app to run as its systemd unit (MOMENTWAVE_SERVICE) so the mover can stop and
    restart it; a copy started by hand can't restart itself."""
    return bool(config.WEBAPP_SERVICE and os.environ.get("INVOCATION_ID"))


def _move_running() -> bool:
    r = subprocess.run(["systemctl", "--user", "is-active", "--quiet", MOVE_UNIT], check=False)
    return r.returncode == 0


def _location_view():
    """Where the data lives (settings.env via config.py), free space, and how the last move went."""
    folders = []
    for key, label, path in (("MOMENTWAVE_LIBRARY", "Library (photos, videos, database, thumbnails, Trash)", config.ORG_ROOT),
                             ("MOMENTWAVE_SOURCE_PICS", "Import folder for photos", config.SOURCE_PICS),
                             ("MOMENTWAVE_SOURCE_VIDEOS", "Import folder for videos", config.SOURCE_VIDEOS)):
        free = None
        try:
            free = shutil.disk_usage(path).free
        except OSError:
            pass
        folders.append({"key": key, "label": label, "path": str(path), "exists": path.is_dir(),
                        "free_gb": round(free / 1e9) if free is not None else None})
    parent = os.path.commonpath([f["path"] for f in folders])
    last_log = None
    if LOCATION_LOG.exists():
        last_log = "\n".join(LOCATION_LOG.read_text(errors="replace").splitlines()[-12:])
    return {"folders": folders, "parent": parent, "settings_file": str(config.SETTINGS_FILE),
            "can_move": _under_systemd(), "moving": _move_running(), "last_log": last_log}


@app.route("/settings/location", methods=["POST"])
def settings_location():
    """Check, or start, moving the library's data to another folder. Admin only.
    The move runs tools/library_location.py in its own systemd unit, because it stops this app,
    moves the folders, rewrites every stored path, updates settings.env and starts the app again."""
    if not _is_admin():
        abort(403)
    conn = get_db()
    raw = (request.form.get("new_folder") or "").strip()
    errors = []
    if not raw:
        errors.append("Type the folder to move the library into.")
    elif any(c in raw for c in "\r\n\0"):
        errors.append("The folder name can't contain line breaks.")
    elif not (raw.startswith("/") or raw.startswith("~")):
        errors.append("Use a full path, starting with / or ~ (for example /mnt/photos/momentwave).")
    if errors:
        return _render_settings(conn, location_extra={"location_errors": errors, "location_folder": raw})
    folder = str(Path(raw).expanduser())
    if _move_running():
        return _render_settings(conn, location_extra={"location_errors": ["A move is already running."],
                                                      "location_folder": raw})
    plan = subprocess.run([sys.executable, str(LOCATION_TOOL), "move", folder], cwd=str(PROJECT_ROOT),
                          capture_output=True, text=True, timeout=600)
    extra = {"location_folder": raw, "location_plan": (plan.stdout + plan.stderr).strip()}
    if plan.returncode != 0:
        extra["location_errors"] = ["This folder can't be used; see the details below."]
        return _render_settings(conn, location_extra=extra)
    if request.form.get("action") != "move":
        extra["location_checked"] = True
        return _render_settings(conn, location_extra=extra)
    if request.form.get("confirm") != "on":
        extra["location_checked"] = True
        extra["location_errors"] = ["Tick the box to confirm the web app may be stopped during the move."]
        return _render_settings(conn, location_extra=extra)
    if not _under_systemd():
        extra["location_errors"] = ["Moving from here needs the web app to run as a systemd user service named in "
                                    "MOMENTWAVE_SERVICE. Use the command line instead (MIGRATING.md)."]
        return _render_settings(conn, location_extra=extra)
    user = g.current_user.get("display_name") or g.current_user.get("username") or "admin"
    LOCATION_LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(LOCATION_LOG, "a") as fh:
        fh.write(f"\n==== {dt.datetime.now():%Y-%m-%d %H:%M:%S} move to {folder} requested by {user} ====\n")
    # Its own transient unit: stopping the web app's own service must not take the mover down with it.
    subprocess.run(["systemd-run", "--user", f"--unit={MOVE_UNIT}", "--collect",
                    f"--working-directory={PROJECT_ROOT}",
                    f"--property=StandardOutput=append:{LOCATION_LOG}", f"--property=StandardError=append:{LOCATION_LOG}",
                    sys.executable, str(LOCATION_TOOL), "move", folder, "--apply", "--restart-service", "--by", user],
                   check=True, capture_output=True, text=True)
    activity.log(conn, "settings_change", None, detail=f"Data location: move to {folder} started")
    extra["location_message"] = ("Move started. The web app stops now and comes back when the move is done "
                                 "(seconds on the same disk; on another disk, as long as the copy takes). "
                                 "Reload this page in a minute.")
    return _render_settings(conn, location_extra=extra)




def _checksum_summary():
    """Files on record and the last run's numbers, for the Settings page."""
    if not CHECKSUM_DB.exists():
        return None
    try:
        ck = sqlite3.connect(f"file:{CHECKSUM_DB}?mode=ro", uri=True, timeout=2)
        files, = ck.execute("SELECT count(*) FROM checksums").fetchone()
        last = ck.execute("SELECT finished, summary FROM runs ORDER BY id DESC LIMIT 1").fetchone()
        ck.close()
    except sqlite3.Error:
        return None
    return {"files": files, "last_run": last[0] if last else None,
            "last": json.loads(last[1]) if last else {}}


_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@app.route("/settings/alerts", methods=["POST"])
def settings_alerts():
    """Save the email-alert settings (pipeline/common/alerts.py -> config.ALERTS_ENV). Admin only.
    A blank password field keeps the saved one; the saved one is never sent to the browser.
    The "Save and send test email" button posts here with test=1."""
    if not _is_admin():
        abort(403)
    conn = get_db()
    f = request.form
    cfg = alerts.load()
    new = dict(cfg)
    new["ALERTS_ENABLED"] = "1" if f.get("ALERTS_ENABLED") == "on" else "0"
    for key in ("SMTP_HOST", "SMTP_PORT", "SMTP_USER", "ALERT_TO", "ALERT_FROM"):
        new[key] = (f.get(key) or "").strip()
    if f.get("SMTP_PASSWORD"):
        new["SMTP_PASSWORD"] = f.get("SMTP_PASSWORD").strip()
    elif f.get("clear_password") == "on":
        new["SMTP_PASSWORD"] = ""
    errors = []
    if any(c in v for v in new.values() for c in "\r\n"):
        errors.append("Settings can't contain line breaks.")
    if not new["SMTP_PORT"].isdigit() or not 1 <= int(new["SMTP_PORT"]) <= 65535:
        errors.append("Port must be a number from 1 to 65535.")
    for key, label in (("SMTP_USER", "Sign-in"), ("ALERT_TO", "Send alerts to"), ("ALERT_FROM", "From address")):
        if new[key] and not _EMAIL_RE.match(new[key]):
            errors.append(f"{label} doesn't look like an email address.")
    if errors:
        return _render_settings(conn, alert_errors=errors)
    changed = [label for key, label, _ in alerts.FIELDS if new.get(key, "") != cfg.get(key, "")]
    if changed:
        alerts.save(new)
        # Field names only: never the password, and no addresses in the activity log either.
        activity.log(conn, "settings_change", None, detail="Email alerts: changed " + ", ".join(changed))
    message = ("Saved: " + ", ".join(changed) + ".") if changed else "Nothing changed."
    if f.get("test") == "1":
        try:
            alerts.send("Momentwave: test alert",
                        "Test email from the web app's Settings page. Alerts will arrive like this.", new)
            message += f" Test email sent to {new['ALERT_TO']}."
        except Exception as e:
            return _render_settings(conn, alert_message=message, alert_errors=[f"Test email failed: {e}"])
    return _render_settings(conn, alert_message=message)


@app.route("/activity")
def activity_view():
    conn = get_db()
    page = _page_arg()
    per_page = 100
    rows = conn.execute(
        "SELECT a.*, f.media_type, f.renamed_filename FROM activity_log a "
        "LEFT JOIN files f ON f.id = a.file_id "
        "ORDER BY a.id DESC LIMIT ? OFFSET ?",
        (per_page + 1, (page - 1) * per_page),
    ).fetchall()
    has_more = len(rows) > per_page
    rows = rows[:per_page]
    return render_template("activity.html", rows=rows, page=page, has_more=has_more)


def lan_url(port: int) -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
    except OSError:
        ip = "127.0.0.1"
    return f"http://{ip}:{port}"


class _QuietAccessLog(logging.Filter):
    """Drop the dev server's per-request line for successful requests (2xx/3xx).

    Thumbnails and the dashboard's status poll produce thousands of these an
    hour, which buried everything else in the log. 4xx/5xx requests and
    everything else (tracebacks, startup lines) still get logged."""
    def filter(self, record):
        if record.name != "werkzeug" or not isinstance(record.args, tuple) or len(record.args) < 2:
            return True
        try:
            return int(getattr(record.args[1], "value", record.args[1])) >= 400
        except (TypeError, ValueError):
            return True


def setup_logging():
    """Log to config.WEBAPP_LOG (rotated at 5 MB, 3 old copies, 20 MB max) and
    to the console. force=True replaces any handler a library set up on
    import, which otherwise writes every line twice."""
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
    handlers = [logging.StreamHandler()]
    try:
        config.WEBAPP_LOG.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(RotatingFileHandler(config.WEBAPP_LOG, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"))
    except OSError as e:
        print(f"Not writing a log file ({config.WEBAPP_LOG}: {e})", file=sys.stderr)
    for h in handlers:
        h.setFormatter(fmt)
        h.addFilter(_QuietAccessLog())
    logging.basicConfig(level=logging.INFO, handlers=handlers, force=True)


if __name__ == "__main__":
    setup_logging()
    db.init_db()
    print(f"Momentwave running at http://{config.WEBAPP_HOST}:{config.WEBAPP_PORT}"
          + (f" (on this network: {lan_url(config.WEBAPP_PORT)})" if config.WEBAPP_HOST == "0.0.0.0" else ""))
    # threaded=True matters here specifically: naming a cluster (or
    # anything else that calls write_back_regions per file) runs exiftool
    # once per affected photo, synchronously, inside the request -- for a
    # cluster with hundreds of faces that can take a while. Without
    # threading, Flask's dev server handles one request at a time, so that
    # single slow request freezes the *entire app* for every other tab/
    # device until it finishes, which looks exactly like "nothing happened."
    app.run(host=config.WEBAPP_HOST, port=config.WEBAPP_PORT, debug=False, threaded=True)
