"""Server administration commands.

  docker compose exec platform python -m app.manage create-user <username> <role> "<Full name>"
  docker compose exec platform python -m app.manage reset-password <username>
  docker compose exec platform python -m app.manage disable-user <username>
  docker compose exec platform python -m app.manage list-users
  docker compose exec platform python -m app.manage unlock <username>
  docker compose exec platform python -m app.manage reset-mfa <username>
  docker compose exec platform python -m app.manage clear-admin-ip      # if the office-IP rule locked every administrator out

Roles: agent, supervisor, manager, compliance, admin. Passwords are typed at a hidden prompt (never on the
command line, so they don't end up in shell history) and must be at least 12 characters.
"""
from __future__ import annotations

import getpass
import sys
from datetime import datetime

from sqlalchemy import select

from . import db as dbm
from .models import AuditLog, User
from .security import ROLES, hash_password


def _password() -> str:
    for _ in range(3):
        p1 = getpass.getpass("New password (12+ characters): ")
        p2 = getpass.getpass("Repeat password: ")
        if p1 != p2:
            print("Passwords don't match.")
        elif len(p1) < 12:
            print("Use at least 12 characters.")
        else:
            return p1
    sys.exit("Too many attempts.")


def main(argv: list[str], password_reader=_password) -> int:
    if not argv:
        print(__doc__)
        return 1
    cmd, args = argv[0], argv[1:]
    dbm.engine()
    with dbm._Session() as db:
        if cmd == "list-users":
            for u in db.scalars(select(User).order_by(User.role, User.username)):
                print(f"{u.username:20} {u.role:11} {'active' if u.active else 'disabled':9} {u.full_name}")
            return 0
        if cmd == "create-user":
            if len(args) < 3:
                print('Usage: create-user <username> <role> "<Full name>"')
                return 1
            username, role, name = args[0].strip().lower(), args[1], " ".join(args[2:])
            if role not in ROLES:
                print(f"Role must be one of: {', '.join(ROLES)}")
                return 1
            if db.scalar(select(User).where(User.username == username)):
                print(f"{username} already exists. Use reset-password.")
                return 1
            db.add(User(username=username, full_name=name, role=role, password_hash=hash_password(password_reader()), status="available",
                        password_changed_at=datetime.utcnow()))
            db.add(AuditLog(username="server-admin", role="cli", action="user_created", target=username, detail=role))
            db.commit()
            print(f"Created {username} ({role}).")
            return 0
        if cmd == "clear-admin-ip":
            from . import settings_store
            settings_store.put(db, "security", {"admin_ip_allowlist": []}, "server-admin")
            db.add(AuditLog(username="server-admin", role="cli", action="security_settings_changed", target="security", detail="admin_ip_allowlist cleared"))
            db.commit()
            print("Office-IP rule cleared: administrators can sign in from anywhere until it is set again.")
            return 0
        if cmd in ("reset-password", "disable-user", "enable-user", "unlock", "reset-mfa"):
            if not args:
                print(f"Usage: {cmd} <username>")
                return 1
            u = db.scalar(select(User).where(User.username == args[0].strip().lower()))
            if not u:
                print("No such user.")
                return 1
            if cmd == "reset-password":
                u.password_hash = hash_password(password_reader())
                u.password_changed_at, u.must_change_password = datetime.utcnow(), False
                u.session_version = (u.session_version or 0) + 1
            elif cmd == "unlock":
                u.locked_until, u.failed_logins = None, 0
            elif cmd == "reset-mfa":
                u.mfa_enabled, u.mfa_secret, u.mfa_last_step = False, None, None
                u.session_version = (u.session_version or 0) + 1
            else:
                u.active = cmd == "enable-user"
                if not u.active:
                    u.session_version = (u.session_version or 0) + 1
            db.add(AuditLog(username="server-admin", role="cli", action=cmd.replace("-", "_"), target=u.username))
            db.commit()
            print(f"Done: {cmd} {u.username}.")
            return 0
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
