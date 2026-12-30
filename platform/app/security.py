"""Sign-in, sessions, roles and data masking.

Development/UAT: username + password (PBKDF2). Production: put the platform behind your
identity provider (OIDC) at the proxy, or keep passwords with MFA enforced at the proxy.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import jwt
from fastapi import Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import db as dbm
from .config import Settings, get_settings
from .db import get_db
from .models import AuditLog, User
from . import secrets_service as _sv

ROLES = ("agent", "supervisor", "manager", "compliance", "admin", "office")
HOME = {"agent": "/workspace", "supervisor": "/workspace", "manager": "/workspace", "compliance": "/compliance", "admin": "/admin", "office": "/phone"}
# Which pages each role may open
PAGES = {
    "/workspace": {"agent", "supervisor", "manager", "admin"},   # one screen per role: voice, WhatsApp, Telegram, email (8.4.6)
    "/agent": {"agent", "supervisor"},
    "/inbox": {"agent", "supervisor", "manager", "admin"},   # WhatsApp, Telegram and email conversations (8.4.4)
    "/supervisor": {"supervisor", "manager"},
    "/switchboard": {"supervisor", "manager", "admin"},   # 8.4.8 real-time supervision
    "/planning": {"supervisor", "manager", "admin"},
    "/analytics": {"supervisor", "manager", "admin", "compliance"},       # 8.7 analytics dashboard
    "/calls": {"agent", "supervisor", "manager", "admin", "compliance"},   # 8.6.3 calls & recordings (agents: their own calls)
    "/campaigns": {"supervisor", "manager", "admin", "compliance"},   # 8.6 outbound campaigns, do-not-call, consent
    "/ai": {"admin", "compliance", "manager"},            # 8.6 AI agent on every channel and its safety limits
    "/wallboard": {"supervisor", "manager", "admin"},
    "/activity": {"supervisor", "manager", "admin"},     # 8.4.8 call centre activity report
    "/manager": {"manager", "compliance", "supervisor", "admin"},
    "/compliance": {"compliance"},
    "/knowledge": {"agent", "supervisor", "manager", "compliance", "admin"},
    "/ivr": {"admin", "manager", "supervisor"},
    "/admin": {"admin"},
    "/staff": {"admin"},
    "/account": {"agent", "supervisor", "manager", "compliance", "admin", "office"},
    "/phone": {"agent", "supervisor", "manager", "compliance", "office"},
    "/pbx": {"admin", "manager"},          # phone system pages: admin and manager only (decision 1, 23 Dec 2026)
    "/settings": {"admin"},
    "/security": {"admin", "auditor"},
    "/customers": {"agent", "supervisor", "manager", "compliance", "admin"},
    "/extensions": {"admin", "manager", "supervisor", "auditor"},                   # 8.10 extension management
    "/messages": {"agent", "supervisor", "manager", "compliance", "admin", "office"},  # 9.0 staff messaging
    "/meetings": {"agent", "supervisor", "manager", "compliance", "admin", "office"},  # 9.0 video calls and meetings
    "/self-service": {"agent", "supervisor", "manager", "compliance", "admin", "office"},  # 9.1 my schedule, leave, swaps, my quality
    "/quality": {"supervisor", "manager", "admin", "auditor"},
    "/privacy": {"compliance", "admin", "auditor"},                                     # 9.2 data requests, holds, retention                                    # 9.1 evaluations, coaching, satisfaction   # 8.9 CRM: customers and cases              # 8.8 security centre (narrowed: telephony and security administrators)
}
COOKIE = "cc_session"


# ---------- passwords ----------
def hash_password(pw: str) -> str:
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, 310_000)
    return f"pbkdf2_sha256$310000${salt.hex()}${dk.hex()}"


def verify_password(pw: str, stored: str) -> bool:
    try:
        _, it, salt, h = stored.split("$")
        dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), int(it))
        return hmac.compare_digest(dk.hex(), h)
    except (ValueError, TypeError):
        return False


# ---------- login throttling ----------
_fails: dict[str, list[float]] = defaultdict(list)


def too_many_attempts(key: str, limit: int = 5, window: int = 900) -> bool:
    now = time.time()
    _fails[key] = [t for t in _fails[key] if now - t < window]
    return len(_fails[key]) >= limit


def record_failure(key: str) -> None:
    _fails[key].append(time.time())


def clear_failures(key: str) -> None:
    _fails.pop(key, None)


# ---------- sessions ----------
def make_session(user: User, s: Settings, db: Session | None = None, mfa: bool = False, iat: datetime | None = None, sso: bool = False) -> str:
    """Session token: sv = session version (sign out everywhere), m = two-step code entered, la = last activity (idle timeout),
    exp = absolute limit from the security settings."""
    from . import access
    now = datetime.now(timezone.utc)
    iat = iat or now
    hours = int(access.cfg(db)["absolute_hours"]) if db is not None else s.session_hours
    return jwt.encode({"sub": str(user.id), "u": user.username, "r": user.role, "t": user.tenant_id, "sv": user.session_version or 0, "m": bool(mfa), **({"sso": True} if sso else {}),
                       "iat": iat, "la": int(now.timestamp()), "exp": iat + timedelta(hours=hours)},
                      _sv.secret("platform/secret-key", "security"), algorithm="HS256")


def decode_signed(token: str, **kw) -> dict:
    """9.3: a session or link signed with the current platform key or an earlier one (CC_SECRET_KEY_PREVIOUS), so a key
    rotation doesn't sign everyone out at once; new tokens are always signed with the current key."""
    from .secrets_service import sealing
    last: Exception = jwt.InvalidSignatureError("no key")
    for k in sealing.platform_keys("sessions") or [""]:
        try:
            return jwt.decode(token, k, **kw)
        except jwt.InvalidSignatureError as e:
            last = e
    raise last


def client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None


def current_user(request: Request, db: Session = Depends(get_db), s: Settings = Depends(get_settings)) -> User:
    from . import access
    token = request.cookies.get(COOKIE)
    if not token:
        raise HTTPException(401, "Sign in required")
    try:
        data = decode_signed(token, algorithms=["HS256"])
    except jwt.PyJWTError:
        raise HTTPException(401, "Session expired. Sign in again.")
    user = db.get(User, int(data["sub"]), execution_options={"all_tenants": True})
    if not user or not user.active:
        raise HTTPException(401, "Account disabled")
    from .models import Tenant
    tn = db.get(Tenant, user.tenant_id)
    if tn is not None and not tn.active:
        raise HTTPException(401, "This organisation's access is suspended.")
    dbm.scope(db, user.tenant_id)                     # from here on every query sees only this person's tenant (app/db.py)
    if int(data.get("sv", 0)) != (user.session_version or 0):
        raise HTTPException(401, "You were signed out. Sign in again.")
    c = access.cfg(db)
    if time.time() - int(data.get("la", 0)) > int(c["idle_minutes"]) * 60:
        raise HTTPException(401, f"Signed out after {c['idle_minutes']} minutes without activity.")
    if user.mfa_enabled and not data.get("m"):
        raise HTTPException(401, "Two-step sign-in required.")
    if not access.admin_ip_ok(db, user, client_ip(request)):
        raise HTTPException(403, "Admin accounts can only be used from the office network.")
    if request.method in ("POST", "PUT", "PATCH", "DELETE") and not same_origin(request):
        raise HTTPException(403, "Request blocked: not from this site")  # CSRF guard together with SameSite=Strict cookies
    b = access.blocker(db, user, data)
    if b and not request.url.path.startswith(access.ALWAYS_OPEN):
        raise HTTPException(428, {"change_password": "Change your temporary password first.", "password_expired": "Your password has expired. Choose a new one.",
                                  "mfa_setup": "Set up two-step sign-in first."}[b])
    from . import roles
    roles.check_api(user, request)                     # 8.8: narrower roles (telephony admin, auditor, ...)
    request.state.session = data
    db.info["user"] = user.full_name or user.username   # 8.6.1: who changed a customer's status (customer timeline)
    return user


def same_origin(request: Request) -> bool:
    if request.headers.get("x-requested-with") == "cc-web":
        return True
    origin = request.headers.get("origin") or request.headers.get("referer") or ""
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
    return bool(host) and (origin.split("://", 1)[-1].split("/", 1)[0] == host)


def require(*roles: str):
    def dep(user: User = Depends(current_user)) -> User:
        from . import roles as _roles
        if user.role not in roles and _roles.profile_name(user) not in roles:
            raise HTTPException(403, f"Your role ({user.role}) can't do this: it needs {' or '.join(r for r in roles)}. Ask an administrator if your work needs it.")
        return user
    return dep


def audit(db: Session, user: User | None, action: str, target: str | None = None, detail: str | None = None, ip: str | None = None):
    db.add(AuditLog(username=user.username if user else "anonymous", role=user.role if user else "-", action=action, target=target, detail=detail, ip=ip))
    from . import updates                               # 8.6.1: changes that affect other people become updates for them
    updates.on_audit(db, user, action, target, detail)


# ---------- masking ----------
def mask_phone(p: str | None) -> str:
    if not p:
        return ""
    digits = "".join(c for c in p if c.isdigit())
    return f"+{digits[:3]} *** *** {digits[-4:]}" if len(digits) > 7 else "***"


def mask_name(n: str | None) -> str:
    parts = (n or "").split()
    if not parts:
        return ""
    return " ".join([parts[0]] + [p[0] + "." for p in parts[1:]])


def sees_full_pii(user: User) -> bool:
    return user.role in ("compliance",)


def sees_compliance_detail(user: User) -> bool:
    return user.role in ("compliance",)


def find_user(db: Session, username: str) -> User | None:
    """Sign-in: user names are unique across tenants. Scopes the session to the person's tenant when found."""
    u = db.scalar(select(User).where(User.username == username.strip().lower()).execution_options(all_tenants=True))
    if u is not None:
        dbm.scope(db, u.tenant_id)
    return u


def host_tenant(db: Session, request: Request | None) -> str:
    """Pages before sign-in (sign-in, forgotten password): the tenant whose domain this is, else the default tenant."""
    from .models import TENANT, Tenant
    host = ((request.headers.get("host") if request else "") or "").split(":")[0].lower()
    t = db.scalar(select(Tenant).where(Tenant.domain == host)) if host else None
    tid = t.id if t is not None and t.active else TENANT
    dbm.scope(db, tid)
    return tid
