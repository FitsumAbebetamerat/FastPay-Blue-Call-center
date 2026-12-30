"""8.8: single sign-on pages (/auth/sso/...) and its settings (/api/sso, Security page)."""
from __future__ import annotations

from datetime import datetime, timedelta
from urllib.parse import quote

import jwt
from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from . import access, settings_store, sso
from .config import Settings, get_settings
from .db import get_db
from .models import User
from .security import audit, client_ip, host_tenant, require
from . import secrets_service as _sv

router = APIRouter()
COOKIE = "cc_sso"


def redirect_uri(request: Request) -> str:
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    return f"{proto}://{host}/auth/sso/callback"


def _admin(user: User = Depends(require("admin", "security_admin"))) -> User:
    from . import roles
    if roles.profile_name(user) not in ("admin", "security_admin"):
        raise HTTPException(403, "Only a system or security administrator can change sign-in settings.")
    return user


@router.get("/api/sso")
def get_sso(request: Request, user: User = Depends(_admin), db: Session = Depends(get_db)):
    c = sso.cfg(db)
    from . import roles
    return {"value": sso.public(c), "redirect_uri": redirect_uri(request), "issuer": sso.issuer(c), "roles": {k: v["label"] for k, v in roles.PROFILES.items()},
            "providers": {k: v["label"] for k, v in sso.PROVIDERS.items()}}


@router.post("/api/sso")
def save_sso(request: Request, value: dict = Body(..., embed=True), user: User = Depends(_admin), db: Session = Depends(get_db)):
    try:
        c = sso.validate(sso.cfg(db), value)
    except ValueError as e:
        raise HTTPException(422, str(e))
    settings_store.put(db, "sso", c, user.username)
    audit(db, user, "sso_settings_changed", c["provider"], f"enabled={c['enabled']} passwords={c['passwords']} create={c['create_accounts']}", client_ip(request))
    db.commit()
    return {"value": sso.public(c), "message": "Saved." + (" Staff now see the single sign-on button." if c["enabled"] else "")}


@router.post("/api/sso/test")
def test_sso(user: User = Depends(_admin), db: Session = Depends(get_db)):
    c = sso.cfg(db)
    try:
        d = sso.discovery(c)
    except sso.SsoError as e:
        return {"ok": False, "detail": str(e)}
    return {"ok": True, "detail": f"The provider answers: issuer {d['issuer']}. Now try signing in with the button in a private window, "
                                  "keeping this one open in case something needs changing."}


@router.get("/auth/sso/start", include_in_schema=False)
def sso_start(request: Request, next: str = "/", db: Session = Depends(get_db), s: Settings = Depends(get_settings)):
    host_tenant(db, request)
    c = sso.cfg(db)
    if not c["enabled"]:
        return RedirectResponse("/login", 303)
    try:
        url, cookie = sso.start(c, redirect_uri(request), _sv.secret("platform/secret-key", "api_sso"), next)
    except sso.SsoError as e:
        return RedirectResponse(f"/login?error=sso&why={quote(str(e))}", 303)
    resp = RedirectResponse(url, 303)
    resp.set_cookie(COOKIE, cookie, httponly=True, samesite="lax", secure=s.cookie_secure or s.environment != "development", max_age=600, path="/auth/sso")
    return resp


@router.get("/auth/sso/callback", include_in_schema=False)
def sso_callback(request: Request, code: str = "", state: str = "", error: str = "", error_description: str = "",
                 db: Session = Depends(get_db), s: Settings = Depends(get_settings)):
    from .main import _dest, _session_cookie
    from .security import make_session
    host_tenant(db, request)
    ip = client_ip(request)
    c = sso.cfg(db)
    fail = lambda why: RedirectResponse(f"/login?error=sso&why={quote(why[:300])}", 303)   # noqa: E731
    if not c["enabled"]:
        return RedirectResponse("/login", 303)
    if error:
        audit(db, None, "sso_refused_by_provider", error[:80], error_description[:200], ip)
        db.commit()
        return fail("The provider didn't sign you in" + (f": {error_description.splitlines()[0][:160]}" if error_description else f" ({error})."))
    try:
        claims, next_ = sso.finish(c, code, state, request.cookies.get(COOKIE, ""), _sv.secret("platform/secret-key", "api_sso"))
        u = sso.account_for(db, c, claims)
    except sso.SsoError as e:
        audit(db, None, "sso_login_failed", None, str(e)[:200], ip)
        from . import authlog
        authlog.failed("sso", ip)
        db.commit()
        return fail(str(e))
    if access.is_locked(u):
        return RedirectResponse("/login?error=locked", 303)
    if not access.admin_ip_ok(db, u, ip):
        audit(db, u, "login_refused_ip", detail=ip, ip=ip)
        db.commit()
        return RedirectResponse("/login?error=ip", 303)
    if getattr(u, "_sso_created", False):
        audit(db, u, "user_created", u.username, f"single sign-on, role {u.job_role or u.role}", ip)
    if getattr(u, "_sso_role_change", None):
        audit(db, u, "role_changed", u.username, "{} -> {} (provider group)".format(*u._sso_role_change), ip)
        u.session_version = (u.session_version or 0) + 1
    mfa = sso.mfa_from_provider(c, claims)
    if u.mfa_enabled and not mfa:          # FastCC's own two-step code, as after a password
        ticket = jwt.encode({"sub": str(u.id), "sv": u.session_version or 0, "p": "mfa", "sso": True, "exp": datetime.utcnow() + timedelta(minutes=5)},
                            _sv.secret("platform/secret-key", "api_sso"), algorithm="HS256")
        db.commit()
        resp = RedirectResponse(f"/login/mfa?next={quote(_dest(next_, u))}", 303)
        resp.set_cookie("cc_mfa", ticket, httponly=True, samesite="strict", secure=s.cookie_secure or s.environment != "development", max_age=300, path="/login")
        resp.delete_cookie(COOKIE, path="/auth/sso")
        return resp
    access.register_success(u)
    audit(db, u, "login", detail=f"single sign-on ({sso.PROVIDERS[c['provider']]['label']}){', provider MFA' if mfa else ''} {sso.redacted(claims)}", ip=ip)
    db.commit()
    resp = RedirectResponse(_dest(next_, u), 303)
    resp.delete_cookie(COOKIE, path="/auth/sso")
    _session_cookie(resp, make_session(u, s, db, mfa=mfa, sso=True), s, db)
    return resp
