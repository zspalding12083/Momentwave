"""Records user-triggered changes (deletes, rotates, restores, dedup/review
resolutions) for the Activity tab -- an audit trail distinct from the
pipeline's own batch-stage progress tracking."""


def _current_user_name():
    try:
        from flask import g, has_request_context
        if has_request_context():
            user = g.get("current_user")
            return user["display_name"] if user else None
    except Exception:
        pass
    return None


def log(conn, action: str, file_id: int | None = None, detail: str | None = None) -> None:
    conn.execute(
        "INSERT INTO activity_log (action, file_id, detail, user_name) VALUES (?, ?, ?, ?)",
        (action, file_id, detail, _current_user_name()),
    )
    conn.commit()
