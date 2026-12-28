"""Outbound campaigns API (8.6): campaigns, contact lists, agents' next call and outcomes, do-not-call and consent."""
from __future__ import annotations

import csv
import io
from datetime import datetime

from fastapi import APIRouter, Body, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import campaigns as K
from .db import get_db
from .models import Campaign, CampaignContact, Consent, DoNotCall, User
from .security import audit, require

router = APIRouter(prefix="/api")
MANAGE = require("supervisor", "manager", "admin")
VIEW = require("supervisor", "manager", "admin", "compliance")
WORK = require("agent", "supervisor", "manager", "admin")


def _ip(r: Request) -> str:
    return (r.client.host if r.client else "")[:45]


def _camp(db: Session, cid: int) -> Campaign:
    k = db.get(Campaign, cid)
    if not k:
        raise HTTPException(404, "No such campaign")
    return k


@router.get("/campaigns")
def list_campaigns(user: User = Depends(VIEW), db: Session = Depends(get_db)):
    rows = [K.campaign_json(db, k) for k in db.scalars(select(Campaign).order_by(Campaign.status != "running", Campaign.id.desc()))]
    agents = [{"id": u.id, "name": u.full_name} for u in db.scalars(select(User).where(User.active.is_(True), User.role.in_(("agent", "supervisor"))).order_by(User.full_name))]
    return {"campaigns": rows, "purposes": K.PURPOSES, "modes": K.MODES, "agents": agents, "scripts": K.DEFAULT_SCRIPTS,
            "dnc_count": db.scalar(select(func.count()).select_from(DoNotCall)) or 0, "settings": K.cfg(db)}


@router.post("/campaigns")
def save_campaign(request: Request, value: dict = Body(..., embed=True), user: User = Depends(MANAGE), db: Session = Depends(get_db)):
    k = _camp(db, int(value["id"])) if value.get("id") else None
    try:
        v = K.check(db, value, k)
    except K.Invalid as e:
        raise HTTPException(422, str(e))
    if k is None:
        k = Campaign(created_by=user.username)
        db.add(k)
    elif k.purpose != v["purpose"] and k.status != "draft":
        raise HTTPException(422, "The kind of campaign can't change once it has started")
    for f, x in v.items():
        setattr(k, f, x)
    k.updated_at = datetime.utcnow()
    db.flush()
    audit(db, user, "campaign_saved", k.name, f"{k.purpose} {k.mode}", _ip(request))
    db.commit()
    return K.campaign_json(db, k)


@router.post("/campaigns/{cid}/status")
def set_status(cid: int, request: Request, status: str = Body(..., embed=True), user: User = Depends(MANAGE), db: Session = Depends(get_db)):
    k = _camp(db, cid)
    if status not in ("running", "paused", "finished"):
        raise HTTPException(422, "running, paused or finished")
    if status == "running":
        n = db.scalar(select(func.count()).select_from(CampaignContact).where(CampaignContact.campaign_id == cid, CampaignContact.status == "pending")) or 0
        if not n:
            raise HTTPException(422, "Add contacts before starting the campaign")
        if user.role == "supervisor" and k.purpose == "marketing":
            raise HTTPException(403, "A manager starts marketing campaigns")
    k.status, k.updated_at = status, datetime.utcnow()
    audit(db, user, "campaign_" + status, k.name, None, _ip(request))
    db.commit()
    return K.campaign_json(db, k)


@router.get("/campaigns/{cid}/contacts")
def contacts(cid: int, status: str | None = None, q: str = "", page: int = Query(1, ge=1), user: User = Depends(VIEW), db: Session = Depends(get_db)):
    k = _camp(db, cid)
    s = select(CampaignContact).where(CampaignContact.campaign_id == cid)
    if status:
        s = s.where(CampaignContact.status == status)
    if q:
        like = f"%{q.strip()[:40]}%"
        s = s.where((CampaignContact.name.ilike(like)) | (CampaignContact.phone.like(like)) | (CampaignContact.customer_id.like(like)))
    total = db.scalar(select(func.count()).select_from(s.subquery())) or 0
    names = {u.id: u.full_name for u in db.scalars(select(User))}
    rows = [{"id": c.id, "name": c.name, "phone": c.phone, "customer_id": c.customer_id, "status": c.status, "outcome": K.OUTCOMES.get(c.outcome or "", ("",))[0],
             "attempts": c.attempts, "next_at": c.next_at.isoformat(timespec="minutes") if c.next_at else None, "last_at": c.last_at.isoformat(timespec="minutes") if c.last_at else None,
             "agent": names.get(c.agent_id, ""), "reason": c.skip_reason, "promise": c.promise, "data": {a: b for a, b in (c.data or {}).items() if not a.startswith("_")}}
            for c in db.scalars(s.order_by(CampaignContact.id).offset((page - 1) * 50).limit(50))]
    return {"campaign": K.campaign_json(db, k), "rows": rows, "total": total, "page": page}


@router.post("/campaigns/{cid}/contacts/import")
async def import_contacts(cid: int, request: Request, file: UploadFile = File(...), user: User = Depends(MANAGE), db: Session = Depends(get_db)):
    k = _camp(db, cid)
    raw = await file.read(5_000_001)
    if len(raw) > 5_000_000:
        raise HTTPException(413, "The file is over 5 MB")
    try:
        out = K.import_csv(db, k, raw.decode("utf-8", errors="replace"))
    except K.Invalid as e:
        raise HTTPException(422, str(e))
    audit(db, user, "campaign_import", k.name, str(out), _ip(request))
    db.commit()
    return out


@router.post("/campaigns/{cid}/contacts/kyc")
def kyc_list(cid: int, request: Request, days: int = Body(30, embed=True), user: User = Depends(MANAGE), db: Session = Depends(get_db)):
    k = _camp(db, cid)
    if not 1 <= days <= 180:
        raise HTTPException(422, "1-180 days")
    out = K.kyc_renewal_list(db, k, days)
    audit(db, user, "campaign_import", k.name, f"KYC expiring within {days} days: {out}", _ip(request))
    db.commit()
    return out


@router.post("/campaigns/{cid}/texts")
def send_texts(cid: int, request: Request, user: User = Depends(MANAGE), db: Session = Depends(get_db)):
    k = _camp(db, cid)
    try:
        out = K.send_texts(db, k, user.username)
    except K.Invalid as e:
        raise HTTPException(422, str(e))
    audit(db, user, "campaign_texts", k.name, str(out), _ip(request))
    db.commit()
    return out


@router.get("/campaigns/{cid}/export.csv")
def export(cid: int, request: Request, user: User = Depends(VIEW), db: Session = Depends(get_db)):
    k = _camp(db, cid)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["phone", "name", "customer_id", "status", "outcome", "attempts", "last_call", "promise_amount", "promise_date", "skip_reason", "note"])
    safe = lambda x: ("'" + x) if isinstance(x, str) and x[:1] in "=+-@" else x  # noqa: E731  (spreadsheet formulas)
    for c in db.scalars(select(CampaignContact).where(CampaignContact.campaign_id == cid).order_by(CampaignContact.id)):
        w.writerow([safe(c.phone), safe(c.name or ""), c.customer_id or "", c.status, c.outcome or "", c.attempts, c.last_at.isoformat(timespec="minutes") if c.last_at else "",
                    (c.promise or {}).get("amount", ""), (c.promise or {}).get("date", ""), c.skip_reason or "", safe(c.note or "")])
    audit(db, user, "campaign_export", k.name, None, _ip(request))
    db.commit()
    return Response("\ufeff" + buf.getvalue(), media_type="text/csv", headers={"Content-Disposition": f'attachment; filename="campaign-{cid}.csv"'})


# ------------------------------------------------------------------ agents
@router.get("/campaigns/mine")
def mine(user: User = Depends(WORK), db: Session = Depends(get_db)):
    camps = K.my_campaigns(db, user)
    return {"campaigns": [{"id": k.id, "name": k.name, "purpose_label": K.PURPOSES[k.purpose], "mode": k.mode,
                           "waiting": db.scalar(select(func.count()).select_from(CampaignContact).where(CampaignContact.campaign_id == k.id, CampaignContact.status == "pending")) or 0}
                          for k in camps]}


@router.post("/campaigns/next")
def next_call(campaign_id: int | None = Body(None, embed=True), user: User = Depends(WORK), db: Session = Depends(get_db)):
    c = K.next_contact(db, user, campaign_id)
    db.commit()
    if not c:
        return {"contact": None, "message": "Nobody to call right now: every contact is done, waiting for calling hours, or was skipped by the checks."}
    return {"contact": c}


@router.post("/campaigns/contacts/{ccid}/outcome")
def outcome(ccid: int, request: Request, outcome: str = Body(...), note: str = Body(""), promise: dict | None = Body(None), callback_at: str | None = Body(None),
            user: User = Depends(WORK), db: Session = Depends(get_db)):
    try:
        c = K.record(db, ccid, user, outcome, note, promise, callback_at)
    except LookupError as e:
        raise HTTPException(404, str(e))
    except K.Invalid as e:
        raise HTTPException(422, str(e))
    audit(db, user, "campaign_outcome", str(ccid), outcome, _ip(request))
    db.commit()
    return {"id": c.id, "status": c.status, "next_at": c.next_at.isoformat(timespec="minutes") if c.next_at else None}


# ------------------------------------------------------------------ do-not-call and consent
@router.get("/dnc")
def dnc_list(q: str = "", user: User = Depends(VIEW), db: Session = Depends(get_db)):
    s = select(DoNotCall).order_by(DoNotCall.added_at.desc())
    if q:
        s = s.where(DoNotCall.digits.like(f"%{K.digits(q)[-9:]}%"))
    return [{"id": e.id, "number": "+" + e.digits, "scope": e.scope, "reason": e.reason, "source": e.source, "by": e.added_by,
             "at": e.added_at.isoformat(timespec="minutes"), "expires": e.expires_at.date().isoformat() if e.expires_at else None} for e in db.scalars(s.limit(300))]


@router.post("/dnc")
def dnc_add(request: Request, number: str = Body(...), scope: str = Body("all"), reason: str = Body(""), source: str = Body("customer_request"), days: int | None = Body(None),
            user: User = Depends(WORK), db: Session = Depends(get_db)):
    if source not in ("customer_request", "regulator", "agent", "import"):
        raise HTTPException(422, "source: customer_request, regulator, agent or import")
    try:
        e = K.add_dnc(db, number, scope, reason, source, user.username, days)
    except K.Invalid as ex:
        raise HTTPException(422, str(ex))
    audit(db, user, "dnc_added", "+" + e.digits[:-4] + "****", scope, _ip(request))
    db.commit()
    return {"id": e.id}


@router.delete("/dnc/{eid}")
def dnc_remove(eid: int, request: Request, user: User = Depends(require("manager", "admin", "compliance")), db: Session = Depends(get_db)):
    e = db.get(DoNotCall, eid)
    if not e:
        raise HTTPException(404, "Not on the list")
    db.delete(e)
    audit(db, user, "dnc_removed", "+" + e.digits[:-4] + "****", e.scope, _ip(request))
    db.commit()
    return {"ok": True}


@router.get("/consents")
def consent_list(customer_id: str = "", number: str = "", user: User = Depends(WORK), db: Session = Depends(get_db)):
    s = select(Consent).order_by(Consent.at.desc())
    if customer_id:
        s = s.where(Consent.customer_id == customer_id)
    if number:
        s = s.where(Consent.digits.like(f"%{K.digits(number)[-9:]}"))
    return [{"id": c.id, "customer_id": c.customer_id, "number": ("+" + c.digits) if c.digits else "", "purpose": c.purpose, "channel": c.channel, "status": c.status,
             "source": c.source, "at": c.at.isoformat(timespec="minutes"), "by": c.by} for c in db.scalars(s.limit(300))]


@router.post("/consents")
def consent_add(request: Request, purpose: str = Body(...), status: str = Body(...), customer_id: str = Body(""), number: str = Body(""), source: str = Body(""),
                channel: str = Body("voice"), user: User = Depends(WORK), db: Session = Depends(get_db)):
    if not customer_id and len(K.digits(number)) < 9:
        raise HTTPException(422, "A customer ID or a phone number")
    if channel not in ("voice", "sms", "whatsapp", "email", "any"):
        raise HTTPException(422, "channel: voice, sms, whatsapp, email or any")
    try:
        c = K.set_consent(db, customer_id or None, number or None, purpose, status, source or f"recorded by {user.username}", user.username, channel)
    except K.Invalid as e:
        raise HTTPException(422, str(e))
    audit(db, user, "consent_" + status, customer_id or "number", purpose, _ip(request))
    db.commit()
    return {"id": c.id}


@router.post("/campaigns-settings")
def save_rules(request: Request, value: dict = Body(..., embed=True), user: User = Depends(require("manager", "admin", "compliance")), db: Session = Depends(get_db)):
    from . import settings_store
    new = {}
    for k, lo, hi in (("frequency_cap_per_week", 1, 14), ("min_gap_hours", 0, 72)):
        if k in value:
            try:
                n = int(value[k])
            except (TypeError, ValueError):
                raise HTTPException(422, f"{k}: a whole number")
            if not lo <= n <= hi:
                raise HTTPException(422, f"{k}: {lo}-{hi}")
            new[k] = n
    if "quiet_holidays" in value:
        new["quiet_holidays"] = bool(value["quiet_holidays"])
    settings_store.put(db, "campaigns", new, user.username)
    audit(db, user, "setting_changed", "campaigns", str(new), _ip(request))
    db.commit()
    return K.cfg(db)
