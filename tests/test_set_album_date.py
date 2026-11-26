"""Album "Set Date" (move_ops.set_event_date / set_files_date) on an
in-memory DB -- never the live library. File paths don't exist, so no
exiftool writes happen.

Run: python3 -m pytest tests/test_set_album_date.py
"""
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from webapp.move_ops import set_event_date, set_files_date


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript("""
        CREATE TABLE events (id INTEGER PRIMARY KEY, start_datetime TEXT,
                             end_datetime TEXT, file_count INTEGER);
        CREATE TABLE files (id INTEGER PRIMARY KEY, event_id INTEGER,
                            current_path TEXT, capture_datetime TEXT,
                            capture_date_source TEXT, status TEXT,
                            updated_at TEXT);
        INSERT INTO events (id) VALUES (1);
    """)
    yield c
    c.close()


def _add(conn, *datetimes):
    for d in datetimes:
        conn.execute(
            "INSERT INTO files (event_id, current_path, capture_datetime, capture_date_source, status) "
            "VALUES (1, '/nonexistent/x.jpg', ?, 'exif', 'moved')",
            (d,),
        )
    conn.commit()


def _dates(conn):
    return [r[0] for r in conn.execute("SELECT capture_datetime FROM files ORDER BY id")]


def test_outliers_far_from_target_are_moved(conn):
    # Real-world case: most photos already on 2008-05-18, a batch of
    # re-saves dated 2011-10-03. The old single shift was 0 days for all.
    _add(conn,
         "2008-05-18T10:00:00", "2008-05-18T10:05:00", "2008-05-18T11:30:00",
         "2011-10-03T10:02:00", "2011-10-03T10:07:00")
    ok, _ = set_event_date(conn, 1, "2008-05-18")
    assert ok
    assert _dates(conn) == [
        "2008-05-18T10:00:00", "2008-05-18T10:05:00", "2008-05-18T11:30:00",
        "2008-05-18T10:02:00", "2008-05-18T10:07:00",
    ]
    ev = conn.execute("SELECT start_datetime, end_datetime FROM events WHERE id=1").fetchone()
    assert (ev[0], ev[1]) == ("2008-05-18T10:00:00", "2008-05-18T11:30:00")


def test_multi_day_album_keeps_day_gaps(conn):
    # A trip over several days: the whole album shifts by one amount.
    _add(conn,
         "2015-07-01T09:00:00", "2015-07-02T14:00:00",
         "2015-07-05T08:30:00", "2015-07-12T20:00:00")
    set_event_date(conn, 1, "2014-06-20")
    assert _dates(conn) == [
        "2014-06-20T09:00:00", "2014-06-21T14:00:00",
        "2014-06-24T08:30:00", "2014-07-01T20:00:00",
    ]
    sources = {r[0] for r in conn.execute("SELECT capture_date_source FROM files")}
    assert sources == {"user_set"}


def test_multi_day_cluster_plus_outlier(conn):
    # Each cluster keeps its own day gaps and starts on the target date.
    _add(conn,
         "2008-05-18T10:00:00", "2008-05-19T09:00:00",
         "2011-10-03T10:00:00", "2011-10-04T08:00:00")
    set_event_date(conn, 1, "2008-05-18")
    assert _dates(conn) == [
        "2008-05-18T10:00:00", "2008-05-19T09:00:00",
        "2008-05-18T10:00:01", "2008-05-19T08:00:00",  # collision nudged 1s
    ]


def test_undated_files_go_after_dated(conn):
    _add(conn, "2008-05-18T13:00:00", None)
    set_event_date(conn, 1, "2008-05-18")
    assert _dates(conn) == ["2008-05-18T13:00:00", "2008-05-18T13:00:01"]


def test_set_files_date_puts_all_on_one_day(conn):
    _add(conn, "2008-05-18T10:00:00", "2011-10-03T09:00:00")
    set_files_date(conn, [1, 2], "2009-01-01")
    # Selection order is kept (2011 file stays after), nudged past the first.
    assert _dates(conn) == ["2009-01-01T10:00:00", "2009-01-01T10:00:01"]
