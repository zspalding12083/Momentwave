"""One-off remediation: files that are genuine byte-for-byte duplicates
(matching sha256) but ended up classified as 'near' duplicates instead of
'exact' -- because near-duplicate detection processes files independently
of the exact-hash pass, a pair of identical files can land in two
*different* near-groups (each alongside its own unrelated near-neighbors)
with no record anywhere that they're actually identical to each other.

For each such hash: create (or reuse) one 'exact' dedup_group and move
every matching file into it, out of whatever group it was in -- a 'near'
group, or a second 'exact' group (09_dedup_near only groups files that have
no group yet, so new copies of an already-grouped photo get their own exact
group, which this then merges into the older one). Groups that lose
all-but-one member in the process are dissolved
entirely (a "duplicate group" of one is meaningless); groups that still
have other, unrelated near-duplicate members are just shrunk to match
reality. Never touches which files are live/trashed -- purely a
classification fix.

Safe to rerun (it's part of every rescan, right after 09_dedup_near): a hash
whose copies already share an exact group changes nothing, and a group is
only re-opened when a live copy it never contained is moved into it (that
copy wasn't part of the user's earlier decision); otherwise groups are only
ever auto-*resolved* (<=1 live member left). Re-opening every touched group
used to bring back each group the user had already settled with "Keep all".

  python3 pipeline/stage09b_regroup_exact_dups.py --dry-run
"""
import argparse
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline.common import db

LIVE_OR_TRASHED = "('moved','converted','remuxed','skipped_ok','trashed')"
DONE_STATUSES = "('moved','converted','remuxed','skipped_ok')"


def sync_resolved(conn, group_id: int, may_reopen: bool = False, moved_in=()) -> None:
    """Marks a group resolved once <=1 live member is left; re-opens it only
    when may_reopen (it just gained a live copy) and 2+ live members remain."""
    live = conn.execute(
        f"SELECT COUNT(*) c FROM files WHERE dedup_group_id=? AND status NOT IN ('trashed','purged')",
        (group_id,),
    ).fetchone()["c"]
    resolved = conn.execute("SELECT resolved_at FROM dedup_groups WHERE id=?", (group_id,)).fetchone()
    if resolved is None:
        return
    if live <= 1 and resolved["resolved_at"] is None:
        conn.execute("UPDATE dedup_groups SET resolved_at=datetime('now') WHERE id=?", (group_id,))
    elif may_reopen and live > 1 and resolved["resolved_at"] is not None:
        import json
        before = conn.execute("SELECT reopened_from FROM dedup_groups WHERE id=?", (group_id,)).fetchone()
        if not before["reopened_from"]:
            # Members as the user settled them = everyone except the copies just moved in.
            ids = [r["id"] for r in conn.execute(
                f"SELECT id FROM files WHERE dedup_group_id=? AND status IN {DONE_STATUSES}", (group_id,))
                if r["id"] not in moved_in]
            conn.execute("UPDATE dedup_groups SET reopened_from=? WHERE id=?",
                         (json.dumps({"resolved_at": resolved["resolved_at"], "ids": ids}), group_id))
        conn.execute("UPDATE dedup_groups SET resolved_at=NULL WHERE id=?", (group_id,))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="report what would change, change nothing")
    args = ap.parse_args()

    with db.get_conn() as conn:
        rows = conn.execute(
            f"SELECT f.id, f.sha256, f.media_type, f.status, f.dedup_group_id, g.group_type "
            f"FROM files f LEFT JOIN dedup_groups g ON g.id = f.dedup_group_id "
            f"WHERE f.sha256 IS NOT NULL AND f.status IN {LIVE_OR_TRASHED} AND f.skip_similar=0 "
            f"AND f.sha256 IN ("
            f"  SELECT sha256 FROM files WHERE sha256 IS NOT NULL AND status IN {LIVE_OR_TRASHED} AND skip_similar=0 "
            f"  GROUP BY sha256 HAVING COUNT(DISTINCT id) > 1"
            f")"
        ).fetchall()

        by_hash = defaultdict(list)
        for r in rows:
            by_hash[r["sha256"]].append(r)

        touched_source_groups = set()  # groups that lose members (near, or a duplicate exact group)
        touched_exact_groups = set()  # only groups that actually gain members
        gained_live_copy = set()  # ...of which these gained a live (not trashed) copy
        moved_into = {}  # group -> files moved into it this run
        new_exact_groups = 0
        reassigned = 0

        for sha, members in by_hash.items():
            if members[0]["dedup_group_id"] and len({m["dedup_group_id"] for m in members}) == 1:
                continue  # already together in one group -- an exact one, or a near group that also
                # holds look-alike copies (09_dedup_near's cross-album pass); pulling the identical
                # copies out of the latter would undo it on every rescan
            exact_gid = next((m["dedup_group_id"] for m in members if m["group_type"] == "exact"), None)
            movers = [m for m in members if exact_gid is None or m["dedup_group_id"] != exact_gid]
            if not movers:
                continue  # already together in one exact group
            if args.dry_run:
                new_exact_groups += exact_gid is None
                reassigned += len(movers)
                continue

            if exact_gid is None:
                media_type = members[0]["media_type"]
                cur = conn.execute(
                    "INSERT INTO dedup_groups (group_type, media_type, member_count) VALUES ('exact', ?, ?)",
                    (media_type, len(members)),
                )
                exact_gid = cur.lastrowid
                new_exact_groups += 1
            touched_exact_groups.add(exact_gid)

            for m in members:
                if m["dedup_group_id"] == exact_gid:
                    continue
                if m["dedup_group_id"]:
                    touched_source_groups.add(m["dedup_group_id"])
                conn.execute("UPDATE files SET dedup_group_id=? WHERE id=?", (exact_gid, m["id"]))
                moved_into.setdefault(exact_gid, set()).add(m["id"])
                reassigned += 1
                if m["status"] != "trashed":
                    gained_live_copy.add(exact_gid)

        if args.dry_run:
            print(f"Dry run: would create {new_exact_groups} exact group(s) and move {reassigned} file(s) into them. "
                  "Nothing changed.")
            return
        conn.commit()
        print(f"Created {new_exact_groups} new exact group(s), reassigned {reassigned} file(s).")

        dissolved = 0
        shrunk = 0
        for gid in touched_source_groups:
            remaining = conn.execute("SELECT id FROM files WHERE dedup_group_id=?", (gid,)).fetchall()
            if len(remaining) <= 1:
                for r in remaining:
                    conn.execute("UPDATE files SET dedup_group_id=NULL WHERE id=?", (r["id"],))
                conn.execute("DELETE FROM dedup_groups WHERE id=?", (gid,))
                dissolved += 1
            else:
                conn.execute("UPDATE dedup_groups SET member_count=? WHERE id=?", (len(remaining), gid))
                shrunk += 1
        conn.commit()
        # Also sweeps groups left with no files at all by earlier runs, from
        # before duplicate exact groups were counted as sources above.
        orphaned = conn.execute(
            "DELETE FROM dedup_groups WHERE NOT EXISTS "
            "(SELECT 1 FROM files f WHERE f.dedup_group_id = dedup_groups.id)"
        ).rowcount
        conn.commit()
        print(f"Dissolved {dissolved} group(s) left with <=1 member, shrunk {shrunk} other(s), "
              f"removed {orphaned} empty group(s).")

        for gid in touched_exact_groups:
            member_count = conn.execute(
                "SELECT COUNT(*) c FROM files WHERE dedup_group_id=?", (gid,)
            ).fetchone()["c"]
            conn.execute("UPDATE dedup_groups SET member_count=? WHERE id=?", (member_count, gid))
            sync_resolved(conn, gid, may_reopen=gid in gained_live_copy, moved_in=moved_into.get(gid, ()))
        for gid in touched_source_groups:
            row = conn.execute("SELECT id FROM dedup_groups WHERE id=?", (gid,)).fetchone()
            if row:
                sync_resolved(conn, gid)
        conn.commit()
        print("Done.")


if __name__ == "__main__":
    main()
