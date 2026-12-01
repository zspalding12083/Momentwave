"""Email alerts (used by tools/checksums.py; edited on the web app's Settings page).

Settings live in config.ALERTS_ENV (default ~/.config/momentwave/alerts.env, or MOMENTWAVE_ALERTS),
KEY=value lines, chmod 600 -- outside the repo and outside the database, because one of them is a password. The Settings page never sends
the saved password back to the browser; leaving its field blank keeps it.

A home server usually can't send mail out directly (home IP ranges are on Spamhaus's residential
list, so most providers refuse it), so mail goes through a real SMTP server with a login, e.g. iCloud
or Gmail with an app-specific password.
"""
import os
import smtplib
import ssl
import tempfile
from email.message import EmailMessage
from pathlib import Path

import config

ALERTS_ENV = config.ALERTS_ENV

# key, label, default. Order is the file's (and the form's) order.
FIELDS = [
    ("ALERTS_ENABLED", "Send email alerts", "1"),
    ("SMTP_HOST", "Mail server", "smtp.mail.me.com"),
    ("SMTP_PORT", "Port", "587"),
    ("SMTP_USER", "Sign-in (email address)", ""),
    ("SMTP_PASSWORD", "Password", ""),
    ("ALERT_TO", "Send alerts to", ""),
    ("ALERT_FROM", "From address", ""),
]
DEFAULTS = {k: d for k, _, d in FIELDS}

HEADER = """# Mail settings for Momentwave's alerts (pipeline/common/alerts.py).
# Also editable on the web app's Settings page (admins). Keep this file chmod 600.
# iCloud: smtp.mail.me.com:587 with an app-specific password (account.apple.com > Sign-In and Security).
# Gmail: smtp.gmail.com:587 with an app password. SMTP_USER and ALERT_FROM are then that address.
"""


def load(path=None):
    """All settings, defaults filled in. Unknown keys in the file are kept."""
    path = Path(path or ALERTS_ENV)
    cfg = dict(DEFAULTS)
    if path.exists():
        for line in path.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                cfg[k.strip()] = v.strip().strip('"').strip("'")
    return cfg


def save(cfg, path=None):
    """Write atomically with mode 600 (the temp file is 600 from the start)."""
    path = Path(path or ALERTS_ENV)
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    known = [k for k, _, _ in FIELDS]
    lines = [HEADER.rstrip("\n")] + [f"{k}={cfg.get(k, '')}" for k in known]
    lines += [f"{k}={v}" for k, v in cfg.items() if k not in known]
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".alerts-")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write("\n".join(lines) + "\n")
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def enabled(cfg=None):
    cfg = cfg or load()
    return cfg.get("ALERTS_ENABLED", "1").lower() not in ("0", "no", "off", "false", "")


def problems(cfg):
    """What stops mail from going out, as a list of plain sentences (empty = ready)."""
    out = []
    for k, label, _ in FIELDS:
        if k in ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "ALERT_TO") and not cfg.get(k):
            out.append(f"{label} is not set.")
    if not str(cfg.get("SMTP_PORT", "")).isdigit():
        out.append("Port must be a number.")
    return out


def send(subject, body, cfg=None):
    """Send through the configured SMTP server (STARTTLS). Raises on any problem."""
    cfg = cfg or load()
    missing = problems(cfg)
    if missing:
        raise RuntimeError(f"mail settings ({ALERTS_ENV}): " + " ".join(missing))
    msg = EmailMessage()
    msg["Subject"], msg["To"] = subject, cfg["ALERT_TO"]
    msg["From"] = cfg.get("ALERT_FROM") or cfg["SMTP_USER"]
    msg.set_content(body)
    with smtplib.SMTP(cfg["SMTP_HOST"], int(cfg["SMTP_PORT"]), timeout=30) as smtp:
        smtp.starttls(context=ssl.create_default_context())
        smtp.login(cfg["SMTP_USER"], cfg["SMTP_PASSWORD"])
        smtp.send_message(msg)
