"""9.1: staff self-service for planning: leave requests with approval, and shift swaps.

Leave
  A person asks for days off (annual, sick, unpaid, training, other). A supervisor, manager or administrator approves or
  refuses. On approval each day becomes a "leave" (or "training") day in the plan; the shifts it replaced are kept and put
  back if the leave is cancelled later. Annual leave counts against the yearly allowance (working days only: days that had a
  shift, or Monday-Friday when nothing is planned yet). The approver sees how many people of the same team are already off.
Shift swaps
  A person offers their shift on one day for a colleague's shift on another (or gives it away). The colleague agrees first,
  then a planner approves (unless the rules say colleagues may agree between themselves). Checks: both shifts still exist
  and are work, the days are ahead, nobody ends up with two shifts on one day, and the minimum rest between shifts holds.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import regional, settings_store
from .models import LeaveRequest, Shift, ShiftSwap, User

PLANNERS = ("supervisor", "manager", "admin")


class Refused(Exception):
    pass


def lcfg(db: Session) -> dict:
    return settings_store.get(db, "leave")


def scfg(db: Session) -> dict:
    return settings_store.get(db, "swaps")


def today(db: Session) -> date:
    return regional.local_today(regional.tz(db))


def _days(a: date, b: date):
    d = a
    while d <= b:
        yield d
        d += timedelta(days=1)


def working_days(db: Session, uid: int, a: date, b: date) -> float:
    planned = {s.day: s for s in db.scalars(select(Shift).where(Shift.user_id == uid, Shift.day.between(a, b)))}
    n = 0
    for d in _days(a, b):
        if d in planned:
            n += 1 if planned[d].kind == "work" else 0
        elif d.weekday() < 5:
            n += 1
    return float(n)


def used_annual(db: Session, uid: int, year: int) -> float:
    return sum(r.days for r in db.scalars(select(LeaveRequest).where(LeaveRequest.user_id == uid, LeaveRequest.kind == "annual",
                                                                       LeaveRequest.status.in_(("approved", "pending")),
                                                                       LeaveRequest.start_day.between(date(year, 1, 1), date(year, 12, 31)))))


def balance(db: Session, u: User, year: int | None = None) -> dict:
    year = year or today(db).year
    allowance = float(lcfg(db)["annual_days"])
    approved = sum(r.days for r in db.scalars(select(LeaveRequest).where(LeaveRequest.user_id == u.id, LeaveRequest.kind == "annual",
                                                                           LeaveRequest.status == "approved",
                                                                           LeaveRequest.start_day.between(date(year, 1, 1), date(year, 12, 31)))))
    pending = used_annual(db, u.id, year) - approved
    return {"year": year, "allowance": allowance, "taken_or_booked": approved, "pending": pending, "left": allowance - approved - pending}


def ask_leave(db: Session, u: User, kind: str, a: date, b: date, reason: str | None) -> LeaveRequest:
    c = lcfg(db)
    if kind not in c["kinds"]:
        raise Refused(f"Kind of leave: {', '.join(c['kinds'].values())}")
    if b < a:
        raise Refused("The last day is before the first")
    if (b - a).days > 60:
        raise Refused("Up to 60 days in one request")
    t = today(db)
    if kind != "sick" and a < t + timedelta(days=int(c["notice_days"])):
        raise Refused(f"Ask at least {c['notice_days']} days ahead (sick leave can start today or be recorded afterwards)")
    if kind == "sick" and a < t - timedelta(days=14):
        raise Refused("Sick leave can be recorded up to 14 days back")
    clash = db.scalar(select(LeaveRequest).where(LeaveRequest.user_id == u.id, LeaveRequest.status.in_(("pending", "approved")),
                                                 LeaveRequest.start_day <= b, LeaveRequest.end_day >= a))
    if clash:
        raise Refused(f"You already asked for {clash.start_day.isoformat()} to {clash.end_day.isoformat()}")
    days = working_days(db, u.id, a, b)
    if days == 0:
        raise Refused("No working days in that period")
    if kind == "annual" and used_annual(db, u.id, a.year) + days > float(c["annual_days"]):
        raise Refused(f"That's more than your annual leave left ({float(c['annual_days']) - used_annual(db, u.id, a.year):g} days)")
    r = LeaveRequest(user_id=u.id, kind=kind, start_day=a, end_day=b, days=days, reason=(reason or "").strip()[:300] or None)
    db.add(r)
    db.flush()
    from . import updates
    updates.post(db, "planning", f"Leave request: {u.full_name}", f"{c['kinds'][kind]}, {a.isoformat()} to {b.isoformat()} ({days:g} days).",
                 roles=PLANNERS, link="/self-service#approvals", ref=f"leave{r.id}")
    return r


def team_off(db: Session, u: User, a: date, b: date, exclude: int | None = None) -> dict:
    """Per day: how many of the same team are on approved leave already (the approver's view)."""
    mates = [x.id for x in db.scalars(select(User).where(User.team == u.team, User.active.is_(True), User.id != u.id))] if u.team else []
    out = {}
    for d in _days(a, b):
        out[d.isoformat()] = sum(1 for r in db.scalars(select(LeaveRequest).where(LeaveRequest.user_id.in_(mates), LeaveRequest.status == "approved",
                                                                                   LeaveRequest.start_day <= d, LeaveRequest.end_day >= d, LeaveRequest.id != (exclude or 0))))
    return out


def decide_leave(db: Session, r: LeaveRequest, by: User, approve: bool, note: str | None) -> None:
    if r.status != "pending":
        raise Refused("This request was already decided")
    if by.id == r.user_id:
        raise Refused("Someone else approves your own leave")
    r.status = "approved" if approve else "rejected"
    r.decided_by, r.decided_at, r.decision_note = by.username, datetime.utcnow(), (note or "").strip()[:300] or None
    if approve:
        replaced = []
        for d in _days(r.start_day, r.end_day):
            s = db.scalar(select(Shift).where(Shift.user_id == r.user_id, Shift.day == d))
            if s is not None:
                replaced.append({"day": d.isoformat(), "start": s.start_at.isoformat(), "end": s.end_at.isoformat(), "template_id": s.template_id,
                                 "breaks": s.breaks, "kind": s.kind, "note": s.note})
                if s.kind != "work":
                    continue
            else:
                if d.weekday() >= 5:
                    continue
                s = Shift(user_id=r.user_id, day=d, start_at=datetime.combine(d, datetime.min.time()), end_at=datetime.combine(d, datetime.min.time()) + timedelta(hours=8))
                db.add(s)
            s.kind, s.breaks, s.template_id = ("training" if r.kind == "training" else "leave"), [], s.template_id
            s.note = (lcfg(db)["kinds"].get(r.kind, r.kind))[:120]
            s.updated_by, s.updated_at = by.username, datetime.utcnow()
        r.replaced = replaced
    from . import updates
    updates.post(db, "planning", f"Leave {'approved' if approve else 'not approved'}", f"{r.start_day.isoformat()} to {r.end_day.isoformat()}."
                 + (f" {r.decision_note}" if r.decision_note else ""), user_id=r.user_id, link="/self-service#leave", ref=f"leave-d{r.id}")
    db.flush()


def cancel_leave(db: Session, r: LeaveRequest, by: User) -> None:
    if r.status not in ("pending", "approved"):
        raise Refused("Only pending or approved leave can be cancelled")
    if by.id == r.user_id and r.status == "approved" and r.start_day <= today(db):
        raise Refused("Leave that has started can only be changed by a planner")
    if r.status == "approved":
        old = {x["day"]: x for x in (r.replaced or [])}
        for d in _days(r.start_day, r.end_day):
            s = db.scalar(select(Shift).where(Shift.user_id == r.user_id, Shift.day == d))
            if s is None:
                continue
            o = old.get(d.isoformat())
            if o is None:
                db.delete(s)            # a day that had nothing planned before the leave
            else:
                s.start_at, s.end_at = datetime.fromisoformat(o["start"]), datetime.fromisoformat(o["end"])
                s.template_id, s.breaks, s.kind, s.note = o["template_id"], o["breaks"], o["kind"], o["note"]
                s.updated_by, s.updated_at = by.username, datetime.utcnow()
    r.status, r.decided_by, r.decided_at = "cancelled", by.username, datetime.utcnow()
    db.flush()


def leave_dict(db: Session, r: LeaveRequest, with_team: bool = False) -> dict:
    u = db.get(User, r.user_id)
    d = {"id": r.id, "user_id": r.user_id, "name": u.full_name if u else "?", "team": u.team if u else None, "kind": r.kind,
         "kind_label": lcfg(db)["kinds"].get(r.kind, r.kind), "start_day": r.start_day.isoformat(), "end_day": r.end_day.isoformat(), "days": r.days,
         "reason": r.reason, "status": r.status, "decided_by": r.decided_by, "decision_note": r.decision_note, "created_at": r.created_at.isoformat(timespec="minutes")}
    if with_team and u:
        d["team_off"] = team_off(db, u, r.start_day, r.end_day, exclude=r.id)
        d["limit"] = int(lcfg(db)["max_off_per_team_day"])
        if r.kind == "annual":
            d["balance"] = balance(db, u, r.start_day.year)
    return d


# ---------------------------------------------------------------- swaps
def _shift(db: Session, uid: int, d: date) -> Shift | None:
    return db.scalar(select(Shift).where(Shift.user_id == uid, Shift.day == d))


def _rest_ok(db: Session, uid: int, start: datetime, end: datetime, ignore_day: date, hours: int) -> bool:
    for s in db.scalars(select(Shift).where(Shift.user_id == uid, Shift.kind == "work", Shift.day.between(ignore_day - timedelta(days=1), ignore_day + timedelta(days=1)))):
        if s.day == ignore_day:
            continue
        gap = (start - s.end_at) if s.end_at <= start else (s.start_at - end)
        if gap < timedelta(hours=hours):
            return False
    return True


def check_swap(db: Session, requester: int, peer: int, rday: date, pday: date | None) -> None:
    c = scfg(db)
    t = today(db)
    if requester == peer:
        raise Refused("Pick a colleague")
    if rday < t + timedelta(days=int(c["notice_days"])) or (pday and pday < t + timedelta(days=int(c["notice_days"]))):
        raise Refused(f"Swaps are for days at least {c['notice_days']} day(s) ahead")
    a = _shift(db, requester, rday)
    if a is None or a.kind != "work":
        raise Refused("You have no work shift that day")
    if pday is None:                                   # give away: the colleague must be free that day
        if _shift(db, peer, rday) is not None and _shift(db, peer, rday).kind != "off":
            raise Refused("Your colleague already has something planned that day")
        if not _rest_ok(db, peer, a.start_at, a.end_at, rday, int(c["min_rest_hours"])):
            raise Refused(f"Your colleague wouldn't get {c['min_rest_hours']} hours' rest between shifts")
        return
    b = _shift(db, peer, pday)
    if b is None or b.kind != "work":
        raise Refused("Your colleague has no work shift that day")
    if rday != pday:
        if _shift(db, requester, pday) is not None:
            raise Refused("You already have something planned on your colleague's day")
        if _shift(db, peer, rday) is not None:
            raise Refused("Your colleague already has something planned on your day")
    if not _rest_ok(db, requester, b.start_at, b.end_at, pday, int(c["min_rest_hours"])) or \
            not _rest_ok(db, peer, a.start_at, a.end_at, rday, int(c["min_rest_hours"])):
        raise Refused(f"The swap would leave less than {c['min_rest_hours']} hours' rest between shifts")


def ask_swap(db: Session, u: User, peer: User, rday: date, pday: date | None, note: str | None) -> ShiftSwap:
    check_swap(db, u.id, peer.id, rday, pday)
    if db.scalar(select(ShiftSwap.id).where(ShiftSwap.requester_id == u.id, ShiftSwap.requester_day == rday, ShiftSwap.status.in_(("asked", "waiting")))):
        raise Refused("You already offered that shift")
    sw = ShiftSwap(requester_id=u.id, peer_id=peer.id, requester_day=rday, peer_day=pday, note=(note or "").strip()[:300] or None)
    db.add(sw)
    db.flush()
    from . import updates
    what = f"your shift on {pday.isoformat()} for theirs on {rday.isoformat()}" if pday else f"their shift on {rday.isoformat()} (you would take it)"
    updates.post(db, "planning", f"{u.full_name} asks to swap shifts", f"They offer {what}.", user_id=peer.id, link="/self-service#swaps", ref=f"swap{sw.id}")
    return sw


def peer_answer(db: Session, sw: ShiftSwap, peer: User, yes: bool) -> None:
    if sw.peer_id != peer.id or sw.status != "asked":
        raise Refused("This swap isn't waiting for your answer")
    sw.peer_answered_at = datetime.utcnow()
    if not yes:
        sw.status = "peer_declined"
        return
    check_swap(db, sw.requester_id, sw.peer_id, sw.requester_day, sw.peer_day)
    if scfg(db)["planner_approval"]:
        sw.status = "waiting"
        from . import updates
        updates.post(db, "planning", "A shift swap waits for approval", f"{sw.requester_day.isoformat()}" + (f" ↔ {sw.peer_day.isoformat()}" if sw.peer_day else " (given away)"),
                     roles=PLANNERS, link="/self-service#approvals", ref=f"swap-w{sw.id}")
    else:
        _apply(db, sw, peer.username)


def decide_swap(db: Session, sw: ShiftSwap, by: User, approve: bool, note: str | None) -> None:
    if sw.status != "waiting":
        raise Refused("This swap isn't waiting for approval")
    if by.id in (sw.requester_id, sw.peer_id):
        raise Refused("Someone else approves a swap you are part of")
    sw.decided_by, sw.decided_at, sw.decision_note = by.username, datetime.utcnow(), (note or "").strip()[:300] or None
    if not approve:
        sw.status = "rejected"
    else:
        check_swap(db, sw.requester_id, sw.peer_id, sw.requester_day, sw.peer_day)
        _apply(db, sw, by.username)
    from . import updates
    for uid in (sw.requester_id, sw.peer_id):
        updates.post(db, "planning", f"Shift swap {'approved' if approve else 'not approved'}", sw.decision_note or "", user_id=uid, link="/self-service#swaps",
                     ref=f"swap-d{sw.id}:{uid}")


def _apply(db: Session, sw: ShiftSwap, by: str) -> None:
    a = _shift(db, sw.requester_id, sw.requester_day)
    b = _shift(db, sw.peer_id, sw.peer_day) if sw.peer_day else None
    now = datetime.utcnow()
    # the unique (person, day) index: move one shift out of the way first
    a.user_id = -sw.requester_id
    db.flush()
    if b is not None:
        b.user_id, b.updated_by, b.updated_at = sw.requester_id, by, now
        db.flush()
    a.user_id, a.updated_by, a.updated_at = sw.peer_id, by, now
    note = f"Swapped ({by})"
    a.note = note if not a.note else (a.note + " · " + note)[:120]
    if b is not None:
        b.note = note if not b.note else (b.note + " · " + note)[:120]
    sw.status = "approved"
    db.flush()


def cancel_swap(db: Session, sw: ShiftSwap, u: User) -> None:
    if sw.requester_id != u.id or sw.status not in ("asked", "waiting"):
        raise Refused("Only the person who asked can cancel, before it's approved")
    sw.status = "cancelled"


def swap_dict(db: Session, sw: ShiftSwap) -> dict:
    a, b = db.get(User, sw.requester_id), db.get(User, sw.peer_id)
    zone = regional.tz(db)

    def sh(uid, d):
        if d is None:
            return None
        s = _shift(db, uid, d)
        if s is None:
            return None
        return {"day": d.isoformat(), "start": regional.to_local(s.start_at, zone).strftime("%H:%M"), "end": regional.to_local(s.end_at, zone).strftime("%H:%M"), "kind": s.kind}
    return {"id": sw.id, "requester_id": sw.requester_id, "requester": a.full_name if a else "?", "peer_id": sw.peer_id, "peer": b.full_name if b else "?",
            "requester_day": sw.requester_day.isoformat(), "peer_day": sw.peer_day.isoformat() if sw.peer_day else None, "give_away": sw.peer_day is None,
            "requester_shift": sh(sw.requester_id, sw.requester_day) if sw.status != "approved" else None,
            "peer_shift": sh(sw.peer_id, sw.peer_day) if sw.status != "approved" else None,
            "note": sw.note, "status": sw.status, "decided_by": sw.decided_by, "decision_note": sw.decision_note, "created_at": sw.created_at.isoformat(timespec="minutes")}
