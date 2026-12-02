"""Choose where the library's data lives, move it, and carry it to a new computer.

The data is three folders, set in settings.env (MOMENTWAVE_LIBRARY, MOMENTWAVE_SOURCE_PICS, MOMENTWAVE_SOURCE_VIDEOS).
The databases store full paths, so changing settings.env alone is not enough -- these commands update the paths
too. Every command that changes something is a dry run unless --apply is given. Walk-through: MIGRATING.md.

  python3 tools/library_location.py show
      Where everything is now, sizes, free space, and whether the database agrees.
  python3 tools/library_location.py check [--all]
      Is this computer ready: every file the database lists is on disk (a sample, or --all),
      ffmpeg/exiftool/Python packages installed, service, weekly file check, email settings.
  python3 tools/library_location.py move NEW_FOLDER [--apply] [--restart-service]
      Move the three folders into NEW_FOLDER (keeping their folder names), rewrite the paths in the
      databases and update settings.env. Same disk: an instant rename. Another disk: copy, verify,
      rewrite; the old copy is left for you to delete. Stop the web app first, or pass
      --restart-service to have the MOMENTWAVE_SERVICE unit stopped and started around the move.
  python3 tools/library_location.py rewrite OLD_PREFIX NEW_PREFIX [--apply]
      Only rewrite paths (databases + settings.env). For after you copied the data yourself,
      e.g. onto a new computer:  rewrite /mnt/old-disk/momentwave /mnt/photos/momentwave
  python3 tools/library_location.py save-setup [--include-password]
      Copy this computer's settings (settings.env, service unit, cron lines, package versions, and with
      --include-password the email alert login) into <library>/_setup/ so they travel with the data.
  python3 tools/library_location.py restore-setup [--apply]
      On the new computer: put those settings back, with paths adjusted to where the code is now.
"""
import argparse
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CODE_DIR))
import config  # noqa: E402

# internal name -> settings.env key
KEYS = {"LIBRARY": "MOMENTWAVE_LIBRARY", "SOURCE_PICS": "MOMENTWAVE_SOURCE_PICS", "SOURCE_VIDEOS": "MOMENTWAVE_SOURCE_VIDEOS"}
# other path settings that follow the library when they point inside it
FOLLOW_KEYS = ("MOMENTWAVE_DB", "MOMENTWAVE_CHECKSUM_DB", "MOMENTWAVE_LOG")
PATH_COLUMNS = ("original_path", "current_path", "conversion_output_path", "pre_trash_path",
                "pre_trash_conversion_path", "planned_path")
UNIT_DIR = Path.home() / ".config" / "systemd" / "user"
CRON_MARK = "tools/checksums.py"
CHECK_LOCK = "/tmp/momentwave-checksums.lock"
TOOLS = ("ffmpeg", "ffprobe", "exiftool", "sqlite3", "rsync")
PY_CORE = ("flask", "PIL", "numpy", "imagehash", "reverse_geocoder")
PY_OPTIONAL = ("torch", "open_clip", "insightface", "onnxruntime", "cv2")


def current() -> dict:
    return {"LIBRARY": config.ORG_ROOT, "SOURCE_PICS": config.SOURCE_PICS, "SOURCE_VIDEOS": config.SOURCE_VIDEOS}


def service_unit() -> Path | None:
    return UNIT_DIR / config.WEBAPP_SERVICE if config.WEBAPP_SERVICE else None


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}"
        n /= 1024


def du(path: Path) -> int:
    r = subprocess.run(["du", "-sb", str(path)], capture_output=True, text=True)
    return int(r.stdout.split()[0]) if r.returncode == 0 and r.stdout else 0


def count_tree(path: Path):
    files = size = 0
    for d, _, names in os.walk(path):
        for n in names:
            try:
                st = os.lstat(os.path.join(d, n))
            except OSError:
                continue
            files += 1
            size += st.st_size
    return files, size


def web_app_running() -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", config.WEBAPP_PORT)) == 0


def under(path, old: str) -> bool:
    s, o = str(path), old.rstrip("/")
    return s == o or s.startswith(o + "/")


def moved_path(path, old: str, new: str) -> Path:
    s, o = str(path), old.rstrip("/")
    return Path(new.rstrip("/") + s[len(o):]) if under(s, o) else Path(s)


# ---------- settings.env ----------

def read_settings_file() -> dict:
    out = {}
    if config.SETTINGS_FILE.exists():
        for line in config.SETTINGS_FILE.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def env_overrides() -> list:
    """Path keys whose value comes from a real environment variable, not settings.env (those win over the file)."""
    file = read_settings_file()
    return [k for k in list(KEYS.values()) + list(FOLLOW_KEYS)
            if k in os.environ and file.get(k) != os.environ[k]]


def update_settings_file(changes: dict) -> None:
    """Set KEY=value for each change, editing the matching lines in place and keeping every other line."""
    lines = config.SETTINGS_FILE.read_text().splitlines() if config.SETTINGS_FILE.exists() else []
    done = set()
    for i, line in enumerate(lines):
        key = line.split("=", 1)[0].strip() if "=" in line and not line.lstrip().startswith("#") else None
        if key in changes:
            lines[i] = f"{key}={changes[key]}"
            done.add(key)
    lines += [f"{k}={v}" for k, v in changes.items() if k not in done]
    config.SETTINGS_FILE.write_text("\n".join(lines) + "\n")


def setting_changes(old: str, new: str) -> dict:
    """settings.env edits for moving everything under OLD to NEW (only keys whose value is under OLD)."""
    file = read_settings_file()
    values = {KEYS[k]: str(v) for k, v in current().items()}
    for k in FOLLOW_KEYS:
        if k in file:
            values[k] = file[k]
    return {k: str(moved_path(v, old, new)) for k, v in values.items() if under(v, old)}


def backup(db_path: Path, tag: str) -> Path | None:
    if not db_path.exists():
        return None
    dest = db_path.with_name(f"{db_path.name}.bak-{datetime.now():%Y%m%d-%H%M%S}-{tag}")
    subprocess.run(["sqlite3", str(db_path), f".backup '{dest}'"], check=True)
    return dest


# ---------- path rewriting ----------

def _prefix_sql(table: str, col: str) -> str:
    # substr() instead of LIKE: "_" in folder names is a LIKE wildcard.
    return f"UPDATE {table} SET {col} = ? || substr({col}, ?) WHERE substr({col}, 1, ?) = ?"


def count_prefix(db_path: Path, old: str) -> dict:
    o = old.rstrip("/") + "/"
    out = {}
    with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as c:
        for col in PATH_COLUMNS:
            out[f"files.{col}"] = c.execute(f"SELECT count(*) FROM files WHERE substr({col},1,?)=?", (len(o), o)).fetchone()[0]
        out["activity_log.detail"] = c.execute("SELECT count(*) FROM activity_log WHERE instr(detail, ?) > 0", (o,)).fetchone()[0]
    return out


def rewrite_db(db_path: Path, old: str, new: str) -> dict:
    o, n = old.rstrip("/") + "/", new.rstrip("/") + "/"
    done = {}
    c = sqlite3.connect(db_path, timeout=60)
    try:
        with c:
            for col in PATH_COLUMNS:
                done[f"files.{col}"] = c.execute(_prefix_sql("files", col), (n, len(o) + 1, len(o), o)).rowcount
            done["activity_log.detail"] = c.execute(
                "UPDATE activity_log SET detail = replace(detail, ?, ?) WHERE instr(detail, ?) > 0", (o, n, o)).rowcount
    finally:
        c.close()
    return done


def rewrite_checksums(db_path: Path, old: str, new: str) -> int:
    if not db_path.exists():
        return 0
    o, n = old.rstrip("/") + "/", new.rstrip("/") + "/"
    c = sqlite3.connect(db_path, timeout=60)
    try:
        with c:
            k = c.execute(_prefix_sql("checksums", "path"), (n, len(o) + 1, len(o), o)).rowcount
            k += c.execute(_prefix_sql("problems", "path"), (n, len(o) + 1, len(o), o)).rowcount
    finally:
        c.close()
    return k


def busy_reason() -> str | None:
    """Why a move can't start now (import pipeline or file check running), or None."""
    if Path(CHECK_LOCK).exists():
        if subprocess.run(["flock", "-n", CHECK_LOCK, "true"]).returncode != 0:
            return "The file check is running; try again when it finishes."
    if config.DB_PATH.exists():
        with sqlite3.connect(f"file:{config.DB_PATH}?mode=ro", uri=True) as c:
            try:
                rows = c.execute("SELECT stage_name FROM pipeline_state WHERE status='in_progress'").fetchall()
            except sqlite3.Error:
                rows = []
        if rows:
            return "The import pipeline is running (" + ", ".join(r[0] for r in rows) + "); try again when it finishes."
    return None


# ---------- commands ----------

def cmd_show(_args) -> None:
    print(f"Settings file: {config.SETTINGS_FILE}" + ("" if config.SETTINGS_FILE.exists() else "  (missing: built-in defaults)"))
    for k, p in current().items():
        state = "ok" if p.is_dir() else "MISSING"
        print(f"  {KEYS[k]:24s} {p}   [{state}, {human(du(p)) if p.is_dir() else '-'}]")
        if p.is_dir():
            fs = shutil.disk_usage(p)
            print(f"  {'':24s} disk: {human(fs.free)} free of {human(fs.total)}")
    print(f"  database: {config.DB_PATH}\n  checksums: {config.CHECKSUM_DB}")
    for k in env_overrides():
        print(f"  note: {k} is set as an environment variable, which wins over settings.env")
    if not config.DB_PATH.exists():
        print("Database not found.")
        return
    roots = [str(p).rstrip("/") + "/" for p in current().values()]
    with sqlite3.connect(f"file:{config.DB_PATH}?mode=ro", uri=True) as c:
        live = c.execute("SELECT count(*) FROM files WHERE current_path IS NOT NULL AND status NOT IN ('purged','source_missing')").fetchone()[0]
        outside = c.execute("SELECT count(*), min(current_path) FROM files WHERE current_path IS NOT NULL "
                            "AND status NOT IN ('purged','source_missing') "
                            + " ".join(f"AND substr(current_path,1,{len(r)}) != ?" for r in roots), roots).fetchone()
    print(f"Database: {live:,} files with a current path; {outside[0]:,} outside the folders above"
          + (f" (e.g. {outside[1]})" if outside[0] else ""))


def cmd_check(args) -> None:
    problems = 0
    print("== Data")
    for k, p in current().items():
        ok = p.is_dir()
        problems += not ok
        print(f"  {'ok ' if ok else 'BAD'} {KEYS[k]} {p}")
    if config.DB_PATH.exists():
        with sqlite3.connect(f"file:{config.DB_PATH}?mode=ro", uri=True) as c:
            q = "SELECT current_path FROM files WHERE status='moved' AND current_path IS NOT NULL"
            rows = [r[0] for r in c.execute(q if args.all else q + " ORDER BY random() LIMIT 2000")]
        missing = [p for p in rows if not os.path.exists(p)]
        problems += bool(missing)
        print(f"  {'ok ' if not missing else 'BAD'} {len(rows) - len(missing):,} of {len(rows):,} "
              f"{'library files' if args.all else 'randomly sampled library files'} found on disk")
        for p in missing[:5]:
            print(f"      missing: {p}")
        if missing:
            print("      If the data was copied from another computer, run `rewrite OLD NEW` first.")
    else:
        problems += 1
        print(f"  BAD database not found: {config.DB_PATH}")
    print("== Programs")
    for t in TOOLS:
        ok = shutil.which(t) is not None
        problems += not ok
        print(f"  {'ok ' if ok else 'BAD'} {t}")
    print("== Python packages")
    for m in PY_CORE + PY_OPTIONAL:
        try:
            __import__(m)
            ok = True
        except Exception:
            ok = False
        if m in PY_CORE:
            problems += not ok
        print(f"  {'ok ' if ok else ('BAD' if m in PY_CORE else '-- ')} {m}" + ("" if ok or m in PY_CORE else "  (optional: faces/search/classify)"))
    print("== This computer's setup")
    unit = service_unit()
    svc = bool(unit and unit.exists() and str(CODE_DIR) in unit.read_text())
    print(f"  {'ok ' if svc else '-- '} web app service " + (str(unit) if unit else "(MOMENTWAVE_SERVICE not set)"))
    cron = subprocess.run(["crontab", "-l"], capture_output=True, text=True).stdout
    print(f"  {'ok ' if CRON_MARK in cron and str(CODE_DIR) in cron else '-- '} weekly file check in crontab")
    print(f"  {'ok ' if config.ALERTS_ENV.exists() else '-- '} email alert settings {config.ALERTS_ENV}")
    print(f"\n{'All required checks passed.' if not problems else f'{problems} required check(s) failed.'}")
    sys.exit(1 if problems else 0)


def cmd_move(args) -> None:
    cur = current()
    dest_parent = Path(args.new_folder).expanduser().resolve()
    plan = {k: dest_parent / p.name for k, p in cur.items()}
    print("Move plan:")
    for k in KEYS:
        print(f"  {KEYS[k]:24s} {cur[k]}  ->  {plan[k]}")
    for k in KEYS:
        if not cur[k].is_dir():
            sys.exit(f"{cur[k]} does not exist; nothing to move ({KEYS[k]}).")
        if plan[k].exists():
            sys.exit(f"{plan[k]} already exists; pick an empty or new folder.")
        if str(dest_parent).startswith(str(cur[k]) + "/") or dest_parent == cur[k]:
            sys.exit(f"The new folder can't be inside {cur[k]}.")
    if len({p.name for p in cur.values()}) < len(cur):
        sys.exit("Two of the folders have the same name; move them by hand and use `rewrite`.")
    env = env_overrides()
    if env:
        sys.exit("These are set as environment variables, which win over settings.env: " + ", ".join(env)
                 + ". Remove them (or move by hand and update them) first.")
    existing = dest_parent
    while not existing.exists():          # nearest existing folder: the dry run creates nothing
        existing = existing.parent
    same_disk = all(os.stat(cur[k]).st_dev == os.stat(existing).st_dev for k in KEYS)
    need = 0 if same_disk else sum(du(cur[k]) for k in KEYS)
    free = shutil.disk_usage(existing).free
    print("Same disk: folders are renamed, nothing is copied." if same_disk
          else f"Different disk: {human(need)} will be copied ({human(free)} free there).")
    if not same_disk and need > free * 0.98:
        sys.exit("Not enough free space at the destination.")
    print(f"Database paths to update (under the library alone): {sum(count_prefix(config.DB_PATH, str(cur['LIBRARY'])).values()):,}")
    if not args.apply:
        print("\nDry run. Stop the web app, then add --apply.")
        return
    busy = busy_reason()
    if busy:
        sys.exit(busy)
    if not args.restart_service:
        if web_app_running():
            sys.exit(f"The web app is running (port {config.WEBAPP_PORT}). Stop it first.")
        _apply_move(cur, plan, same_disk, dest_parent, args.by)
        print("\nNow start the web app again.")
        return
    if not config.WEBAPP_SERVICE:
        sys.exit("--restart-service needs MOMENTWAVE_SERVICE (the systemd user unit that runs the web app).")
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} stopping the web app", flush=True)
    subprocess.run(["systemctl", "--user", "stop", config.WEBAPP_SERVICE], check=False)
    for _ in range(60):
        if not web_app_running():
            break
        time.sleep(0.5)
    try:
        if web_app_running():
            sys.exit("The web app didn't stop (another copy may be running outside the service); nothing was moved.")
        _apply_move(cur, plan, same_disk, dest_parent, args.by)
    finally:
        print(f"{datetime.now():%Y-%m-%d %H:%M:%S} starting the web app", flush=True)
        subprocess.run(["systemctl", "--user", "start", config.WEBAPP_SERVICE], check=False)


def _apply_move(cur: dict, plan: dict, same_disk: bool, dest_parent: Path, by: str | None) -> None:
    dest_parent.mkdir(parents=True, exist_ok=True)
    for db_path in (config.DB_PATH, config.CHECKSUM_DB):
        b = backup(db_path, "before-move")
        if b:
            print("backup", b)
    changes = {}
    for k in KEYS:
        changes.update(setting_changes(str(cur[k]), str(plan[k])))
    moved = []
    try:
        for k in KEYS:
            src, dst = cur[k], plan[k]
            if same_disk:
                os.rename(src, dst)
            else:
                print(f"copying {src} -> {dst} ...", flush=True)
                subprocess.run(["rsync", "-aH", "--info=progress2", f"{src}/", f"{dst}/"], check=True)
                a, b = count_tree(src), count_tree(dst)
                if a != b:
                    raise RuntimeError(f"copy check failed for {KEYS[k]}: {a} files/bytes at source, {b} at destination")
                print(f"  verified {a[0]:,} files, {human(a[1])}")
            moved.append(k)
    except Exception as e:
        if same_disk:
            for k in reversed(moved):
                os.rename(plan[k], cur[k])
            sys.exit(f"Move failed and was undone: {e}")
        sys.exit(f"Copy failed: {e}\nNothing was rewritten; the library still runs from the old location. "
                 f"Delete the partial copy under {dest_parent} and try again.")

    db_path = config.DB_PATH
    ck_path = config.CHECKSUM_DB
    for k in KEYS:
        db_path = moved_path(db_path, str(cur[k]), str(plan[k]))
        ck_path = moved_path(ck_path, str(cur[k]), str(plan[k]))
    for k in KEYS:
        got = rewrite_db(db_path, str(cur[k]), str(plan[k]))
        print(f"rewrote {KEYS[k]}: " + ", ".join(f"{c}={n:,}" for c, n in got.items() if n))
        print(f"  checksum records: {rewrite_checksums(ck_path, str(cur[k]), str(plan[k])):,}")
    update_settings_file(changes)
    print(f"settings.env updated: {config.SETTINGS_FILE}")
    if not same_disk:
        print("\nThe old copy is still in place. Start the web app, look around, run\n"
              "  python3 tools/library_location.py check --all\n"
              "and only then delete the old folders:\n" + "\n".join(f"  {cur[k]}" for k in KEYS))
    try:   # show it on the Activity page, like every other settings change
        c = sqlite3.connect(db_path, timeout=30)
        with c:
            common = os.path.commonpath([str(p) for p in cur.values()])
            c.execute("INSERT INTO activity_log (action, file_id, detail, user_name) VALUES (?,?,?,?)",
                      ("settings_change", None, f"Data location: {common} -> {dest_parent}", by))
        c.close()
    except sqlite3.Error as e:
        print("(couldn't add the Activity entry:", e, ")")
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} MOVE DONE: library is now in {dest_parent}", flush=True)


def cmd_rewrite(args) -> None:
    old, new = args.old_prefix.rstrip("/"), str(Path(args.new_prefix).expanduser()).rstrip("/")
    changes = setting_changes(old, new)
    print("settings.env changes:")
    for k, v in changes.items():
        print(f"  {k}={v}")
    if not changes:
        print("  (none: no path setting starts with the old prefix)")
    env = env_overrides()
    if env:
        print("Note: set as environment variables, which win over settings.env; update them too: " + ", ".join(env))
    db_path = moved_path(config.DB_PATH, old, new)
    ck_path = moved_path(config.CHECKSUM_DB, old, new)
    if not db_path.exists():
        sys.exit(f"No database at {db_path}. Copy the data there first (or check the prefixes).")
    counts = count_prefix(db_path, old)
    print(f"Database {db_path}: {sum(counts.values()):,} path(s) start with {old}/")
    for c, n in counts.items():
        if n:
            print(f"  {c}: {n:,}")
    if not args.apply:
        print("\nDry run. Stop the web app, then add --apply.")
        return
    if web_app_running():
        sys.exit("The web app is running; stop it first.")
    for p in (db_path, ck_path):
        b = backup(p, "before-rewrite")
        if b:
            print("backup", b)
    got = rewrite_db(db_path, old, new)
    print("rewrote: " + ", ".join(f"{c}={n:,}" for c, n in got.items() if n))
    print(f"checksum records: {rewrite_checksums(ck_path, old, new):,}")
    update_settings_file(changes)
    print(f"settings.env updated: {config.SETTINGS_FILE}\nNext: python3 tools/library_location.py check")


def cmd_save_setup(args) -> None:
    dest = config.ORG_ROOT / "_setup"
    dest.mkdir(exist_ok=True)
    os.chmod(dest, 0o700)
    saved = []
    if config.SETTINGS_FILE.exists():
        shutil.copy2(config.SETTINGS_FILE, dest / "settings.env"); saved.append("settings.env")
    if config.ALERTS_ENV.exists() and args.include_password:
        shutil.copy2(config.ALERTS_ENV, dest / "alerts.env"); os.chmod(dest / "alerts.env", 0o600)
        saved.append("alerts.env (has the email password: delete it from _setup once restored)")
    elif config.ALERTS_ENV.exists():
        saved.append("NOT alerts.env (email password): re-enter it on the new computer's Settings page, "
                     "or rerun with --include-password")
    unit = service_unit()
    if unit and unit.exists():
        shutil.copy2(unit, dest / unit.name); saved.append(unit.name)
    cron = subprocess.run(["crontab", "-l"], capture_output=True, text=True).stdout
    lines = [l for l in cron.splitlines() if str(CODE_DIR) in l]
    (dest / "crontab.txt").write_text("\n".join(lines) + "\n"); saved.append(f"crontab.txt ({len(lines)} line(s))")
    pkgs = subprocess.run([sys.executable, "-m", "pip", "freeze"], capture_output=True, text=True).stdout
    (dest / "pip-freeze.txt").write_text(pkgs); saved.append("pip-freeze.txt (this Python's packages)")
    (dest / "python-version.txt").write_text(sys.version + "\n")
    (dest / "code_dir.txt").write_text(str(CODE_DIR) + "\n"); saved.append("code_dir.txt")
    (dest / "tools.txt").write_text("".join(f"{t}: {shutil.which(t)}\n" for t in TOOLS))
    (dest / "saved_at.txt").write_text(f"{datetime.now().isoformat(timespec='seconds')}\n")
    print(f"Saved to {dest}:")
    for s in saved:
        print("  " + s)


def cmd_restore_setup(args) -> None:
    src = config.ORG_ROOT / "_setup"
    if not src.is_dir():
        sys.exit(f"No {src}. Run `save-setup` on the old computer before copying, or set MOMENTWAVE_LIBRARY first.")
    old_code = (src / "code_dir.txt").read_text().strip() if (src / "code_dir.txt").exists() else None
    fix = (lambda s: s.replace(old_code, str(CODE_DIR))) if old_code else (lambda s: s)
    steps = []
    if (src / "alerts.env").exists() and not config.ALERTS_ENV.exists():
        steps.append(("copy email alert settings", lambda: (config.ALERTS_ENV.parent.mkdir(parents=True, exist_ok=True),
                                                            shutil.copy2(src / "alerts.env", config.ALERTS_ENV),
                                                            os.chmod(config.ALERTS_ENV, 0o600))))
    units = [p for p in src.glob("*.service")]
    for u in units:
        text = fix(u.read_text())
        target = UNIT_DIR / u.name
        steps.append((f"install web app service ({target})",
                      lambda target=target, text=text: (UNIT_DIR.mkdir(parents=True, exist_ok=True), target.write_text(text))))
    print("Will:")
    for name, _ in steps:
        print("  - " + name)
    if not steps:
        print("  (nothing: settings already present)")
    cron = fix((src / "crontab.txt").read_text()).strip() if (src / "crontab.txt").exists() else ""
    if not args.apply:
        print("\nDry run; add --apply.")
        return
    for name, fn in steps:
        fn()
        print("done:", name)
    print("\nThen run these yourself:")
    for u in units:
        print(f"  systemctl --user daemon-reload && systemctl --user enable --now {u.name}")
    print("  loginctl enable-linger $USER      # keeps the web app running when you're logged out")
    if cron:
        print("  crontab -e      # and add:\n" + "\n".join("    " + l for l in cron.splitlines()))
    print(f"  .venv/bin/pip install -r {src / 'pip-freeze.txt'}   # if `check` says packages are missing")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("show").set_defaults(fn=cmd_show)
    p = sub.add_parser("check"); p.add_argument("--all", action="store_true"); p.set_defaults(fn=cmd_check)
    p = sub.add_parser("move"); p.add_argument("new_folder"); p.add_argument("--apply", action="store_true")
    p.add_argument("--restart-service", action="store_true", help="stop the MOMENTWAVE_SERVICE unit first, start it after")
    p.add_argument("--by", help="name for the Activity entry"); p.set_defaults(fn=cmd_move)
    p = sub.add_parser("rewrite"); p.add_argument("old_prefix"); p.add_argument("new_prefix")
    p.add_argument("--apply", action="store_true"); p.set_defaults(fn=cmd_rewrite)
    p = sub.add_parser("save-setup"); p.add_argument("--include-password", action="store_true"); p.set_defaults(fn=cmd_save_setup)
    p = sub.add_parser("restore-setup"); p.add_argument("--apply", action="store_true"); p.set_defaults(fn=cmd_restore_setup)
    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
