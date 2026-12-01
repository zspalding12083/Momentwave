"""Account storage for the web app (no Flask here, so the command-line tool
in manage_users.py can share it). A handful of family accounts on a home
network: salted password hashes in the `users` table, nothing fancier."""
import re

from werkzeug.security import check_password_hash, generate_password_hash

USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{2,32}$")
MIN_PASSWORD_LEN = 10

# Verified against when a username doesn't exist, so a wrong username and a
# wrong password take the same time to reject.
_DUMMY_HASH = generate_password_hash("not-a-real-password")


def list_users(conn):
    return conn.execute(
        "SELECT id, username, display_name, is_admin, read_only, created_at, last_login_at FROM users ORDER BY username"
    ).fetchall()


def get_user(conn, user_id: int):
    return conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()


def get_user_by_name(conn, username: str):
    return conn.execute("SELECT * FROM users WHERE username=?", (username.strip(),)).fetchone()


def validate(username: str | None = None, password: str | None = None) -> str | None:
    if username is not None and not USERNAME_RE.match(username):
        return "Username must be 2-32 letters, numbers, dots, dashes or underscores."
    if password is not None and len(password) < MIN_PASSWORD_LEN:
        return f"Password must be at least {MIN_PASSWORD_LEN} characters."
    return None


def create_user(conn, username: str, password: str, display_name: str | None = None, is_admin: bool = False,
                read_only: bool = False):
    username = username.strip()
    err = validate(username, password)
    if err:
        raise ValueError(err)
    if get_user_by_name(conn, username):
        raise ValueError(f'The username "{username}" is already taken.')
    cur = conn.execute(
        "INSERT INTO users (username, display_name, password_hash, is_admin, read_only) VALUES (?, ?, ?, ?, ?)",
        (username, (display_name or username).strip() or username, generate_password_hash(password), int(is_admin),
         int(bool(read_only) and not is_admin)),
    )
    conn.commit()
    return cur.lastrowid


def set_password(conn, user_id: int, password: str) -> None:
    err = validate(password=password)
    if err:
        raise ValueError(err)
    conn.execute("UPDATE users SET password_hash=? WHERE id=?", (generate_password_hash(password), user_id))
    conn.commit()


ROLES = {"admin": "Admin", "member": "Member", "viewer": "View only"}


def role_of(user) -> str:
    """'admin' (everything), 'member' (browse and edit) or 'viewer' (browse only)."""
    if user["is_admin"]:
        return "admin"
    return "viewer" if user["read_only"] else "member"


def set_role(conn, user_id: int, role: str) -> None:
    if role not in ROLES:
        raise ValueError("Unknown role.")
    if role != "admin" and _admin_count(conn, exclude=user_id) == 0:
        raise ValueError("There must be at least one admin.")
    conn.execute("UPDATE users SET is_admin=?, read_only=? WHERE id=?",
                 (int(role == "admin"), int(role == "viewer"), user_id))
    conn.commit()


def set_admin(conn, user_id: int, is_admin: bool) -> None:
    if not is_admin and _admin_count(conn, exclude=user_id) == 0:
        raise ValueError("There must be at least one admin.")
    conn.execute("UPDATE users SET is_admin=?, read_only=0 WHERE id=?", (int(is_admin), user_id))
    conn.commit()


def delete_user(conn, user_id: int) -> None:
    user = get_user(conn, user_id)
    if user and user["is_admin"] and _admin_count(conn, exclude=user_id) == 0:
        raise ValueError("You can't delete the last admin.")
    conn.execute("DELETE FROM users WHERE id=?", (user_id,))
    conn.commit()


def _admin_count(conn, exclude: int) -> int:
    row = conn.execute("SELECT COUNT(*) c FROM users WHERE is_admin=1 AND id!=?", (exclude,)).fetchone()
    return row["c"]


def authenticate(conn, username: str, password: str):
    user = get_user_by_name(conn, username or "")
    ok = check_password_hash(user["password_hash"] if user else _DUMMY_HASH, password or "")
    if not (user and ok):
        return None
    conn.execute("UPDATE users SET last_login_at=datetime('now') WHERE id=?", (user["id"],))
    conn.commit()
    return user


def password_stamp(user) -> str:
    """Changes whenever the password does: kept in the session so changing a
    password signs out every other device that was logged in with the old one."""
    import hashlib
    return hashlib.sha256((user["password_hash"] or "").encode()).hexdigest()[:16]


def check_password(conn, user_id: int, password: str) -> bool:
    user = get_user(conn, user_id)
    return bool(user) and check_password_hash(user["password_hash"], password or "")
