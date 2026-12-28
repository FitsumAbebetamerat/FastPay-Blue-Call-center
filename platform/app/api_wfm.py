"""Staff planning API (8.6): forecast, shift types, week schedule, coverage, automatic planning, adherence."""
from __future__ import annotations

from datetime import date, datetime, timedelta

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import regional, settings_store, wfm
from .db import get_db
from .models import Shift, ShiftTemplate, User
from .security import audit, current_user, require

router = APIRouter(prefix="/api/wfm")
PLAN = require("supervisor", "manager", "admin")


def _ip(r: Request) -> str:
    return (r.client.host if r.client else "")[:45]


def _day(v: str | None, db: Session) -> date:
    try:
        return date.fromisoformat(v) if v else regional.local_today(regional.tz(db))
    except ValueError:
        raise HTTPException(422, "Dates look like 2027-01-04")


def _monday(d: date) -> date:
    return d - timedelta(days=d.weekday())


@router.get("/forecast")
def get_forecast(day: str | None = None, queue: str | None = None, user: User = Depends(PLAN), db: Session = Depends(get_db)):
    return wfm.forecast(db, _day(day, db), queue or None)


@router.get("/coverage")
def get_coverage(day: str | None = None, user: User = Depends(PLAN), db: Session = Depends(get_db)):
    out = wfm.coverage(db, _day(day, db))
    db.commit()
    return out


@router.get("/week")
def get_week(start: str | None = None, user: User = Depends(PLAN), db: Session = Depends(get_db)):
    out = wfm.week(db, _monday(_day(start, db)))
    db.commit()
    return out


@router.post("/templates")
def save_template(request: Request, value: dict = Body(..., embed=True), user: User = Depends(PLAN), db: Session = Depends(get_db)):
    try:
        v = wfm.check_template(value)
    except (ValueError, TypeError) as e:
        raise HTTPException(422, str(e))
    t = db.get(ShiftTemplate, int(value["id"])) if value.get("id") else None
    if t is None:
        t = ShiftTemplate()
        db.add(t)
    for k, x in v.items():
        setattr(t, k, x)
    db.flush()
    audit(db, user, "shift_type_saved", t.name, None, _ip(request))
    db.commit()
    return wfm.template_json(t)


@router.delete("/templates/{tid}")
def delete_template(tid: int, request: Request, user: User = Depends(PLAN), db: Session = Depends(get_db)):
    t = db.get(ShiftTemplate, tid)
    if not t:
        raise HTTPException(404, "No such shift type")
    t.active = False                              # kept for the shifts already planned with it
    audit(db, user, "shift_type_retired", t.name, None, _ip(request))
    db.commit()
    return {"ok": True}


@router.post("/shifts")
def set_shift(request: Request, user_id: int = Body(...), day: str = Body(...), template_id: int | None = Body(None), kind: str = Body("work"),
              start: str | None = Body(None), end: str | None = Body(None), note: str = Body(""), user: User = Depends(PLAN), db: Session = Depends(get_db)):
    d = _day(day, db)
    person = db.get(User, user_id)
    if not person:
        raise HTTPException(404, "No such person")
    if kind not in ("work", "leave", "training", "off"):
        raise HTTPException(422, "kind: work, leave, training or off")
    existing = db.scalar(select(Shift).where(Shift.user_id == user_id, Shift.day == d))
    if kind == "off":
        if existing:
            db.delete(existing)
        audit(db, user, "shift_removed", person.username, d.isoformat(), _ip(request))
        db.commit()
        return {"ok": True}
    if template_id:
        t = db.get(ShiftTemplate, template_id)
        if not t:
            raise HTTPException(404, "No such shift type")
        s = wfm.shift_from_template(db, user_id, d, t, user.username)
    else:
        zone = regional.tz(db)
        try:
            a, b = wfm._utc(d, start or "", zone), wfm._utc(d, end or "", zone)
        except (ValueError, IndexError):
            raise HTTPException(422, "Start and end: times like 08:00")
        if b <= a:
            b += timedelta(days=1)
        s = existing or Shift(user_id=user_id, day=d)
        s.start_at, s.end_at, s.template_id, s.breaks = a, b, None, [] if kind != "work" else (s.breaks or [])
        s.updated_by, s.updated_at = user.username, datetime.utcnow()
        if s.id is None:
            db.add(s)
    s.kind, s.note = kind, (note or "")[:120] or None
    db.flush()
    audit(db, user, "shift_saved", person.username, f"{d.isoformat()} {kind}", _ip(request))
    db.commit()
    return wfm.shift_json(s, regional.tz(db), {t.id: t for t in wfm.templates(db)})


@router.post("/plan-breaks")
def plan_breaks(request: Request, day: str = Body(..., embed=True), user: User = Depends(PLAN), db: Session = Depends(get_db)):
    n = wfm.plan_breaks(db, _day(day, db), user.username)
    audit(db, user, "breaks_planned", day, f"{n} moved", _ip(request))
    db.commit()
    return {"moved": n}


@router.post("/fill-week")
def fill_week(request: Request, start: str = Body(..., embed=True), user: User = Depends(PLAN), db: Session = Depends(get_db)):
    out = wfm.fill_week(db, _monday(_day(start, db)), user.username)
    audit(db, user, "week_filled", start, f"{out['added']} shifts", _ip(request))
    db.commit()
    return out


@router.post("/copy-week")
def copy_week(request: Request, start: str = Body(..., embed=True), user: User = Depends(PLAN), db: Session = Depends(get_db)):
    """Copy last week's shifts into this week (people and shift types; nothing already planned is replaced)."""
    mon = _monday(_day(start, db))
    tmap = {t.id: t for t in wfm.templates(db)}
    n = 0
    for s in db.scalars(select(Shift).where(Shift.day.between(mon - timedelta(days=7), mon - timedelta(days=1)))):
        d = s.day + timedelta(days=7)
        if db.scalar(select(Shift.id).where(Shift.user_id == s.user_id, Shift.day == d)):
            continue
        if s.template_id in tmap:
            wfm.shift_from_template(db, s.user_id, d, tmap[s.template_id], user.username)
        else:
            db.add(Shift(user_id=s.user_id, day=d, start_at=s.start_at + timedelta(days=7), end_at=s.end_at + timedelta(days=7), kind=s.kind,
                         breaks=[{**b, "start": (datetime.fromisoformat(b["start"]) + timedelta(days=7)).isoformat(timespec="minutes")} for b in (s.breaks or [])],
                         note=s.note, updated_by=user.username))
        n += 1
    audit(db, user, "week_copied", mon.isoformat(), f"{n} shifts", _ip(request))
    db.commit()
    return {"added": n}


@router.get("/adherence")
def get_adherence(day: str | None = None, user: User = Depends(PLAN), db: Session = Depends(get_db)):
    return wfm.adherence(db, _day(day, db))


@router.get("/live")
def get_live(user: User = Depends(PLAN), db: Session = Depends(get_db)):
    return wfm.live(db)


@router.get("/me")
def my_schedule(user: User = Depends(current_user), db: Session = Depends(get_db)):
    out = wfm.my_schedule(db, user)
    db.commit()
    return out


@router.get("/settings")
def get_settings_(user: User = Depends(PLAN), db: Session = Depends(get_db)):
    return wfm.cfg(db)


@router.post("/settings")
def save_settings(request: Request, value: dict = Body(..., embed=True), user: User = Depends(require("manager", "admin")), db: Session = Depends(get_db)):
    lim = {"sl_target_pct": (50, 99), "sl_seconds": (5, 600), "max_occupancy_pct": (50, 98), "shrinkage_pct": (0, 70), "weeks_history": (1, 26),
           "growth_pct": (-50, 200), "default_aht_seconds": (30, 3600), "grace_minutes": (0, 30), "adherence_target_pct": (50, 100)}
    new = {}
    for k, x in value.items():
        if k not in lim:
            raise HTTPException(422, f"Unknown setting {k}")
        try:
            n = int(x)
        except (TypeError, ValueError):
            raise HTTPException(422, f"{k}: a whole number")
        if not lim[k][0] <= n <= lim[k][1]:
            raise HTTPException(422, f"{k}: {lim[k][0]}-{lim[k][1]}")
        new[k] = n
    settings_store.put(db, "wfm", new, user.username)
    audit(db, user, "setting_changed", "wfm", str(new)[:500], _ip(request))
    db.commit()
    return wfm.cfg(db)
