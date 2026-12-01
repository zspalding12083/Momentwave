"""File checksums (tools/checksums.py), email alerts (pipeline/common/alerts.py) and their web pages,
on scratch files and a temp DB -- never the live library, and no real mail is sent.

Run: python3 -m pytest tests/test_checksums.py
"""
import importlib.util
import os
import sqlite3
import stat
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pipeline.common import alerts, db
from webapp import app as appmod
from webapp import users

_spec = importlib.util.spec_from_file_location("checksums", ROOT / "tools" / "checksums.py")
ck = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ck)

ORIGIN = {"Origin": "http://localhost"}


class FakeSMTP:
    """Stands in for smtplib.SMTP and records what would have been sent."""
    sent = []

    def __init__(self, host, port, timeout):
        FakeSMTP.sent.append(("connect", host, port))

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    def starttls(self, context):
        pass

    def login(self, user, password):
        FakeSMTP.sent.append(("login", user))

    def send_message(self, msg):
        FakeSMTP.sent.append(("message", msg["Subject"], msg["To"], msg.get_content()))


@pytest.fixture
def lib(tmp_path, monkeypatch):
    org = tmp_path / "org"
    for name, val in [("ORG_ROOT", org), ("DB_PATH", org / "t.db")]:
        monkeypatch.setattr(db.config, name, val)
    (org / "Photos").mkdir(parents=True)
    db.init_db()
    c = db.connect()
    paths = {}
    for i in range(1, 6):
        p = org / "Photos" / f"{i}.jpg"
        p.write_bytes(os.urandom(4096))
        paths[i] = p
        c.execute("INSERT INTO files (id, media_type, original_path, current_path, size_bytes, ext, status) "
                  "VALUES (?, 'photo', ?, ?, 4096, 'jpg', 'moved')", (i, f"/src/{i}.jpg", str(p)))
    c.commit()
    monkeypatch.setattr(ck, "CHECK_DB", org / "file_checksums.db")
    monkeypatch.setattr(ck, "OUT_DIR", org / "_checksum_reports")
    monkeypatch.setattr(alerts, "ALERTS_ENV", tmp_path / "alerts.env")
    monkeypatch.setattr(alerts.smtplib, "SMTP", FakeSMTP)
    FakeSMTP.sent = []
    yield c, org, paths
    c.close()


def _run():
    cdb = sqlite3.connect(ck.CHECK_DB)
    cdb.executescript(ck.SCHEMA)
    summary, found = ck.run(cdb, 0)
    return cdb, summary, found


def test_classifies_rot_edits_moves_and_missing(lib):
    c, org, paths = lib
    _, summary, found = _run()
    assert summary["new"] == 5 and not found

    # 1: rot -- the bytes no longer match, nothing else changed (faked in the record: a normal user
    #    can't change a file without changing its ctime)
    cdb = sqlite3.connect(ck.CHECK_DB)
    cdb.execute("UPDATE checksums SET sha256 = '00' || substr(sha256, 3) WHERE file_id = 1")
    cdb.commit()
    # 2: changed in place with its dates put back (a time-preserving tool, or rot plus a touch)
    p = paths[2]
    st = os.stat(p)
    with open(p, "r+b") as fh:
        fh.seek(100)
        b = fh.read(1)
        fh.seek(100)
        fh.write(bytes([b[0] ^ 1]))
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
    # 3: an ordinary edit, the way exiftool -overwrite_original -P does it: new file renamed over, dates kept
    p = paths[3]
    st = os.stat(p)
    tmp = p.with_suffix(".tmp")
    tmp.write_bytes(p.read_bytes() + b"tag")
    os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
    os.replace(tmp, p)
    # 4: moved to another album by the app
    new4 = org / "Photos" / "4_moved.jpg"
    os.rename(paths[4], new4)
    c.execute("UPDATE files SET current_path = ? WHERE id = 4", (str(new4),))
    c.commit()
    # 5: gone
    paths[5].unlink()

    cdb, summary, found = _run()
    kinds = {f["file_id"]: f["kind"] for f in found}
    assert kinds == {1: "CORRUPT", 2: "SUSPICIOUS", 5: "MISSING"}
    assert summary["edited"] == 1 and summary["moved"] == 1

    # A second run doesn't report the same problems again, and keeps them open.
    _, _, found = _run()
    assert found == []
    assert {p["file_id"] for p in ck.open_problems(cdb)} == {1, 2, 5}

    # --accept takes the current content and closes the problem.
    ck.accept(cdb, 2)
    assert {p["file_id"] for p in ck.open_problems(cdb)} == {1, 5}
    _, summary, found = _run()
    assert not found and summary["SUSPICIOUS"] == 0


def test_trashed_files_drop_out(lib):
    c, org, paths = lib
    _run()
    c.execute("UPDATE files SET status = 'trashed' WHERE id = 3")
    c.commit()
    cdb, summary, _ = _run()
    assert summary["removed_from_library"] == 1
    assert cdb.execute("SELECT count(*) FROM checksums").fetchone()[0] == 4


def test_email_alert_and_missing_settings(lib, monkeypatch, capsys):
    c, org, paths = lib
    _run()
    paths[1].unlink()
    monkeypatch.setattr(sys, "argv", ["checksums.py", "--email"])
    assert ck.main() == 1                                      # no settings: still runs, says so
    assert "EMAIL FAILED" in capsys.readouterr().err and FakeSMTP.sent == []

    alerts.save(dict(alerts.DEFAULTS, SMTP_HOST="smtp.example.test", SMTP_USER="me@example.test",
                     SMTP_PASSWORD="app-pw", ALERT_TO="me@example.test"))
    assert stat.S_IMODE(os.stat(alerts.ALERTS_ENV).st_mode) == 0o600
    assert ck.main() == 1
    msg = [s for s in FakeSMTP.sent if s[0] == "message"]
    assert msg and "1 file problem(s) still open" in msg[0][1] and "MISSING" in msg[0][3]

    FakeSMTP.sent = []
    alerts.save(dict(alerts.load(), ALERTS_ENABLED="0"))       # turned off on the Settings page
    ck.main()
    assert FakeSMTP.sent == []


@pytest.fixture
def client(lib, monkeypatch):
    c, org, paths = lib
    monkeypatch.setattr(appmod.db, "connect", lambda: (lambda x: (setattr(x, "row_factory", sqlite3.Row), x)[1])(
        sqlite3.connect(db.config.DB_PATH)))
    monkeypatch.setattr(appmod, "CHECKSUM_DB", ck.CHECK_DB)
    c.execute("INSERT INTO users (id, username, display_name, password_hash, is_admin) VALUES "
              "(1, 'admin', 'Admin', 'x', 1), (2, 'member', 'Member', 'x', 0)")
    c.commit()
    return appmod.app.test_client(), paths


def _login(cl, uid):
    with cl.session_transaction() as s:
        s["user_id"] = uid
        s["pw"] = users.password_stamp({"password_hash": "x"})


def test_dashboard_banner(client):
    cl, paths = client
    _login(cl, 1)
    assert "health-banner" not in cl.get("/").get_data(as_text=True)    # no record yet: no banner
    _run()
    assert "health-banner" not in cl.get("/").get_data(as_text=True)    # all good
    paths[3].unlink()
    _run()
    page = cl.get("/").get_data(as_text=True)
    assert "health-banner" in page and "MISSING" in page and "1 file needs attention" in page


def test_alert_settings_page(client):
    cl, _ = client
    form = dict(ALERTS_ENABLED="on", SMTP_HOST="smtp.example.test", SMTP_PORT="587",
                SMTP_USER="me@example.test", ALERT_TO="me@example.test", ALERT_FROM="")

    _login(cl, 2)                                                    # members don't see or change it
    assert 'id="alerts"' not in cl.get("/settings").get_data(as_text=True)
    assert cl.post("/settings/alerts", data=form, headers=ORIGIN).status_code == 403

    _login(cl, 1)
    page = cl.post("/settings/alerts", data=dict(form, SMTP_PASSWORD="secret-pw"), headers=ORIGIN).get_data(as_text=True)
    assert "Saved:" in page and "secret-pw" not in page               # the password never goes back out
    assert alerts.load()["SMTP_PASSWORD"] == "secret-pw"

    # Blank password field keeps the saved one; the test button sends with it.
    page = cl.post("/settings/alerts", data=dict(form, test="1"), headers=ORIGIN).get_data(as_text=True)
    assert "Test email sent to me@example.test" in page
    assert ("login", "me@example.test") in FakeSMTP.sent and alerts.load()["SMTP_PASSWORD"] == "secret-pw"

    page = cl.post("/settings/alerts", data=dict(form, SMTP_PORT="x", ALERT_TO="nope"), headers=ORIGIN).get_data(as_text=True)
    assert "Port must be a number" in page and "look like an email address" in page
    assert alerts.load()["SMTP_PORT"] == "587"                         # bad input saves nothing

    cl.post("/settings/alerts", data=dict(form, clear_password="on"), headers=ORIGIN)
    assert alerts.load()["SMTP_PASSWORD"] == ""
