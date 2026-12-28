"""8.6.1: Updates for each person, system issues for administrators, and a customer's recent changes."""
from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import problems, updates
from .db import get_db
from .models import CustomerEvent, SystemIssue, User
from .security import audit, current_user, require

router = APIRouter(prefix="/api")
ISSUES = require("admin", "manager")
STAFF = require("agent", "supervisor", "manager", "admin", "compliance")
FIELD = {"kyc_status": "KYC", "kyc_expiry": "KYC expiry", "account_status": "Account", "risk_level": "Risk level", "sanctions_status": "Sanctions screening",
         "pep_status": "PEP screening", "consent": "Consent", "do_not_call": "Do not call"}


@router.get("/updates")
def my_updates(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return updates.for_user(db, user)


@router.post("/updates/read")
def read(ids: list[int] | None = Body(None, embed=True), user: User = Depends(current_user), db: Session = Depends(get_db)):
    n = updates.mark_read(db, user, ids)
    db.commit()
    return {"marked": n}


def _issue(i: SystemIssue) -> dict:
    p = problems.explain(i.code, i.detail or "", i.ref)
    return {**p, "id": i.id, "key": i.key, "status": i.status, "count": i.count, "first_seen": i.first_seen.isoformat() + "Z", "last_seen": i.last_seen.isoformat() + "Z",
            "resolved_at": i.resolved_at.isoformat() + "Z" if i.resolved_at else None, "resolved_by": i.resolved_by, "context": i.context or {}}


@router.get("/system-issues")
def issues(status: str = "open", user: User = Depends(ISSUES), db: Session = Depends(get_db)):
    q = select(SystemIssue).order_by(SystemIssue.last_seen.desc()).limit(200)
    if status in ("open", "resolved"):
        q = q.where(SystemIssue.status == status)
    rows = [_issue(i) for i in db.scalars(q)]
    sev = {"critical": 0, "warning": 1, "info": 2}
    if status == "open":
        rows.sort(key=lambda r: (sev.get(r["severity"], 3), r["last_seen"]), reverse=False)
    n_open = db.scalar(select(func.count()).select_from(SystemIssue).where(SystemIssue.status == "open")) or 0
    n_crit = db.scalar(select(func.count()).select_from(SystemIssue).where(SystemIssue.status == "open", SystemIssue.severity == "critical")) or 0
    return {"items": rows, "open": n_open, "critical": n_crit, "catalogue": len(problems.C)}


@router.get("/system-issues/catalogue")
def catalogue(user: User = Depends(ISSUES)):
    """Every problem Fast Blue CC can explain, with its causes and fixes (for the runbook)."""
    return [problems.explain(c) for c in problems.C]


@router.post("/system-issues/{iid}/resolve")
def resolve(iid: int, request: Request, note: str = Body("", embed=True, max_length=300), user: User = Depends(ISSUES), db: Session = Depends(get_db)):
    i = db.get(SystemIssue, iid)
    if not i:
        raise HTTPException(404, "That issue no longer exists: reload the list.")
    if i.status != "open":
        raise HTTPException(409, f"Already resolved by {i.resolved_by} at {i.resolved_at:%d %b %H:%M} UTC.")
    problems.resolve(db, i.code, i.key, by=user.full_name or user.username)
    if note:
        i.context = {**(i.context or {}), "note": note[:300]}
    audit(db, user, "issue_resolved", f"{i.code} {i.ref}", note[:200] or None, request.client.host if request.client else None)
    db.commit()
    return _issue(i)


@router.get("/customers/{cid}/events")
def customer_events(cid: str, user: User = Depends(STAFF), db: Session = Depends(get_db)):
    q = select(CustomerEvent).where(CustomerEvent.customer_id == cid).order_by(CustomerEvent.at.desc()).limit(30)
    if user.role not in ("compliance", "admin"):
        q = q.where(CustomerEvent.audience == "staff")             # screening news stays with compliance (no tipping-off)
    out = []
    for e in db.scalars(q):
        title, what, todo = updates.meaning(e.field, e.new)
        out.append({"at": e.at.isoformat() + "Z", "field": FIELD.get(e.field, e.field), "before": e.old, "after": e.new, "by": e.by, "title": title, "what": what, "todo": todo,
                    "recent": e.at >= datetime.utcnow() - timedelta(days=2)})
    return out
