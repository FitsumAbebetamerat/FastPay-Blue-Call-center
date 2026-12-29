"""9.2: data protection (/api/privacy): customers' data requests, legal holds, retention rules, the record of processing;
and complaint insights (/api/privacy/insights is shared with supervisors through /api/complaints)."""
from __future__ import annotations

import csv
import io

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import complaints, privacy, retention, settings_store
from .db import get_db
from .models import CrmFile, Customer, DataRequest, LegalHold, User
from .security import audit, client_ip, current_user, require

router = APIRouter(prefix="/api/privacy")
insights = APIRouter(prefix="/api/complaints")
DPO = require("compliance", "admin")
VIEW = require("compliance", "admin", "auditor")


def _req(db: Session, rid: str) -> DataRequest:
    r = db.get(DataRequest, rid)
    if r is None:
        raise HTTPException(404, "No such request")
    return r


def _r(e: Exception):
    raise HTTPException(422, str(e))


@router.get("/requests")
def requests(status: str | None = None, user: User = Depends(VIEW), db: Session = Depends(get_db)):
    st = select(DataRequest).order_by(DataRequest.due_at)
    if status == "open":
        st = st.where(DataRequest.status.notin_(("completed", "refused")))
    elif status:
        st = st.where(DataRequest.status == status)
    rows = [privacy.as_dict(db, r) for r in db.scalars(st.limit(500))]
    return {"requests": rows, "kinds": privacy.KINDS, "correctable": list(privacy.CORRECTABLE),
            "open": sum(1 for r in rows if r["status"] not in ("completed", "refused")), "overdue": sum(1 for r in rows if r["overdue"])}


@router.post("/requests")
def new_request(request: Request, kind: str = Body(...), customer_id: str | None = Body(None), requester: str | None = Body(None),
                details: str | None = Body(None), channel: str = Body("phone"), corrections: dict | None = Body(None),
                user: User = Depends(require("compliance", "admin", "supervisor", "manager", "agent")), db: Session = Depends(get_db)):
    """Any staff member who takes such a request records it; compliance handles it."""
    try:
        r = privacy.receive(db, kind, user.username, customer_id, requester, details, channel, corrections)
    except privacy.Refused as e:
        _r(e)
    audit(db, user, "data_request_received", r.id, f"{kind} {customer_id or requester}", client_ip(request))
    db.commit()
    return privacy.as_dict(db, r)


@router.get("/requests/{rid}")
def request_detail(rid: str, user: User = Depends(VIEW), db: Session = Depends(get_db)):
    return privacy.as_dict(db, _req(db, rid))


@router.post("/requests/{rid}/{step}")
def step(rid: str, step: str, request: Request, how: str = Body(""), customer_id: str | None = Body(None), reason: str = Body(""),
         outcome: str = Body(""), user: User = Depends(DPO), db: Session = Depends(get_db)):
    r = _req(db, rid)
    try:
        if step == "verify":
            privacy.verify(db, r, user.username, how, customer_id)
        elif step == "extend":
            privacy.extend(db, r, user.username, reason)
        elif step == "prepare":
            privacy.prepare(db, r, user.username)
        elif step == "approve":
            privacy.approve(db, r, user.username, outcome)
        elif step == "refuse":
            privacy.refuse(db, r, user.username, reason)
        else:
            raise HTTPException(404, "Steps: verify, extend, prepare, approve, refuse")
    except privacy.Refused as e:
        _r(e)
    audit(db, user, f"data_request_{step}", r.id, (reason or how or outcome)[:200], client_ip(request))
    db.commit()
    return privacy.as_dict(db, r)


@router.get("/requests/{rid}/copy")
def download_copy(rid: str, request: Request, user: User = Depends(DPO), db: Session = Depends(get_db)):
    r = _req(db, rid)
    f = db.get(CrmFile, r.export_file) if r.export_file else None
    if f is None or f.deleted_at:
        raise HTTPException(404, "No copy prepared")
    if privacy.cfg(db)["four_eyes"] and r.status not in ("completed",):
        raise HTTPException(409, "The copy is released after a second person approves the request")
    from . import crm
    data = crm.read_file(f)
    audit(db, user, "data_request_copy_downloaded", r.id, f"{f.size} bytes", client_ip(request))
    db.commit()
    return Response(data, media_type="application/json", headers={"Content-Disposition": f'attachment; filename="{f.filename}"'})


# ---------------------------------------------------------------- legal holds
@router.get("/holds")
def holds(user: User = Depends(VIEW), db: Session = Depends(get_db)):
    return {"holds": [{"id": h.id, "scope": h.scope, "ref": h.ref, "reason": h.reason, "by": h.by, "at": h.at.isoformat(timespec="minutes"),
                       "released_at": h.released_at.isoformat(timespec="minutes") if h.released_at else None, "released_by": h.released_by}
                      for h in db.scalars(select(LegalHold).order_by(LegalHold.released_at.is_not(None), LegalHold.id.desc()).limit(500))]}


@router.post("/holds")
def new_hold(request: Request, scope: str = Body(...), ref: str = Body(...), reason: str = Body(...), user: User = Depends(DPO), db: Session = Depends(get_db)):
    try:
        h = privacy.hold(db, scope, ref.strip(), reason, user.username)
    except privacy.Refused as e:
        _r(e)
    audit(db, user, "legal_hold_placed", f"{scope}:{ref}", reason[:200], client_ip(request))
    db.commit()
    return {"id": h.id}


@router.post("/holds/{hid}/release")
def release_hold(hid: int, request: Request, user: User = Depends(DPO), db: Session = Depends(get_db)):
    h = db.get(LegalHold, hid)
    if h is None:
        raise HTTPException(404, "No such hold")
    try:
        privacy.release(db, h, user.username)
    except privacy.Refused as e:
        _r(e)
    audit(db, user, "legal_hold_released", f"{h.scope}:{h.ref}", "", client_ip(request))
    db.commit()
    return {"ok": True}


# ---------------------------------------------------------------- retention, settings, register
@router.get("/retention")
def get_retention(user: User = Depends(VIEW), db: Session = Depends(get_db)):
    from . import recordings
    return {"value": retention.cfg(db), "labels": retention.LABELS, "minimum": retention.MIN_DAYS, "recordings_days": recordings.keep_days(db),
            "messages_days": settings_store.get(db, "messaging")["retention_days"], "can_edit": user.role in ("compliance", "admin") and user.job_role != "auditor"}


@router.post("/retention")
def save_retention(request: Request, value: dict = Body(..., embed=True), user: User = Depends(DPO), db: Session = Depends(get_db)):
    try:
        v = retention.check({**retention.cfg(db), **value})
    except ValueError as e:
        _r(e)
    settings_store.put(db, "retention", v, user.username)
    audit(db, user, "setting_changed", "retention", str(v), client_ip(request))
    db.commit()
    return {"value": v}


@router.get("/settings")
def get_settings_(user: User = Depends(VIEW), db: Session = Depends(get_db)):
    return {"value": privacy.cfg(db), "complaints": complaints.cfg(db)}


@router.post("/settings")
def save_settings(request: Request, value: dict | None = Body(None), complaints_: dict | None = Body(None, alias="complaints"),
                  user: User = Depends(DPO), db: Session = Depends(get_db)):
    if value is not None:
        v = {**privacy.cfg(db), **value}
        try:
            v["response_days"], v["extension_days"], v["aml_keep_years"] = int(v["response_days"]), int(v["extension_days"]), int(v["aml_keep_years"])
            v["four_eyes"] = bool(v["four_eyes"])
        except (KeyError, TypeError, ValueError):
            raise HTTPException(422, "Numbers for days and years")
        if not (1 <= v["response_days"] <= 90 and 0 <= v["extension_days"] <= 90 and 1 <= v["aml_keep_years"] <= 30):
            raise HTTPException(422, "Answer within 1-90 days; extension 0-90 days; AML records 1-30 years")
        v["controller"], v["dpo_contact"] = str(v.get("controller") or "FastPay")[:120], str(v.get("dpo_contact") or "")[:200]
        settings_store.put(db, "privacy", v, user.username)
    if complaints_ is not None:
        v = {**complaints.cfg(db), **complaints_}
        try:
            v = {"repeat_count": int(v["repeat_count"]), "repeat_days": int(v["repeat_days"]), "raise_priority": bool(v["raise_priority"]),
                 "alert_angry": bool(v["alert_angry"])}
        except (KeyError, TypeError, ValueError):
            raise HTTPException(422, "Numbers for complaints and days")
        if not (2 <= v["repeat_count"] <= 20 and 1 <= v["repeat_days"] <= 365):
            raise HTTPException(422, "Repeat complaints: 2-20 within 1-365 days")
        settings_store.put(db, "complaints", v, user.username)
    audit(db, user, "setting_changed", "privacy", "", client_ip(request))
    db.commit()
    return get_settings_(user, db)


@router.get("/register")
def register(user: User = Depends(VIEW), db: Session = Depends(get_db)):
    return {"rows": privacy.register(db), "controller": privacy.cfg(db)["controller"], "dpo_contact": privacy.cfg(db)["dpo_contact"]}


@router.get("/register.csv")
def register_csv(request: Request, user: User = Depends(VIEW), db: Session = Depends(get_db)):
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["Data", "Purpose", "Legal basis", "Kept", "Where", "Shared with"])
    for r in privacy.register(db):
        w.writerow([r["data"], r["purpose"], r["basis"], r["kept"], r["where"], r["shared"]])
    audit(db, user, "processing_register_exported", "privacy", "", client_ip(request))
    db.commit()
    return Response(out.getvalue(), media_type="text/csv", headers={"Content-Disposition": 'attachment; filename="record-of-processing.csv"'})


# ---------------------------------------------------------------- complaint insights (supervisors and managers too)
@insights.get("")
def complaint_insights(user: User = Depends(require("supervisor", "manager", "admin", "compliance", "auditor")), db: Session = Depends(get_db)):
    rows = complaints.repeat_complainants(db)
    for r in rows:
        c = db.get(Customer, r["customer_id"])
        r["name"] = c.full_name if c else r["customer_id"]
    return {"repeat": rows, "trends": complaints.trends(db), "rules": complaints.cfg(db)}
