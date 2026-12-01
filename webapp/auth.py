"""Login for the web app: family accounts only.

- Everyone must log in (session cookie, 60 days) -- including on the computer
  the app runs on. (There used to be passwordless admin access from this
  machine; removed 2026-11-26 because behind a reverse proxy or tunnel every
  visitor looks like localhost.) Create accounts with manage_users.py.
- State-changing requests must carry a same-origin Origin or Referer header,
  so another website can't submit forms or fire requests at the app.
"""
import os
import secrets
import time
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlparse

from flask import (Blueprint, abort, flash, g, jsonify, redirect, render_template, request, session,
                   url_for)

import config
from webapp import users

bp = Blueprint("auth", __name__)

_FAILED: dict = {}          # ip -> [timestamps of recent failed logins]
_MAX_FAILS, _WINDOW = 5, 300  # 5 failures per 5 minutes per address, and per username


def load_secret_key() -> str:
    path = Path(config.ORG_ROOT) / ".web_secret_key"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)  # never readable by others, even briefly
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_hex(32))
    return path.read_text().strip()


get_db = None  # set by init_app (app.py owns the connection helper)


def init_app(app, get_db_func):
    global get_db
    get_db = get_db_func
    app.secret_key = load_secret_key()
    app.permanent_session_lifetime = timedelta(days=60)
    app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                      SESSION_COOKIE_SECURE=config.SECURE_COOKIES, SESSION_COOKIE_NAME="momentwave_session")
    if config.BEHIND_PROXY:
        # One trusted proxy hop: real client address (for login throttling) and https scheme.
        from werkzeug.middleware.proxy_fix import ProxyFix
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    app.register_blueprint(bp)

    @app.before_request
    def _guard():
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            # Browsers send Origin (or at least Referer) on every POST; a request
            # with neither isn't from this app's pages, so it's refused too.
            source = request.headers.get("Origin") or request.headers.get("Referer")
            if not source or urlparse(source).netloc != request.host:
                abort(403)

        g.current_user = None
        if request.endpoint in ("static", "auth.login", "touch_icon", "touch_icon_pre", "favicon"):
            return None
        if request.endpoint in ("share_view", "share_file", "share_thumb") and request.method in ("GET", "HEAD"):
            # No-login share links: only the one shared file, by its random token.
            return None
        user_id = session.get("user_id")
        if user_id:
            row = users.get_user(get_db(), user_id)
            if row and session.get("pw") == users.password_stamp(row):
                g.current_user = dict(row)
            else:
                session.clear()
        if g.current_user and g.current_user.get("read_only") \
                and request.method not in ("GET", "HEAD", "OPTIONS") and request.endpoint not in VIEW_ONLY_ALLOWED:
            # View-only accounts can look at everything but change nothing. Every change in the
            # app is a POST, so refusing them here covers all of it, whatever the page shows.
            return jsonify({"ok": False, "error": "This is a view-only account: it can't change anything."}), 403
        if g.current_user is None:
            if request.path.startswith(("/api/", "/files/", "/faces/", "/duplicates/", "/trash/")) \
                    or request.method != "GET":
                return jsonify({"ok": False, "error": "login required"}), 401
            return redirect(url_for("auth.login", next=request.full_path.rstrip("?")))
        return None

    @app.context_processor
    def _inject_user():
        u = g.get("current_user")
        return {"current_user": u, "view_only": bool(u and u.get("read_only")),
                "role_of": users.role_of, "roles": users.ROLES}


# The only changes a view-only account may make: signing out, and its own password
# (users_password only lets non-admins change their own).
VIEW_ONLY_ALLOWED = {"auth.logout", "auth.users_password"}


def _safe_next(target: str | None) -> str:
    if target and target.startswith("/") and not target.startswith("//"):
        return target
    return url_for("dashboard")


def _throttled(key: str) -> bool:
    now = time.time()
    _FAILED[key] = [t for t in _FAILED.get(key, []) if now - t < _WINDOW]
    return len(_FAILED[key]) >= _MAX_FAILS


@bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        ip = "ip:" + (request.remote_addr or "?")
        name = "user:" + request.form.get("username", "").strip().lower()
        if _throttled(ip) or _throttled(name):
            flash("Too many failed attempts -- wait a few minutes and try again.")
        else:
            user = users.authenticate(get_db(), request.form.get("username", ""), request.form.get("password", ""))
            if user:
                session.clear()
                session.permanent = True
                session["user_id"] = user["id"]
                session["pw"] = users.password_stamp(user)
                return redirect(_safe_next(request.args.get("next")))
            for key in (ip, name):
                _FAILED.setdefault(key, []).append(time.time())
            flash("Wrong username or password.")
    return render_template("login.html", has_users=bool(users.list_users(get_db())))


@bp.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("auth.login"))


def _require_admin():
    if not (g.current_user and g.current_user["is_admin"]):
        abort(403)


@bp.route("/users")
def users_page():
    rows = users.list_users(get_db())
    if not g.current_user["is_admin"]:
        rows = [r for r in rows if r["id"] == g.current_user["id"]]
    return render_template("users.html", rows=rows)


def _act(func, *args, ok: str):
    try:
        func(*args)
        flash(ok)
    except ValueError as e:
        flash(str(e))
    return redirect(url_for("auth.users_page"))


@bp.route("/users/add", methods=["POST"])
def users_add():
    _require_admin()
    f = request.form
    return _act(
        lambda: users.create_user(get_db(), f.get("username", ""), f.get("password", ""),
                                  f.get("display_name"), f.get("role") == "admin" or bool(f.get("is_admin")),
                                  f.get("role") == "viewer"),
        ok=f'Added {f.get("username", "").strip()}.',
    )


@bp.route("/users/<int:user_id>/password", methods=["POST"])
def users_password(user_id):
    own = g.current_user["id"] == user_id
    if not (g.current_user["is_admin"] or own):
        abort(403)
    if own and not users.check_password(get_db(), user_id, request.form.get("current_password", "")):
        flash("Your current password is wrong.")
        return redirect(url_for("auth.users_page"))

    def change():
        users.set_password(get_db(), user_id, request.form.get("password", ""))
        if own:  # stay signed in here; every other device is signed out
            session["pw"] = users.password_stamp(users.get_user(get_db(), user_id))
    return _act(change, ok="Password changed.")


@bp.route("/users/<int:user_id>/admin", methods=["POST"])
def users_admin(user_id):
    _require_admin()
    return _act(users.set_admin, get_db(), user_id, request.form.get("is_admin") == "1", ok="Updated.")


@bp.route("/users/<int:user_id>/role", methods=["POST"])
def users_role(user_id):
    _require_admin()
    return _act(users.set_role, get_db(), user_id, request.form.get("role", ""), ok="Updated.")


@bp.route("/users/<int:user_id>/delete", methods=["POST"])
def users_delete(user_id):
    _require_admin()
    return _act(users.delete_user, get_db(), user_id, ok="Account deleted.")
