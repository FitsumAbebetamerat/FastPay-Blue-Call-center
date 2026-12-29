"""9.1: staff self-service (/api/self): my schedule and adherence, leave, shift swaps, my quality and satisfaction results;
and the planners' approvals."""
from __future__ import annotations

from datetime import date, datetime, timedelta

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import qa, regional, wfm, wfm_requests as wr
from .db import get_db
from .models import LeaveRequest, QaCoaching, QaEvaluation, ShiftSwap, SurveyInvite, User
from .security import audit, client_ip, current_user, require

router = APIRouter(prefix="/api/self")
PLAN = require("supervisor", "manager", "admin")


def _d(v: str | None, name: str) -> date | None:
    if not v:
        return None
    try:
        return date.fromisoformat(v)
    except ValueError:
        raise HTTPException(422, f"{name}: YYYY-MM-DD")


@router.get("")
def overview(user: User = Depends(current_user), db: Session = Depends(get_db)):
    zone = regional.tz(db)
    t = wr.today(db)
    monday = t - timedelta(days=t.weekday())
    tmap = {x.id: x for x in wfm.templates(db)}
    from .models import Shift
    shifts = [wfm.shift_json(s, zone, tmap) for s in db.scalars(select(Shift).where(Shift.user_id == user.id, Shift.day.between(monday, monday + timedelta(days=20))).order_by(Shift.day))]
    adh = None
    try:
        a = wfm.adherence(db, t)
        adh = next((p for p in a.get("people", []) if p.get("id") == user.id or p.get("user_id") == user.id), None)
    except Exception:            # adherence needs phone status history; never block the page on it
        adh = None
    since = datetime.utcnow() - timedelta(days=90)
    evs = list(db.scalars(select(QaEvaluation).where(QaEvaluation.agent_id == user.id, QaEvaluation.status != "draft", QaEvaluation.submitted_at >= since)))
    sc = [e.score for e in evs if e.score is not None]
    ans = [r.rating for r in db.scalars(select(SurveyInvite).where(SurveyInvite.agent_id == user.id, SurveyInvite.status == "answered", SurveyInvite.answered_at >= since))]
    return {"today": t.isoformat(), "monday": monday.isoformat(), "shifts": shifts, "adherence_today": adh, "balance": wr.balance(db, user),
            "kinds": wr.lcfg(db)["kinds"], "planner": user.role in ("supervisor", "manager", "admin"),
            "quality": {"evaluations": len(evs), "average": round(sum(sc) / len(sc), 1) if sc else None, "to_acknowledge": sum(1 for e in evs if e.status == "submitted"),
                        "csat": round(sum(ans) / len(ans), 2) if ans else None, "csat_answers": len(ans)},
            "colleagues": [{"id": u.id, "name": u.full_name, "team": u.team} for u in wfm.planned_people(db) if u.id != user.id],
            "rules": {"notice_days": wr.lcfg(db)["notice_days"], "swap_notice_days": wr.scfg(db)["notice_days"], "min_rest_hours": wr.scfg(db)["min_rest_hours"],
                      "planner_approval": wr.scfg(db)["planner_approval"]}}


# ---------------------------------------------------------------- leave
@router.get("/leave")
def my_leave(year: int | None = None, user: User = Depends(current_user), db: Session = Depends(get_db)):
    t = wr.today(db)
    return {"requests": [wr.leave_dict(db, r) for r in db.scalars(select(LeaveRequest).where(LeaveRequest.user_id == user.id).order_by(LeaveRequest.start_day.desc()).limit(100))],
            "balance": wr.balance(db, user, year), "next_year": wr.balance(db, user, t.year + 1) if t.month == 12 else None}


@router.post("/leave")
def ask_leave(request: Request, kind: str = Body(...), start_day: str = Body(...), end_day: str = Body(...), reason: str = Body(""),
              user: User = Depends(current_user), db: Session = Depends(get_db)):
    try:
        r = wr.ask_leave(db, user, kind, _d(start_day, "First day"), _d(end_day, "Last day"), reason)
    except wr.Refused as e:
        raise HTTPException(422, str(e))
    audit(db, user, "leave_requested", str(r.id), f"{kind} {start_day}..{end_day}", client_ip(request))
    db.commit()
    return wr.leave_dict(db, r)


@router.post("/leave/{rid}/cancel")
def cancel_leave(rid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    r = db.get(LeaveRequest, rid)
    if r is None or (r.user_id != user.id and user.role not in ("supervisor", "manager", "admin")):
        raise HTTPException(404, "No such request")
    try:
        wr.cancel_leave(db, r, user)
    except wr.Refused as e:
        raise HTTPException(422, str(e))
    audit(db, user, "leave_cancelled", str(rid), "", client_ip(request))
    db.commit()
    return {"ok": True}


# ---------------------------------------------------------------- swaps
@router.get("/swaps")
def my_swaps(user: User = Depends(current_user), db: Session = Depends(get_db)):
    rows = db.scalars(select(ShiftSwap).where((ShiftSwap.requester_id == user.id) | (ShiftSwap.peer_id == user.id)).order_by(ShiftSwap.id.desc()).limit(100))
    return {"swaps": [wr.swap_dict(db, s) | {"mine": s.requester_id == user.id} for s in rows]}


@router.post("/swaps")
def ask_swap(request: Request, peer_id: int = Body(...), my_day: str = Body(...), their_day: str | None = Body(None), note: str = Body(""),
             user: User = Depends(current_user), db: Session = Depends(get_db)):
    peer = db.get(User, peer_id)
    if peer is None or not peer.active:
        raise HTTPException(404, "No such colleague")
    try:
        sw = wr.ask_swap(db, user, peer, _d(my_day, "Your day"), _d(their_day, "Their day"), note)
    except wr.Refused as e:
        raise HTTPException(422, str(e))
    audit(db, user, "swap_requested", str(sw.id), f"with {peer.username}", client_ip(request))
    db.commit()
    return wr.swap_dict(db, sw)


@router.post("/swaps/{sid}/answer")
def answer_swap(sid: int, request: Request, accept: bool = Body(..., embed=True), user: User = Depends(current_user), db: Session = Depends(get_db)):
    sw = db.get(ShiftSwap, sid)
    if sw is None:
        raise HTTPException(404, "No such swap")
    try:
        wr.peer_answer(db, sw, user, accept)
    except wr.Refused as e:
        raise HTTPException(422, str(e))
    audit(db, user, "swap_answered", str(sid), "accepted" if accept else "declined", client_ip(request))
    db.commit()
    return wr.swap_dict(db, sw)


@router.post("/swaps/{sid}/cancel")
def cancel_swap(sid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    sw = db.get(ShiftSwap, sid)
    if sw is None:
        raise HTTPException(404, "No such swap")
    try:
        wr.cancel_swap(db, sw, user)
    except wr.Refused as e:
        raise HTTPException(422, str(e))
    db.commit()
    return {"ok": True}


# ---------------------------------------------------------------- planners: approvals
@router.get("/approvals")
def approvals(user: User = Depends(PLAN), db: Session = Depends(get_db)):
    leave = [wr.leave_dict(db, r, with_team=True) for r in db.scalars(select(LeaveRequest).where(LeaveRequest.status == "pending").order_by(LeaveRequest.start_day))]
    swaps = [wr.swap_dict(db, s) for s in db.scalars(select(ShiftSwap).where(ShiftSwap.status == "waiting").order_by(ShiftSwap.requester_day))]
    recent = [wr.leave_dict(db, r) for r in db.scalars(select(LeaveRequest).where(LeaveRequest.status != "pending").order_by(LeaveRequest.id.desc()).limit(30))]
    return {"leave": leave, "swaps": swaps, "recent_leave": recent}


@router.post("/approvals/leave/{rid}")
def decide_leave(rid: int, request: Request, approve: bool = Body(...), note: str = Body(""), user: User = Depends(PLAN), db: Session = Depends(get_db)):
    r = db.get(LeaveRequest, rid)
    if r is None:
        raise HTTPException(404, "No such request")
    try:
        wr.decide_leave(db, r, user, approve, note)
    except wr.Refused as e:
        raise HTTPException(422, str(e))
    audit(db, user, "leave_approved" if approve else "leave_rejected", str(rid), note[:200], client_ip(request))
    db.commit()
    return wr.leave_dict(db, r)


@router.post("/approvals/swaps/{sid}")
def decide_swap(sid: int, request: Request, approve: bool = Body(...), note: str = Body(""), user: User = Depends(PLAN), db: Session = Depends(get_db)):
    sw = db.get(ShiftSwap, sid)
    if sw is None:
        raise HTTPException(404, "No such swap")
    try:
        wr.decide_swap(db, sw, user, approve, note)
    except wr.Refused as e:
        raise HTTPException(422, str(e))
    audit(db, user, "swap_approved" if approve else "swap_rejected", str(sid), note[:200], client_ip(request))
    db.commit()
    return wr.swap_dict(db, sw)


@router.get("/settings")
def get_rules(user: User = Depends(PLAN), db: Session = Depends(get_db)):
    return {"leave": wr.lcfg(db), "swaps": wr.scfg(db), "can_edit": user.role in ("manager", "admin")}


@router.post("/settings")
def save_rules(request: Request, leave: dict | None = Body(None), swaps: dict | None = Body(None), user: User = Depends(require("manager", "admin")),
               db: Session = Depends(get_db)):
    from . import settings_store
    if leave is not None:
        v = {**wr.lcfg(db), **{k: x for k, x in leave.items() if k != "kinds"}}
        try:
            v["annual_days"], v["notice_days"], v["max_off_per_team_day"] = float(v["annual_days"]), int(v["notice_days"]), int(v["max_off_per_team_day"])
        except (KeyError, TypeError, ValueError):
            raise HTTPException(422, "Leave: numbers for days")
        if not (0 <= v["annual_days"] <= 60 and 0 <= v["notice_days"] <= 90 and 0 <= v["max_off_per_team_day"] <= 100):
            raise HTTPException(422, "Annual leave 0-60 days; notice 0-90 days; people off per team 0-100")
        settings_store.put(db, "leave", v, user.username)
    if swaps is not None:
        v = {**wr.scfg(db), **swaps}
        try:
            v = {"min_rest_hours": int(v["min_rest_hours"]), "notice_days": int(v["notice_days"]), "planner_approval": bool(v["planner_approval"])}
        except (KeyError, TypeError, ValueError):
            raise HTTPException(422, "Swaps: numbers for hours and days")
        if not (0 <= v["min_rest_hours"] <= 24 and 0 <= v["notice_days"] <= 30):
            raise HTTPException(422, "Rest 0-24 hours; notice 0-30 days")
        settings_store.put(db, "swaps", v, user.username)
    audit(db, user, "setting_changed", "leave/swaps", "", client_ip(request))
    db.commit()
    return get_rules(user, db)


@router.get("/quality")
def my_quality(user: User = Depends(current_user), db: Session = Depends(get_db)):
    evs = [qa.ev_dict(db, e, for_agent=True) for e in db.scalars(select(QaEvaluation).where(QaEvaluation.agent_id == user.id, QaEvaluation.status != "draft")
                                                                .order_by(QaEvaluation.id.desc()).limit(100))]
    co = [qa.coach_dict(db, c) for c in db.scalars(select(QaCoaching).where(QaCoaching.agent_id == user.id).order_by(QaCoaching.id.desc()).limit(100))]
    ans = [{"rating": r.rating, "comment": r.comment, "channel": r.channel, "at": r.answered_at.isoformat(timespec="minutes")}
           for r in db.scalars(select(SurveyInvite).where(SurveyInvite.agent_id == user.id, SurveyInvite.status == "answered").order_by(SurveyInvite.answered_at.desc()).limit(50))]
    return {"evaluations": evs, "coaching": co, "satisfaction": ans, "dispute_days": qa.cfg(db)["dispute_days"]}
