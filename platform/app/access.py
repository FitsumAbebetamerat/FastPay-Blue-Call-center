"""Staff access control: password policy, account lockout, two-step sign-in (TOTP), office-IP rule for admins.

All rules read the "security" settings (Platform settings), so administrators can tighten them without a release.
Standard library only: TOTP is RFC 6238 (HMAC-SHA1, 30-second steps, 6 digits), which every authenticator app supports.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import os
import secrets
import struct
import time
from datetime import datetime, timedelta
from urllib.parse import quote

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import settings_store
from .models import User

ALWAYS_OPEN = ("/account", "/api/account", "/logout", "/static/nav.js", "/api/me")  # reachable while a user must fix their account


def cfg(db: Session) -> dict:
    return settings_store.get(db, "security")


# ------------------------------------------------------------------ TOTP
def new_totp_secret() -> str:
    return base64.b32encode(os.urandom(20)).decode().rstrip("=")


def totp(secret_b32: str, step: int) -> str:
    key = base64.b32decode(secret_b32 + "=" * (-len(secret_b32) % 8))
    h = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    o = h[-1] & 0x0F
    return f"{(struct.unpack('>I', h[o:o + 4])[0] & 0x7FFFFFFF) % 1_000_000:06d}"


def check_totp(secret_b32: str, code: str, last_step: int | None, now: float | None = None) -> int | None:
    """Return the accepted time step, or None. Allows one step of clock drift and refuses a code already used."""
    code = "".join(c for c in str(code) if c.isdigit())
    if len(code) != 6:
        return None
    cur = int((now or time.time()) // 30)
    for st in (cur - 1, cur, cur + 1):
        if (last_step is None or st > last_step) and hmac.compare_digest(totp(secret_b32, st), code):
            return st
    return None


def otpauth_uri(secret_b32: str, username: str, issuer: str) -> str:
    return f"otpauth://totp/{quote(issuer)}:{quote(username)}?secret={secret_b32}&issuer={quote(issuer)}&algorithm=SHA1&digits=6&period=30"


# ------------------------------------------------------------------ secret encryption at rest
def _keystream(key: bytes, nonce: bytes, n: int) -> bytes:
    out, i = b"", 0
    while len(out) < n:
        out += hmac.new(key, nonce + i.to_bytes(4, "big"), hashlib.sha256).digest()
        i += 1
    return out[:n]


def seal(plain: str, master: str | None = None) -> str:
    """9.3: AES-256-GCM under the platform key (key id in the token). Earlier keys stay readable (CC_SECRET_KEY_PREVIOUS)."""
    from .secrets_service import sealing
    return sealing.seal_v2("v", "mfa", plain, master or sealing.platform_keys("two-step sign-in")[0])


def _seal_v1(plain: str, master: str) -> str:
    """8.x: encrypt-then-MAC with keys derived from CC_SECRET_KEY (HMAC-SHA256 in counter mode)."""
    enc, mac = hashlib.sha256(b"mfa-enc|" + master.encode()).digest(), hashlib.sha256(b"mfa-mac|" + master.encode()).digest()
    nonce = os.urandom(16)
    ct = bytes(a ^ b for a, b in zip(plain.encode(), _keystream(enc, nonce, len(plain))))
    tag = hmac.new(mac, nonce + ct, hashlib.sha256).digest()[:16]
    return "v1." + base64.urlsafe_b64encode(nonce + tag + ct).decode()


def unseal(token: str, master: str | None = None) -> str:
    return unseal_with_index(token, master)[0]


def unseal_with_index(token: str, master: str | None = None) -> tuple[str, int]:
    from .secrets_service import sealing
    keys = sealing.platform_keys("two-step sign-in")
    if master and master not in keys:
        keys = [master, *keys]
    try:
        return sealing.open_any(token, keys, _unseal_v1, "v", "mfa")
    except ValueError:
        raise ValueError("MFA secret can't be read (was CC_SECRET_KEY changed?)") from None


def _unseal_v1(token: str, master: str) -> str:
    enc, mac = hashlib.sha256(b"mfa-enc|" + master.encode()).digest(), hashlib.sha256(b"mfa-mac|" + master.encode()).digest()
    raw = base64.urlsafe_b64decode(token.split(".", 1)[1])
    nonce, tag, ct = raw[:16], raw[16:32], raw[32:]
    if not hmac.compare_digest(tag, hmac.new(mac, nonce + ct, hashlib.sha256).digest()[:16]):
        raise ValueError("MFA secret can't be read (was CC_SECRET_KEY changed?)")
    return bytes(a ^ b for a, b in zip(ct, _keystream(enc, nonce, len(ct)))).decode()


# ------------------------------------------------------------------ passwords
def password_problem(db: Session, user: User | None, pw: str, username: str = "") -> str | None:
    from .security import verify_password
    c = cfg(db)
    if len(pw) < int(c["password_min_length"]):
        return f"Use at least {c['password_min_length']} characters."
    if len(pw) > 200:
        return "That's too long."
    name = (user.username if user else username).lower()
    if name and name in pw.lower():
        return "Don't include your username in the password."
    if sum(any(f(ch) for ch in pw) for f in (str.islower, str.isupper, str.isdigit, lambda ch: not ch.isalnum())) < 3:
        return "Mix at least three of: lower-case, upper-case, digits, symbols."
    if user:
        for old in [user.password_hash] + list(user.password_history or [])[: max(0, int(c["password_history"]) - 1)]:
            if old and verify_password(pw, old):
                return f"You can't reuse any of your last {c['password_history']} passwords."
    return None


def set_password(db: Session, user: User, pw: str, must_change: bool = False) -> None:
    from .security import hash_password
    keep = max(0, int(cfg(db)["password_history"]) - 1)
    user.password_history = ([user.password_hash] + list(user.password_history or []))[:keep] if user.password_hash else []
    user.password_hash = hash_password(pw)
    user.password_changed_at = datetime.utcnow()
    user.must_change_password = must_change


def temp_password() -> str:
    """Readable one-time password: meets the policy, shown to the admin once, must be changed at first sign-in."""
    words = "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ") for _ in range(4)) + "-" + "".join(secrets.choice("abcdefghijkmnpqrstuvwxyz") for _ in range(4))
    return f"{words}-{secrets.randbelow(9000) + 1000}"


def password_expired(db: Session, user: User) -> bool:
    days = int(cfg(db)["password_expiry_days"] or 0)
    changed = user.password_changed_at or user.created_at
    return bool(days) and changed is not None and changed < datetime.utcnow() - timedelta(days=days)


# ------------------------------------------------------------------ lockout (in the database: survives restarts, shared by all workers)
def is_locked(user: User) -> bool:
    return bool(user.locked_until and user.locked_until > datetime.utcnow())


def register_failure(db: Session, user: User) -> bool:
    c = cfg(db)
    user.failed_logins = (user.failed_logins or 0) + 1
    if user.failed_logins >= int(c["lockout_attempts"]):
        user.locked_until = datetime.utcnow() + timedelta(minutes=int(c["lockout_minutes"]))
        user.failed_logins = 0
        return True
    return False


def register_success(user: User) -> None:
    user.failed_logins, user.locked_until, user.last_login_at = 0, None, datetime.utcnow()


# ------------------------------------------------------------------ office-IP rule
def ip_allowed(ranges: list[str], ip: str | None) -> bool:
    if not ranges:
        return True
    try:
        addr = ipaddress.ip_address(ip or "")
    except ValueError:
        return False
    return any(addr in ipaddress.ip_network(r, strict=False) for r in ranges)


def validate_ranges(ranges: list[str]) -> list[str]:
    out = []
    for r in ranges:
        r = str(r).strip()
        if not r:
            continue
        try:
            out.append(str(ipaddress.ip_network(r, strict=False)))
        except ValueError:
            raise ValueError(f"'{r}' isn't an IP address or range (example: 196.188.0.0/16)")
    return out


def admin_ip_ok(db: Session, user: User, ip: str | None) -> bool:
    return user.role != "admin" or ip_allowed(cfg(db)["admin_ip_allowlist"], ip)


# ------------------------------------------------------------------ what the user must fix before using the platform
def blocker(db: Session, user: User, session: dict | None = None) -> str | None:
    s = session or {}
    if s.get("sso"):          # 8.8: signed in through the identity provider: its password rules apply, not ours
        return None if (s.get("m") or user.mfa_enabled or user.role not in cfg(db)["mfa_required_roles"]) else "mfa_setup"
    if user.must_change_password:
        return "change_password"
    if password_expired(db, user):
        return "password_expired"
    if user.role in cfg(db)["mfa_required_roles"] and not user.mfa_enabled:
        return "mfa_setup"
    return None


def active_admins(db: Session) -> int:
    return db.scalar(select(func.count()).select_from(User).where(User.role == "admin", User.job_role.is_(None), User.active.is_(True))) or 0
