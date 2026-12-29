"""Case creation, SLA deadlines on the working calendar, and automatic escalation."""
from __future__ import annotations

import secrets
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import settings_store
from .models import Case, CaseNote


def zone_name(db: Session) -> str:
    """The working calendar's zone: its own setting if given, else the system zone (System settings > Time zone)."""
    c = settings_store.get(db, "sla")["calendar"]
    from .regional import tz_name
    z = (c.get("timezone") or "").strip()
    if z:
        try:
            ZoneInfo(z)
            return z
        except (KeyError, ValueError):
            pass
    return tz_name(db)


def _cal(db: Session):
    return ZoneInfo(zone_name(db)), settings_store.get(db, "sla")["calendar"]


def _is_workday(d: date, cal: dict) -> bool:
    return bool(cal["workdays"][d.weekday()]) and d.isoformat() not in set(cal.get("holidays", []))


def _at(d: date, hm: str, tz) -> datetime:
    """Local wall time on day d -> aware datetime. A time skipped by a daylight-saving jump becomes the moment after the jump."""
    h, m = map(int, hm.split(":"))
    t = datetime(d.year, d.month, d.day, h, m, tzinfo=tz)
    back = t.astimezone(timezone.utc).astimezone(tz)
    if (back.hour, back.minute) != (h, m):              # in the spring-forward gap: no such local time
        t = back
    return t


def _minutes(hm: str) -> int:
    h, m = map(int, hm.split(":"))
    return h * 60 + m


def day_hours(cal: dict) -> float:
    """Working hours in one working day as configured (a shift past midnight, e.g. 22:00-06:00, counts 8)."""
    span = (_minutes(cal["end"]) - _minutes(cal["start"])) % (24 * 60)
    return (span or 24 * 60) / 60


def windows(d: date, cal: dict, tz) -> list[tuple[datetime, datetime]]:
    """The working window that starts on local day d, as UTC instants (empty on days off and holidays). A shift whose end is at
    or before its start runs past midnight into the next day. Exact across daylight-saving changes: an hour lost or gained
    inside the shift is counted as it really passes."""
    if not _is_workday(d, cal):
        return []
    start = _at(d, cal["start"], tz)
    end_day = d if _minutes(cal["end"]) > _minutes(cal["start"]) else d + timedelta(days=1)
    end = _at(end_day, cal["end"], tz)
    return [(start.astimezone(timezone.utc), end.astimezone(timezone.utc))]


def is_open(t_utc: datetime, cal: dict, tz) -> bool:
    t = t_utc.replace(tzinfo=timezone.utc) if t_utc.tzinfo is None else t_utc.astimezone(timezone.utc)
    d = t.astimezone(tz).date()
    return any(s <= t < e for dd in (d - timedelta(days=1), d) for s, e in windows(dd, cal, tz))


def add_business_hours(start_utc: datetime, hours: float, cal: dict, tz) -> datetime:
    """Add working hours to a UTC time (naive or aware), skipping time off, weekends and holidays. Returns naive UTC.
    All arithmetic is on UTC instants, so the zone's daylight-saving changes and the viewer's zone don't matter."""
    t = start_utc.replace(tzinfo=timezone.utc) if start_utc.tzinfo is None else start_utc.astimezone(timezone.utc)
    remaining = timedelta(hours=hours)
    if remaining <= timedelta(0):
        return t.replace(tzinfo=None)
    d = t.astimezone(tz).date() - timedelta(days=1)       # yesterday's shift may still be running (past midnight)
    for _ in range(4000):
        for s, e in windows(d, cal, tz):
            if e <= t:
                continue
            s = max(s, t)
            avail = e - s
            if remaining <= avail:
                return (s + remaining).replace(tzinfo=None)
            remaining -= avail
            t = e
        d += timedelta(days=1)
    raise ValueError("Calendar has no working time")


def compute(priority: dict, opened_utc: datetime, cal: dict, tz) -> dict:
    """The deadlines for one priority (response_h, days, escalate_pct, clock), as naive UTC."""
    if priority["clock"] == "24x7":
        total_h = priority["days"] * 24
        due = opened_utc + timedelta(hours=total_h)
        esc = opened_utc + timedelta(hours=total_h * priority["escalate_pct"] / 100)
        resp = opened_utc + timedelta(hours=priority["response_h"])
    else:
        total_h = priority["days"] * day_hours(cal)
        due = add_business_hours(opened_utc, total_h, cal, tz)
        esc = add_business_hours(opened_utc, total_h * priority["escalate_pct"] / 100, cal, tz)
        resp = add_business_hours(opened_utc, priority["response_h"], cal, tz)
    return {"due": due, "escalate_at": esc, "first_response_by": resp}


def deadlines(db: Session, priority: str, opened_utc: datetime) -> dict:
    sla = settings_store.get(db, "sla")
    p = sla["priorities"][priority]
    tz, cal = _cal(db)
    return {**compute(p, opened_utc.replace(tzinfo=None) if opened_utc.tzinfo is None else opened_utc.astimezone(timezone.utc).replace(tzinfo=None), cal, tz),
            "escalate_to": p["escalate_to"]}


def check_calendar(c: dict) -> dict:
    """A working calendar as an administrator saves it. A shift may run past midnight (end at or before start, e.g. 22:00-06:00)."""
    import re
    for k in ("start", "end"):
        if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(c.get(k, ""))):
            raise ValueError(f"Working day {k}: a 24-hour time such as 08:00")
    if c["start"] == c["end"]:
        pass                                               # round the clock on working days
    w = c.get("workdays")
    if not (isinstance(w, list) and len(w) == 7 and all(x in (0, 1, True, False) for x in w)):
        raise ValueError("Working days: seven on/off values, Monday first")
    if not any(w):
        raise ValueError("Working days: at least one")
    hol = []
    for h in c.get("holidays") or []:
        try:
            hol.append(date.fromisoformat(str(h)).isoformat())
        except ValueError:
            raise ValueError(f"Holiday {h!r}: a date such as 2026-12-25")
    z = str(c.get("timezone") or "").strip()
    if z:
        try:
            ZoneInfo(z)
        except (KeyError, ValueError):
            raise ValueError(f"Time zone {z!r}: a name such as Africa/Addis_Ababa or America/New_York")
    return {**c, "workdays": [1 if x else 0 for x in w], "holidays": sorted(set(hol)), "timezone": z}


def new_case_id() -> str:
    return "CASE-" + secrets.token_hex(3).upper()


def create_case(db: Session, category: str, *, customer_id: str | None, created_by: str, description: str,
                transfer_ref: str | None = None, priority: str | None = None, source_call_id: int | None = None,
                assignee_id: int | None = None, now: datetime | None = None, subject: str | None = None, channel: str | None = None) -> Case:
    sla = settings_store.get(db, "sla")
    pri = priority or sla["category_priority"].get(category, "P3")
    dept = sla["category_department"].get(category, "Customer Service")
    now = now or datetime.utcnow()
    d = deadlines(db, pri, now)
    c = Case(id=new_case_id(), customer_id=customer_id, category=category, priority=pri, status="assigned" if assignee_id else "new", department=dept,
             assignee_id=assignee_id, transfer_ref=transfer_ref, source_call_id=source_call_id, opened_at=now, due_at=d["due"],
             subject=(subject or description.split("\n")[0])[:200], channel=channel, created_by=created_by, reopened_count=0)
    db.add(c)
    db.flush()
    db.add(CaseNote(case_id=c.id, author=created_by, kind="status", text=f"Opened: {description[:1000]}"))
    return c


def open_case_exists(db: Session, category: str, customer_id: str) -> Case | None:
    return db.scalar(select(Case).where(Case.category == category, Case.customer_id == customer_id, Case.resolved_at.is_(None)))


def run_escalations(db: Session, now: datetime | None = None) -> dict:
    """Escalate open cases past their escalation point; mark breaches. Safe to run repeatedly (every few minutes)."""
    now = now or datetime.utcnow()
    escalated = breached = first = 0
    for c in db.scalars(select(Case).where(Case.resolved_at.is_(None))):
        d = deadlines(db, c.priority, c.opened_at)
        if c.status not in ("escalated",) and now >= d["escalate_at"]:
            c.status = "escalated"
            db.add(CaseNote(case_id=c.id, author="system", kind="escalation", text=f"Escalated to {d['escalate_to']}: {c.priority} SLA {int(settings_store.get(db, 'sla')['priorities'][c.priority]['escalate_pct'])}% used."))
            escalated += 1
        if now >= c.due_at and not db.scalar(select(CaseNote.id).where(CaseNote.case_id == c.id, CaseNote.kind == "escalation", CaseNote.text.like("SLA breached%"))):
            db.add(CaseNote(case_id=c.id, author="system", kind="escalation", text=f"SLA breached at {c.due_at.isoformat(timespec='minutes')} UTC."))
            _tell(db, c, f"Case {c.id} is past its deadline", f"{c.category} ({c.priority}) was due {c.due_at.isoformat(timespec='minutes')} UTC. Department: {c.department}.")
            breached += 1
        # 8.9: first response target (the priority's response time)
        if c.first_response_at is None and now >= d["first_response_by"] and not db.scalar(
                select(CaseNote.id).where(CaseNote.case_id == c.id, CaseNote.kind == "escalation", CaseNote.text.like("First response%"))):
            db.add(CaseNote(case_id=c.id, author="system", kind="escalation", text=f"First response target missed ({d['first_response_by'].isoformat(timespec='minutes')} UTC)."))
            _tell(db, c, f"Nobody has answered case {c.id} yet", f"{c.category} ({c.priority}): the first response was due {d['first_response_by'].isoformat(timespec='minutes')} UTC.")
            first += 1
    return {"escalated": escalated, "breached": breached, "first_response_missed": first}


def _tell(db: Session, c: Case, title: str, body: str) -> None:
    """Supervisors and managers (and the person working the case) get an update with a link to the case."""
    from . import updates
    roles = ("supervisor", "manager") if c.category not in ("Sanctions alerts", "AML alerts", "PEP reviews", "Enhanced Due Diligence",
                                                           "Fraud investigations", "Regulatory inquiries") else ("compliance",)
    updates.post(db, "case", title, body, roles=roles, severity="warning", link=f"/customers#case={c.id}", ref=c.id)
    if c.assignee_id:
        updates.post(db, "case", title, body, user_id=c.assignee_id, severity="warning", link=f"/customers#case={c.id}", ref=c.id + ":me")
