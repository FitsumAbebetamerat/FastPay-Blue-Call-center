"""Tenants (8.4.7): the platform administrator (an administrator of the default tenant) creates and suspends tenants; every
tenant's own administrators then set its branding, time zone, currency, language, hours, holidays, email server, numbers and
carriers on the usual pages, which only ever show their own tenant."""
from __future__ import annotations

import secrets
from datetime import datetime

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import db as dbm
from . import tenants
from .db import get_db
from .models import TENANT, AuditLog, Tenant, User
from .security import audit, current_user, hash_password, require

router = APIRouter(prefix="/api", tags=["tenants"])


def platform_admin(user: User = Depends(require("admin"))) -> User:
    if user.tenant_id != TENANT:
        raise HTTPException(403, "Only the platform administrator manages tenants")
    return user


def _ip(r: Request) -> str | None:
    return r.client.host if r.client else None


@router.get("/tenant")
def my_tenant(user: User = Depends(current_user), db: Session = Depends(get_db)):
    t = db.get(Tenant, user.tenant_id)
    from . import i18n, settings_store
    rg = settings_store.get(db, "regional")
    return {"id": user.tenant_id, "name": t.name if t else user.tenant_id, "domain": t.domain if t else None,
            "currency": rg.get("currency", "USD"), "language": i18n.lang_of(db, user), "languages": i18n.LANGUAGES,
            "platform_admin": user.role == "admin" and user.tenant_id == TENANT}


@router.get("/tenants")
def list_tenants(user: User = Depends(platform_admin), db: Session = Depends(get_db)):
    rows = []
    for t in db.scalars(select(Tenant).order_by(Tenant.id)):
        staff = db.scalar(select(func.count()).select_from(User).where(User.tenant_id == t.id).execution_options(all_tenants=True))
        rows.append({"id": t.id, "name": t.name, "domain": t.domain, "active": t.active, "staff": staff,
                     "created_at": t.created_at.isoformat() + "Z" if t.created_at else None, "default": t.id == TENANT})
    return {"tenants": rows}


@router.post("/tenants")
def create_tenant(request: Request, body: dict = Body(...), user: User = Depends(platform_admin), db: Session = Depends(get_db)):
    """New tenant plus its first administrator, who gets a one-time password (shown once) and must change it at first sign-in."""
    try:
        v = tenants.check(body.get("id", ""), body.get("name", ""), body.get("domain"))
    except ValueError as e:
        raise HTTPException(422, str(e))
    if db.get(Tenant, v["id"]):
        raise HTTPException(409, "That tenant id is taken")
    if v["domain"] and db.scalar(select(Tenant).where(Tenant.domain == v["domain"])):
        raise HTTPException(409, "That domain belongs to another tenant")
    a = body.get("admin") or {}
    uname = (a.get("username") or "").strip().lower()
    if not (3 <= len(uname) <= 80) or not uname.replace(".", "").replace("-", "").replace("_", "").isalnum():
        raise HTTPException(422, "First administrator: user name of 3-80 letters, digits, dots, dashes")
    if db.scalar(select(User).where(User.username == uname).execution_options(all_tenants=True)):
        raise HTTPException(409, "That user name is taken (user names are unique across tenants)")
    db.add(Tenant(id=v["id"], name=v["name"], domain=v["domain"], active=True, created_at=datetime.utcnow()))
    temp = secrets.token_urlsafe(12)
    from . import i18n, regional, settings_store
    zone, cur, lang = body.get("timezone") or "UTC", body.get("currency") or "USD", body.get("language") or "en"
    if not regional.valid_zone(zone) or cur not in tenants.CURRENCIES or lang not in i18n.LANGUAGES:
        raise HTTPException(422, "Check the time zone, currency and language")
    with dbm.as_tenant(db, v["id"]):
        db.add(User(tenant_id=v["id"], username=uname, full_name=(a.get("full_name") or uname)[:120], role="admin", email=(a.get("email") or None),
                    password_hash=hash_password(temp), must_change_password=True, active=True))
        settings_store.put(db, "branding", {"product_name": v["name"], "short_name": v["name"], "company_name": v["name"]}, user.username)
        settings_store.put(db, "regional", {"timezone": zone, "currency": cur, "language": lang}, user.username)
        settings_store.put(db, "security", {"mfa_required_roles": ["admin"]}, user.username)
    audit(db, user, "tenant_created", v["id"], f"{v['name']}; first admin {uname}", _ip(request))
    db.commit()
    return {"id": v["id"], "admin": uname, "one_time_password": temp,
            "note": "Give this password to the tenant's administrator privately. It works once; they choose their own at first sign-in."}


@router.post("/tenants/{tid}")
def update_tenant(tid: str, request: Request, body: dict = Body(...), user: User = Depends(platform_admin), db: Session = Depends(get_db)):
    t = db.get(Tenant, tid)
    if not t:
        raise HTTPException(404, "No such tenant")
    try:
        v = tenants.check(tid, body.get("name", t.name), body.get("domain", t.domain))
    except ValueError as e:
        raise HTTPException(422, str(e))
    if v["domain"] and db.scalar(select(Tenant).where(Tenant.domain == v["domain"], Tenant.id != tid)):
        raise HTTPException(409, "That domain belongs to another tenant")
    if "active" in body:
        if tid == TENANT and not body["active"]:
            raise HTTPException(422, "The default tenant can't be suspended")
        t.active = bool(body["active"])
    t.name, t.domain = v["name"], v["domain"]
    audit(db, user, "tenant_changed", tid, f"name={t.name}, domain={t.domain}, active={t.active}", _ip(request))
    db.commit()
    return {"ok": True}
