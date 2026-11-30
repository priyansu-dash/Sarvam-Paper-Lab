"""
Create or promote the admin account. Admins are never created through the API.

Usage (from the backend/ directory):
    python create_admin.py                 # uses ADMIN_USERNAME / ADMIN_PASSWORD from .env
    python create_admin.py --username me   # prompts for the password
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

from sqlalchemy import select  # noqa: E402

import auth  # noqa: E402
import migrate  # noqa: E402
from db import SessionLocal  # noqa: E402
from models import Role, User  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--username", default=os.getenv("ADMIN_USERNAME"))
    args = ap.parse_args()
    if not args.username:
        ap.error("pass --username or set ADMIN_USERNAME in .env")

    try:
        username = auth.validate_username(args.username)
        password = os.getenv("ADMIN_PASSWORD") or getpass.getpass("Admin password: ")
        auth.validate_password(password)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    migrate.upgrade_to_head()
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.username == username))
        if user is None:
            user = User(username=username, password_hash=auth.hash_password(password), role=Role.admin)
            db.add(user)
            action = "created"
        else:
            user.role = Role.admin
            user.password_hash = auth.hash_password(password)
            action = "updated"
        db.commit()
    print(f"admin '{username}' {action}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
