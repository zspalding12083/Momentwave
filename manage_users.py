#!/usr/bin/env python3
"""Manage web-app accounts from the command line.

  python3 manage_users.py list
  python3 manage_users.py add <username> [--name "Full Name"] [--admin | --viewer]
  python3 manage_users.py passwd <username>
  python3 manage_users.py role <username> admin|member|viewer   (viewer = view only)
  python3 manage_users.py admin <username> on|off
  python3 manage_users.py delete <username>

Passwords are always prompted for (never put on the command line).
"""
import argparse
import getpass
import sys

from pipeline.common import db
from webapp import users


def ask_password() -> str:
    while True:
        pw = getpass.getpass("Password: ")
        if pw != getpass.getpass("Again: "):
            print("Those didn't match, try again.")
            continue
        err = users.validate(password=pw)
        if err:
            print(err)
            continue
        return pw


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    a = sub.add_parser("add"); a.add_argument("username"); a.add_argument("--name"); a.add_argument("--admin", action="store_true")
    a.add_argument("--viewer", action="store_true", help="view-only: can look at everything, change nothing")
    for name in ("passwd", "delete"):
        sub.add_parser(name).add_argument("username")
    ad = sub.add_parser("admin"); ad.add_argument("username"); ad.add_argument("state", choices=["on", "off"])
    ro = sub.add_parser("role"); ro.add_argument("username"); ro.add_argument("role", choices=["admin", "member", "viewer"])
    args = ap.parse_args()

    with db.get_conn() as conn:
        try:
            if args.cmd == "list":
                for u in users.list_users(conn):
                    print(f"{u['username']:<16} {u['display_name']:<20} {users.role_of(u):<7} "
                          f"last login: {u['last_login_at'] or 'never'}")
                return
            if args.cmd == "add":
                users.create_user(conn, args.username, ask_password(), args.name, args.admin, args.viewer)
                print(f"Added {args.username}.")
                return
            user = users.get_user_by_name(conn, args.username)
            if not user:
                sys.exit(f'No such user "{args.username}".')
            if args.cmd == "passwd":
                users.set_password(conn, user["id"], ask_password()); print("Password changed.")
            elif args.cmd == "role":
                users.set_role(conn, user["id"], args.role); print("Updated.")
            elif args.cmd == "admin":
                users.set_admin(conn, user["id"], args.state == "on"); print("Updated.")
            elif args.cmd == "delete":
                users.delete_user(conn, user["id"]); print("Deleted.")
        except ValueError as e:
            sys.exit(str(e))


if __name__ == "__main__":
    main()
