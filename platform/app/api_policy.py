"""8.4.7 APIs: calling policy and spend (Admin & API setup), emergency calling (Phone system), notices for leads, and the
emergency alert from the phone server."""
from __future__ import annotations

import re
from datetime import datetime, timedelta

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import db as dbm
from . import dialing, dialing_policy, emergency, settings_store
from .api_v2 import telephony_auth
from .db import get_db
from .models import Notice, OutboundCall, User
from .security import audit, require

router = APIRouter(prefix="/api", tags=["policy"])
LEADS = ("supervisor", "manager", "admin")


def _ip(r: Request) -> str | None:
    return r.client.host if r.client else None


def _people(db: Session) -> dict:
    from . import pbx
    users = list(db.scalars(select(User).where(User.active.is_(True)).order_by(User.username)))
    return {"users": [{"username": u.username, "name": u.full_name, "role": u.role, "department": u.team or ""} for u in users],
            "departments": sorted({(u.team or "").strip() for u in users if (u.team or "").strip()}),
            "queues": [q["name"] for q in pbx.cfg(db)["queues"]], "roles": list(dialing_policy.ROLES)}


# ------------------------------------------------------------------ calling policy and spend
@router.get("/admin/calling-policy")
def get_policy(user: User = Depends(require("admin", "manager")), db: Session = Depends(get_db)):
    return {"policy": dialing_policy.policy(db), "rates": dialing_policy.rates(db), "spend": dialing_policy.burn(db),
            "currency": settings_store.get(db, "regional").get("currency") or "USD", "can_edit": user.role == "admin",
            "countries": {k: v[0] for k, v in dialing.COUNTRIES.items()}, **_people(db)}


@router.post("/admin/calling-policy")
def put_policy(request: Request, body: dict = Body(...), user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    try:
        out = {}
        if "policy" in body:
            out["policy"] = dialing_policy.validate_policy(body["policy"])
        if "rates" in body:
            out["rates"] = dialing_policy.validate_rates(body["rates"])
    except ValueError as e:
        raise HTTPException(422, str(e))
    if "policy" in out:
        old = settings_store.get(db, "dial_policy")
        settings_store.put(db, "dial_policy", out["policy"], user.username)
        audit(db, user, "calling_policy_changed", "dial_policy",
              f"{len(out['policy']['limits'])} limits (was {len(old.get('limits') or [])}); rules: "
              + ", ".join(f"{k} {len(v)}" for k, v in out["policy"]["rules"].items()), _ip(request))
    if "rates" in out:
        settings_store.put(db, "rates", out["rates"], user.username)
        audit(db, user, "rates_changed", "rates", f"{len(out['rates']['list'])} prefixes, default {out['rates']['default_per_min']}", _ip(request))
    db.commit()
    return get_policy(user, db)


@router.get("/admin/calling-policy/check")
def check_number(number: str, username: str, user: User = Depends(require("admin", "manager")), db: Session = Depends(get_db)):
    """What would happen if this person dialled this number now (nothing is dialled or recorded)."""
    from .phone import extension, has_phone
    u = db.scalar(select(User).where(User.username == username))
    if not u or not has_phone(u):
        raise HTTPException(404, "No staff phone for that person")
    sp = db.begin_nested()
    try:
        out = dialing_policy.decide(db, extension(db, u), number)
    finally:
        sp.rollback()
    if out.get("CC_OUT_OK") != "1":
        return {"ok": False, "detail": out.get("CC_OUT_REASON")}
    lim = int(out["CC_OUT_LIMIT"]) // 1000
    return {"ok": True, "number": out["CC_OUT_NUMBER"],
            "detail": f"Allowed: {out['CC_OUT_NUMBER']} via {out['CC_OUT_N']} carrier(s); "
                      + (f"cut after {lim // 60} min {lim % 60} s ({out['CC_OUT_WHY']})." if lim else "no time limit.")}


@router.get("/admin/outbound-calls")
def outbound_calls(days: int = 1, user: User = Depends(require("admin", "manager", "supervisor")), db: Session = Depends(get_db)):
    since = datetime.utcnow() - timedelta(days=max(1, min(days, 31)))
    rows = db.scalars(select(OutboundCall).where(OutboundCall.started_at >= since).order_by(OutboundCall.id.desc()).limit(500))
    return {"calls": [{"id": r.id, "at": r.started_at.isoformat() + "Z", "username": r.username, "number": r.number, "country": r.country,
                       "status": r.status, "reason": r.reason, "billsec": r.billsec, "cost": r.cost, "currency": r.currency, "carrier": r.carrier,
                       "emergency": r.emergency, "max_seconds": r.max_seconds} for r in rows]}


# ------------------------------------------------------------------ emergency calling (Phone system page)
def _em_state(db: Session) -> dict:
    from . import trunks
    return {"config": emergency.cfg(db), "national": emergency.NATIONAL, "always": emergency.ALWAYS,
            "trunks": [{"id": t["id"], "name": t["name"], "country": t.get("country")} for t in trunks.active(db) if t["outbound"]],
            "countries": {k: v[0] for k, v in dialing.COUNTRIES.items()}, "readiness": emergency.readiness(db),
            "users": _people(db)["users"]}


@router.get("/pbx/emergency")
def get_emergency(user: User = Depends(require("admin", "manager")), db: Session = Depends(get_db)):
    return _em_state(db)


@router.post("/pbx/emergency")
def put_emergency(request: Request, value: dict = Body(..., embed=True), user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    from . import trunks
    try:
        new = emergency.validate(value, {t["id"] for t in trunks.stored(db)}, {u.username for u in db.scalars(select(User))})
    except ValueError as e:
        raise HTTPException(422, str(e))
    settings_store.put(db, "emergency", new, user.username)
    audit(db, user, "emergency_changed", "emergency", f"{len(new['locations'])} locations; default {new['default_location']}", _ip(request))
    db.commit()
    return _em_state(db)


@router.get("/pbx/readiness")
def readiness(user: User = Depends(require("admin", "manager")), db: Session = Depends(get_db)):
    items = emergency.readiness(db)
    return {"ready": all(i["ok"] for i in items), "items": items}


@router.post("/telephony/emergency-alert", dependencies=[Depends(telephony_auth)])
def emergency_alert(body: dict = Body(...), db: Session = Depends(get_db)):
    """From the phone server, the moment an emergency number is dialled (fastpay-emergency-alert, in the background)."""
    from .tenants import active_ids
    t = str(body.get("tenant") or "")
    dbm.scope(db, t if t in active_ids(db) else settings_store.TENANT)
    clean = lambda k: re.sub(r"[^A-Za-z0-9._+-]", "", str(body.get(k) or ""))[:64]
    out = emergency.alert(db, clean("ext"), clean("number"), clean("location"), clean("uniqueid"))
    db.commit()
    return out


# ------------------------------------------------------------------ notices (Workspace)
@router.get("/workspace/notices")
def notices(user: User = Depends(require(*LEADS)), db: Session = Depends(get_db)):
    rows = db.scalars(select(Notice).where(Notice.created_at >= datetime.utcnow() - timedelta(days=2),
                                     (Notice.category.is_(None)) | (Notice.category == "alert")).order_by(Notice.id.desc()).limit(50))
    return {"notices": [{"id": n.id, "kind": n.kind, "severity": n.severity, "title": n.title, "body": n.body,
                         "at": n.created_at.isoformat() + "Z", "acknowledged_by": n.acknowledged_by} for n in rows]}


@router.post("/workspace/notices/{nid}/ack")
def ack(nid: int, request: Request, user: User = Depends(require(*LEADS)), db: Session = Depends(get_db)):
    n = db.get(Notice, nid)
    if not n:
        raise HTTPException(404, "No such notice")
    if not n.acknowledged_by:
        n.acknowledged_by, n.acknowledged_at = user.username, datetime.utcnow()
        audit(db, user, "notice_acknowledged", str(nid), n.title[:200], _ip(request))
        db.commit()
    return {"ok": True}


@router.get("/workspace/spend")
def spend(user: User = Depends(require("manager", "admin")), db: Session = Depends(get_db)):
    return dialing_policy.burn(db)
