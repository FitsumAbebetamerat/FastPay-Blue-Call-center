"""Staff access control APIs: each person's own account (password, two-step sign-in, sessions) and the administrators'
staff management (add, roles, disable, reset, unlock) plus the security policy. Every change is written to the audit log."""
from __future__ import annotations

import io
import os
import re
from datetime import datetime, timedelta

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import access, phone, roles, settings_store
from .config import Settings, get_settings
from .db import get_db
from .models import AuditLog, User
from . import roles
from .security import COOKIE, ROLES, audit, client_ip, current_user, make_session, require, verify_password
from . import secrets_service as _sv

router = APIRouter(prefix="/api")


def _cookie(resp: JSONResponse, user: User, s: Settings, db: Session, mfa: bool) -> JSONResponse:
    resp.set_cookie(COOKIE, make_session(user, s, db, mfa=mfa), httponly=True, samesite="strict", secure=s.cookie_secure or s.environment != "development",
                    max_age=int(access.cfg(db)["absolute_hours"]) * 3600, path="/")
    return resp


def _mfa_in_session(request: Request) -> bool:
    return bool(getattr(request.state, "session", {}).get("m"))


# ================================================================== my account
@router.get("/account")
def my_account(user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = access.cfg(db)
    changed = user.password_changed_at or user.created_at
    days = int(c["password_expiry_days"] or 0)
    logins = [{"at": a.at.isoformat(timespec="minutes"), "action": a.action, "ip": a.ip, "detail": a.detail}
              for a in db.scalars(select(AuditLog).where(AuditLog.username == user.username, AuditLog.action.in_(
                  ["login", "logout", "login_failed", "mfa_failed", "account_locked", "login_refused_ip", "signed_out_everywhere", "password_changed"]))
                  .order_by(AuditLog.at.desc()).limit(12))]
    return {"username": user.username, "name": user.full_name, "role": user.role, "blocker": access.blocker(db, user),
            "mfa": {"enabled": user.mfa_enabled, "required": user.role in c["mfa_required_roles"]},
            "password": {"changed_at": changed.isoformat(timespec="minutes") if changed else None,
                         "expires_at": (changed + timedelta(days=days)).date().isoformat() if changed and days else None,
                         "min_length": c["password_min_length"], "history": c["password_history"]},
            "session": {"idle_minutes": c["idle_minutes"], "absolute_hours": c["absolute_hours"]}, "recent": logins}


@router.post("/account/password")
def change_password(request: Request, current: str = Body(...), new: str = Body(...), user: User = Depends(current_user),
                    db: Session = Depends(get_db), s: Settings = Depends(get_settings)):
    if not verify_password(current, user.password_hash):
        audit(db, user, "password_change_failed", ip=client_ip(request))
        db.commit()
        raise HTTPException(422, "Your current password isn't right.")
    problem = access.password_problem(db, user, new)
    if problem:
        raise HTTPException(422, problem)
    access.set_password(db, user, new)
    user.session_version = (user.session_version or 0) + 1  # other sessions end; this one is renewed below
    audit(db, user, "password_changed", detail="by the user; other sessions signed out", ip=client_ip(request))
    db.commit()
    return _cookie(JSONResponse({"ok": True, "message": "Password changed. You were signed out everywhere else."}), user, s, db, _mfa_in_session(request))


@router.post("/account/mfa/setup")
def mfa_setup(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db), s: Settings = Depends(get_settings)):
    import segno
    if user.mfa_enabled:
        raise HTTPException(409, "Two-step sign-in is already on. Turn it off first to move it to a new phone.")
    secret = access.new_totp_secret()
    user.mfa_secret = access.seal(secret, _sv.secret("platform/secret-key", "api_access"))
    db.commit()
    uri = access.otpauth_uri(secret, user.username, f"{s.company_name} Contact Center")
    buf = io.BytesIO()
    segno.make(uri, error="m").save(buf, kind="svg", scale=5, border=2, dark="#111827", xmldecl=False, svgns=True, title="QR code for your authenticator app")
    return {"qr_svg": buf.getvalue().decode(), "secret": " ".join(secret[i:i + 4] for i in range(0, len(secret), 4)), "uri": uri}


@router.post("/account/mfa/confirm")
def mfa_confirm(request: Request, code: str = Body(..., embed=True), user: User = Depends(current_user), db: Session = Depends(get_db),
                s: Settings = Depends(get_settings)):
    if user.mfa_enabled or not user.mfa_secret:
        raise HTTPException(409, "Start the setup first.")
    step = access.check_totp(_sv.unseal("users/mfa/seed", user.mfa_secret, lambda t: access.unseal(t, _sv.secret("platform/secret-key", "two-step sign-in")), "two-step sign-in"), code, None)
    if step is None:
        raise HTTPException(422, "That code didn't match. Check the time on your phone and try the next code.")
    user.mfa_enabled, user.mfa_last_step = True, step
    audit(db, user, "mfa_enabled", ip=client_ip(request))
    db.commit()
    return _cookie(JSONResponse({"ok": True, "message": "Two-step sign-in is on. You'll need a code every time you sign in."}), user, s, db, True)


@router.post("/account/mfa/disable")
def mfa_disable(request: Request, code: str = Body(..., embed=True), user: User = Depends(current_user), db: Session = Depends(get_db),
                s: Settings = Depends(get_settings)):
    if user.role in access.cfg(db)["mfa_required_roles"]:
        raise HTTPException(403, "Your role must use two-step sign-in. An administrator can reset it if you change phones.")
    if not user.mfa_enabled:
        raise HTTPException(409, "Two-step sign-in is already off.")
    step = access.check_totp(_sv.unseal("users/mfa/seed", user.mfa_secret, lambda t: access.unseal(t, _sv.secret("platform/secret-key", "two-step sign-in")), "two-step sign-in"), code, user.mfa_last_step)
    if step is None:
        raise HTTPException(422, "That code didn't match.")
    user.mfa_enabled, user.mfa_secret, user.mfa_last_step = False, None, None
    audit(db, user, "mfa_disabled", detail="by the user", ip=client_ip(request))
    db.commit()
    return {"ok": True}


@router.post("/account/signout-everywhere")
def signout_everywhere(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db), s: Settings = Depends(get_settings)):
    user.session_version = (user.session_version or 0) + 1
    audit(db, user, "signed_out_everywhere", detail="by the user", ip=client_ip(request))
    db.commit()
    return _cookie(JSONResponse({"ok": True, "message": "Signed out on every other device. You're still signed in here."}), user, s, db, _mfa_in_session(request))


# ================================================================== administrators: staff
def _row(db: Session, u: User) -> dict:
    c = access.cfg(db)
    changed = u.password_changed_at or u.created_at
    return {"id": u.id, "username": u.username, "name": u.full_name, "role": roles.profile_name(u), "base_role": u.role,
            "role_label": roles.label(u), "sso": bool(u.sso_subject), "active": u.active, "team": u.team, "languages": u.languages, "email": u.email or "",
            "extension": str(int(settings_store.get(db, "telephony")["extension_base"]) + u.id),
            "phone": (u.phone_type or "browser") if u.role in phone.PHONE_ROLES else None,
            "last_login": u.last_login_at.isoformat(timespec="minutes") if u.last_login_at else None,
            "locked": access.is_locked(u), "locked_until": u.locked_until.isoformat(timespec="minutes") if access.is_locked(u) else None,
            "mfa": u.mfa_enabled, "mfa_required": u.role in c["mfa_required_roles"], "must_change_password": u.must_change_password,
            "password_expired": access.password_expired(db, u), "password_age_days": (datetime.utcnow() - changed).days if changed else None}


def _target(db: Session, uid: int, me: User, allow_self: bool = False) -> User:
    u = db.get(User, uid)
    if not u:
        raise HTTPException(404, "No such person")
    if u.id == me.id and not allow_self:
        raise HTTPException(422, "Use My account for your own account.")
    return u


def _keep_an_admin(db: Session, u: User, leaving: bool):
    if leaving and u.role == "admin" and not u.job_role and u.active and access.active_admins(db) <= 1:
        raise HTTPException(422, "There must always be at least one active administrator.")


@router.get("/admin/users")
def list_staff(user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    return {"users": [_row(db, u) for u in db.scalars(select(User).order_by(User.active.desc(), User.role, User.full_name))], "roles": list(roles.NAMES),
            "role_labels": {k: v["label"] for k, v in roles.PROFILES.items()}, "base_roles": list(ROLES), "me": user.id}


def _may_grant(me: User, name: str, target: User | None = None) -> None:
    """Only a system administrator gives or takes away administrator-level roles (a security administrator manages the rest)."""
    admin_level = roles.PROFILES.get(name, {}).get("base") == "admin" or (target is not None and target.role == "admin")
    if admin_level and roles.profile_name(me) != "admin":
        raise HTTPException(403, "Only a system administrator can give or remove administrator roles.")


@router.post("/admin/users")
def add_staff(request: Request, username: str = Body(...), full_name: str = Body(..., min_length=2, max_length=120), role: str = Body(...),
              languages: str = Body("", max_length=120), team: str = Body("", max_length=60), email: str = Body("", max_length=254),
              user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    username = username.strip().lower()
    email = _email_ok(db, email, None)
    if not re.fullmatch(r"[a-z0-9._-]{3,40}", username):
        raise HTTPException(422, "Username: 3-40 characters, letters, digits, dot, dash or underscore.")
    base, job = roles.split(role)
    _may_grant(user, role)
    if db.scalar(select(User).where(User.username == username)):
        raise HTTPException(409, f"{username} already exists.")
    temp = access.temp_password()
    u = User(username=username, full_name=full_name.strip(), role=base, job_role=job, languages=languages.strip() or None, team=team.strip() or None,
             email=email, password_hash="", status="offline" if base == "agent" else "available")
    db.add(u)
    access.set_password(db, u, temp, must_change=True)
    db.flush()
    audit(db, user, "user_created", username, role, client_ip(request))
    db.commit()
    return {"user": _row(db, u), "temporary_password": temp,
            "note": "Give this password to the person privately. It's shown once and must be changed at first sign-in."}


def _email_ok(db: Session, email: str, uid: int | None) -> str | None:
    from .mailer import EMAIL_RE
    email = (email or "").strip()
    if not email:
        return None
    if not EMAIL_RE.match(email):
        raise HTTPException(422, "Email: not an email address")
    other = db.scalar(select(User).where(func.lower(User.email) == email.lower()))
    if other and other.id != uid:
        raise HTTPException(409, f"{email} already belongs to {other.username}: each person needs their own address (it's used for password reset).")
    return email


@router.post("/admin/users/{uid}/email")
def set_email(uid: int, request: Request, email: str = Body(..., embed=True, max_length=254), user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    """The person's own work email: voicemail and missed-call emails, password reset. Administrators only."""
    u = db.get(User, uid)
    if not u:
        raise HTTPException(404, "No such person")
    old = u.email or ""
    u.email = _email_ok(db, email, u.id)
    audit(db, user, "user_email_changed", u.username, f"{old or '(none)'} -> {u.email or '(none)'}", client_ip(request))
    db.commit()
    return {"user": _row(db, u)}


@router.post("/admin/users/{uid}/role")
def set_role(uid: int, request: Request, role: str = Body(..., embed=True), user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    u = _target(db, uid, user)
    base, job = roles.split(role)
    _may_grant(user, role, u)
    _keep_an_admin(db, u, leaving=role != "admin")
    old = roles.profile_name(u)
    u.role, u.job_role = base, job
    u.session_version = (u.session_version or 0) + 1  # new role takes effect at their next sign-in
    audit(db, user, "role_changed", u.username, f"{old} -> {role}", client_ip(request))
    db.commit()
    return _row(db, u)


@router.post("/admin/users/{uid}/active")
def set_active(uid: int, request: Request, active: bool = Body(..., embed=True), user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    u = _target(db, uid, user)
    _keep_an_admin(db, u, leaving=not active)
    u.active = active
    if not active:
        u.session_version = (u.session_version or 0) + 1
        u.status = "offline"
    audit(db, user, "user_enabled" if active else "user_disabled", u.username, ip=client_ip(request))
    db.commit()
    return _row(db, u)


@router.post("/admin/users/{uid}/reset-password")
def admin_reset_password(uid: int, request: Request, user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    u = _target(db, uid, user)
    temp = access.temp_password()
    access.set_password(db, u, temp, must_change=True)
    u.session_version = (u.session_version or 0) + 1
    u.locked_until, u.failed_logins = None, 0
    audit(db, user, "password_reset", u.username, "temporary password issued; sessions signed out", client_ip(request))
    db.commit()
    return {"user": _row(db, u), "temporary_password": temp}


@router.post("/admin/users/{uid}/unlock")
def unlock(uid: int, request: Request, user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    u = _target(db, uid, user)
    u.locked_until, u.failed_logins = None, 0
    audit(db, user, "account_unlocked", u.username, ip=client_ip(request))
    db.commit()
    return _row(db, u)


@router.post("/admin/users/{uid}/reset-mfa")
def reset_mfa(uid: int, request: Request, user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    u = _target(db, uid, user)
    u.mfa_enabled, u.mfa_secret, u.mfa_last_step = False, None, None
    u.session_version = (u.session_version or 0) + 1
    audit(db, user, "mfa_reset", u.username, "they set it up again at next sign-in", client_ip(request))
    db.commit()
    return _row(db, u)


@router.post("/admin/users/{uid}/signout")
def force_signout(uid: int, request: Request, user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    u = _target(db, uid, user)
    u.session_version = (u.session_version or 0) + 1
    audit(db, user, "signed_out_everywhere", u.username, "by an administrator", client_ip(request))
    db.commit()
    return _row(db, u)


# ================================================================== administrators: security policy
@router.get("/admin/security")
def get_security(request: Request, user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    return {"value": access.cfg(db), "your_ip": client_ip(request)}


@router.post("/admin/security")
def put_security(request: Request, value: dict = Body(..., embed=True), user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    base = settings_store.DEFAULTS["security"]
    clean: dict = {}
    for k, v in value.items():
        if k not in base or k == "note":
            raise HTTPException(422, f"Unknown setting: {k}")
        clean[k] = v
    limits = {"idle_minutes": (5, 240), "absolute_hours": (1, 24), "password_min_length": (10, 64), "password_expiry_days": (0, 365),
              "password_history": (1, 24), "lockout_attempts": (3, 20), "lockout_minutes": (5, 1440)}
    for k, (lo, hi) in limits.items():
        if k in clean:
            try:
                clean[k] = int(clean[k])
            except (TypeError, ValueError):
                raise HTTPException(422, f"{k} must be a whole number")
            if not lo <= clean[k] <= hi:
                raise HTTPException(422, f"{k} must be between {lo} and {hi}")
    if "mfa_required_roles" in clean:
        roles = list(clean["mfa_required_roles"])
        if any(r not in ROLES for r in roles):
            raise HTTPException(422, "Unknown role in mfa_required_roles")
        if "admin" not in roles:
            raise HTTPException(422, "Administrators must always use two-step sign-in.")
        clean["mfa_required_roles"] = roles
    if "admin_ip_allowlist" in clean:
        try:
            clean["admin_ip_allowlist"] = access.validate_ranges(list(clean["admin_ip_allowlist"]))
        except ValueError as e:
            raise HTTPException(422, str(e))
        if not access.ip_allowed(clean["admin_ip_allowlist"], client_ip(request)):
            raise HTTPException(422, f"Your own address ({client_ip(request)}) isn't in the list: saving would lock you out.")
    settings_store.put(db, "security", clean, user.username)
    audit(db, user, "security_settings_changed", "security", ", ".join(f"{k}={v}" for k, v in clean.items())[:500], client_ip(request))
    db.commit()
    return {"value": access.cfg(db)}


# ------------------------------------------------------------------ staff phones (FastCC)
@router.post("/admin/users/{uid}/phone")
def set_phone(uid: int, request: Request, phone_type: str = Body(..., embed=True), user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    """browser = phone in the agent page; desk = desk phone or softphone app; none = no phone. The PBX picks it up at its next sync."""
    if phone_type not in ("browser", "desk", "none"):
        raise HTTPException(422, "phone_type must be browser, desk or none")
    u = _target(db, uid, user, allow_self=True)
    if u.role not in phone.PHONE_ROLES:
        raise HTTPException(422, "This role has no phone")
    old, u.phone_type = u.phone_type, phone_type
    audit(db, user, "phone_type", u.username, f"{old} -> {phone_type}", request.client.host if request.client else None)
    db.commit()
    return _row(db, u)


@router.post("/admin/users/{uid}/phone-signin")
def desk_phone_signin(uid: int, request: Request, user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    """The sign-in to type into a desk phone or softphone app. Shown to the administrator once per request, audited."""
    u = _target(db, uid, user, allow_self=True)
    if u.role not in phone.PHONE_ROLES or (u.phone_type or "browser") != "desk":
        raise HTTPException(422, "Only for staff with a desk phone or softphone")
    if not phone.configured():
        raise HTTPException(409, "FastCC isn't connected yet (CC_PHONE_SECRET is not set)")
    ext = phone.extension(db, u)
    audit(db, user, "phone_signin_shown", u.username, f"desk phone sign-in for {ext}", request.client.host if request.client else None)
    db.commit()
    return {"extension": ext, "username": ext, "password": phone.sip_password(ext), "server": os.environ.get("CC_PHONE_SERVER", "your FastCC address"),
            "port": 5061, "transport": "TLS", "media_encryption": "SRTP (SDES)", "codecs": "G.722, G.711 u-law"}

