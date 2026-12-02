"""Seller account admin. There is no public sign-up: create each pilot seller here.

    python manage.py create-seller seller@example.com
    python manage.py reset-password seller@example.com
    python manage.py list-sellers

Uses the same storage as the app (DATABASE_URL, or the local SQLite file). The password is
prompted for, or read from COD_RESOLVE_PASSWORD for non-interactive use.
"""
import argparse
import getpass
import os
import sys
from contextlib import closing

import accounts
from db import connect


def ask_password():
    pw = os.environ.get("COD_RESOLVE_PASSWORD")
    if pw:
        return pw
    pw = getpass.getpass("Password: ")
    if pw != getpass.getpass("Repeat password: "):
        sys.exit("Passwords do not match.")
    return pw


def main(argv=None):
    parser = argparse.ArgumentParser(description="COD Resolve seller accounts")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("create-seller", "reset-password"):
        sub.add_parser(name).add_argument("email")
    sub.add_parser("list-sellers")
    args = parser.parse_args(argv)
    try:
        with closing(connect()) as db, db:
            if args.cmd == "list-sellers":
                for row in db.execute("SELECT id, email, created_at FROM sellers ORDER BY id"):
                    print(f"{row['id']}\t{row['email']}\t{row['created_at']}")
            elif args.cmd == "create-seller":
                seller_id = accounts.create_seller(db, args.email, ask_password())
                print(f"Created seller {seller_id}: {accounts.normalize_email(args.email)}")
            else:
                accounts.set_password(db, args.email, ask_password())
                print("Password updated; existing sessions signed out.")
    except ValueError as exc:
        sys.exit(str(exc))


if __name__ == "__main__":
    main()
