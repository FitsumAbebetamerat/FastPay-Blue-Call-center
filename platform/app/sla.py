"""Case creation, SLA deadlines on the working calendar, and automatic escalation."""
from __future__ import annotations

import secrets
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import settings_store
from .models import Case, CaseNote


def _cal(db: Session):
    c = settings_store.get(db, "sla")["calendar"]
    from .regional import tz_name
    return ZoneInfo(tz_name(db)), c


def _is_workday(d: date, cal: dict) -> bool:
    return bool(cal["workdays"][d.weekday()]) and d.isoformat() not in set(cal.get("holidays", []))


def _at(d: date, hm: str, tz) -> datetime:
    h, m = map(int, hm.split(":"))
    return datetime(d.year, d.month, d.day, h, m, tzinfo=tz)


def add_business_hours(start_utc: datetime, hours: float, cal: dict, tz) -> datetime:
    """Add working hours to a UTC time, skipping nights, weekends and holidays. Returns naive UTC."""
    t = start_utc.replace(tzinfo=timezone.utc).astimezone(tz)
    remaining = hours * 60
    for _ in range(4000):
        d = t.date()
        if not _is_workday(d, cal):
            t = _at(d + timedelta(days=1), "00:00", tz)
            continue
        s, e = _at(d, cal["start"], tz), _at(d, cal["end"], tz)
        if t < s:
            t = s
        if t >= e:
            t = _at(d + timedelta(days=1), "00:00", tz)
            continue
        avail = (e - t).total_seconds() / 60
        if remaining <= avail:
            return (t + timedelta(minutes=remaining)).astimezone(timezone.utc).replace(tzinfo=None)
        remaining -= avail
        t = _at(d + timedelta(days=1), "00:00", tz)
    raise ValueError("Calendar has no working time")


def deadlines(db: Session, priority: str, opened_utc: datetime) -> dict:
    sla = settings_store.get(db, "sla")
    p = sla["priorities"][priority]
    tz, cal = _cal(db)
    if p["clock"] == "24x7":
        total_h = p["days"] * 24
        due = opened_utc + timedelta(hours=total_h)
        esc = opened_utc + timedelta(hours=total_h * p["escalate_pct"] / 100)
        resp = opened_utc + timedelta(hours=p["response_h"])
    else:
        hpd = (_at(date.today(), cal["end"], tz) - _at(date.today(), cal["start"], tz)).total_seconds() / 3600
        total_h = p["days"] * hpd
        due = add_business_hours(opened_utc, total_h, cal, tz)
        esc = add_business_hours(opened_utc, total_h * p["escalate_pct"] / 100, cal, tz)
        resp = add_business_hours(opened_utc, p["response_h"], cal, tz)
    return {"due": due, "escalate_at": esc, "first_response_by": resp, "escalate_to": p["escalate_to"]}


def new_case_id() -> str:
    return "CASE-" + secrets.token_hex(3).upper()


def create_case(db: Session, category: str, *, customer_id: str | None, created_by: str, description: str,
                transfer_ref: str | None = None, priority: str | None = None, source_call_id: int | None = None,
                assignee_id: int | None = None, now: datetime | None = None) -> Case:
    sla = settings_store.get(db, "sla")
    pri = priority or sla["category_priority"].get(category, "P3")
    dept = sla["category_department"].get(category, "Customer Service")
    now = now or datetime.utcnow()
    d = deadlines(db, pri, now)
    c = Case(id=new_case_id(), customer_id=customer_id, category=category, priority=pri, status="open", department=dept,
             assignee_id=assignee_id, transfer_ref=transfer_ref, source_call_id=source_call_id, opened_at=now, due_at=d["due"])
    db.add(c)
    db.flush()
    db.add(CaseNote(case_id=c.id, author=created_by, kind="status", text=f"Opened: {description[:1000]}"))
    return c


def open_case_exists(db: Session, category: str, customer_id: str) -> Case | None:
    return db.scalar(select(Case).where(Case.category == category, Case.customer_id == customer_id, Case.resolved_at.is_(None)))


def run_escalations(db: Session, now: datetime | None = None) -> dict:
    """Escalate open cases past their escalation point; mark breaches. Safe to run repeatedly (every few minutes)."""
    now = now or datetime.utcnow()
    escalated = breached = 0
    for c in db.scalars(select(Case).where(Case.resolved_at.is_(None))):
        d = deadlines(db, c.priority, c.opened_at)
        if c.status not in ("escalated",) and now >= d["escalate_at"]:
            c.status = "escalated"
            db.add(CaseNote(case_id=c.id, author="system", kind="escalation", text=f"Escalated to {d['escalate_to']}: {c.priority} SLA {int(settings_store.get(db, 'sla')['priorities'][c.priority]['escalate_pct'])}% used."))
            escalated += 1
        if now >= c.due_at and not db.scalar(select(CaseNote.id).where(CaseNote.case_id == c.id, CaseNote.kind == "escalation", CaseNote.text.like("SLA breached%"))):
            db.add(CaseNote(case_id=c.id, author="system", kind="escalation", text=f"SLA breached at {c.due_at.isoformat(timespec='minutes')} UTC."))
            breached += 1
    return {"escalated": escalated, "breached": breached}
