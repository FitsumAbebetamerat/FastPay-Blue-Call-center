"""Switchboard, wallboard and supervisor-agent chat (8.4.8). See app/switchboard.py."""
from __future__ import annotations

import csv
import io
from datetime import datetime

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import ami, pbx, phone, settings_store, switchboard
from .db import get_db
from .models import AgentChat, User
from .security import audit, require

router = APIRouter(prefix="/api")
VIEW = require("supervisor", "manager", "admin")
MODES = {"listen": "listen", "whisper": "coach", "barge": "join"}


def _ip(r: Request) -> str | None:
    return r.client.host if r.client else None


def _agent(db: Session, uid: int) -> User:
    u = db.get(User, uid)
    if not u or not u.active or u.role not in phone.PHONE_ROLES:
        raise HTTPException(404, "No such staff member")
    return u


def _queue(db: Session, name: str) -> dict:
    q = next((q for q in pbx.cfg(db)["queues"] if q["name"] == name), None)
    if not q:
        raise HTTPException(404, f"No queue {name}")
    return q


def _pbx_error(e: Exception) -> HTTPException:
    return HTTPException(503, f"{e} The change needs the phone system: check Phone system › Get calls working.")


@router.get("/switchboard")
async def board(user: User = Depends(VIEW), db: Session = Depends(get_db)):
    s = await switchboard.snapshot(db)
    s["me"] = {"ext": phone.extension(db, user) if phone.has_phone(user) else None, "can_monitor": user.role in phone.SUPERVISE}
    s["unread"] = dict(db.execute(select(AgentChat.agent_id, func.count()).where(AgentChat.read_by_lead.is_(False), AgentChat.from_lead.is_(False))
                                  .group_by(AgentChat.agent_id)).all())
    return s


@router.post("/switchboard/queues/{queue}/members")
async def add_member(queue: str, request: Request, ext: str = Body(..., max_length=6), penalty: int = Body(0, ge=0, le=9),
                     permanent: bool = Body(False), user: User = Depends(VIEW), db: Session = Depends(get_db)):
    _queue(db, queue)
    u = next((x for x in db.scalars(select(User).where(User.active.is_(True))) if phone.has_phone(x) and phone.extension(db, x) == ext), None)
    if not u:
        raise HTTPException(404, f"No staff phone {ext}")
    if permanent:                                   # a static member: in the configuration (Phone system › Queues)
        c = pbx.cfg(db)
        c.setdefault("queue_members", {}).setdefault(queue, {})[ext] = penalty
        settings_store.put(db, "pbx", pbx.check(db, c), user.username)
        r = {"queue": queue, "ext": ext, "dynamic": False, "applies": "within a minute"}
    else:
        try:
            r = await switchboard.add_member(db, queue, ext, penalty, u.full_name)
        except ami.AmiError as e:
            raise _pbx_error(e)
    audit(db, user, "queue_add", f"{queue}/{ext}", f"{'static' if permanent else 'dynamic'} level {penalty}", _ip(request))
    db.commit()
    return r


@router.post("/switchboard/queues/{queue}/members/{ext}/remove")
async def remove_member(queue: str, ext: str, request: Request, dynamic: bool = Body(False, embed=True), user: User = Depends(VIEW),
                        db: Session = Depends(get_db)):
    _queue(db, queue)
    try:
        r = await switchboard.remove_member(db, queue, ext, dynamic, user.username)
    except ami.AmiError as e:
        raise _pbx_error(e)
    except pbx.Invalid as e:
        raise HTTPException(422, str(e))
    audit(db, user, "queue_remove", f"{queue}/{ext}", "dynamic" if dynamic else "static", _ip(request))
    db.commit()
    return r


@router.post("/switchboard/agents/{uid}/pause")
async def pause_agent(uid: int, request: Request, reason: str = Body("", embed=True, max_length=40), queue: str | None = Body(None, embed=True),
                      user: User = Depends(VIEW), db: Session = Depends(get_db)):
    u = _agent(db, uid)
    reason = reason.strip() or "Paused by supervisor"
    if queue:
        _queue(db, queue)
    else:
        u.status, u.status_reason = "break", reason
    pbx_now = True
    try:
        await switchboard.pause(phone.extension(db, u), True, reason, queue)
    except ami.AmiError:
        from . import telephony
        pbx_now = (await telephony.set_queue_state(phone.extension(db, u), False)).get("ok", False) if not queue else False
    audit(db, user, "agent_pause", u.username, f"{reason}{' in ' + queue if queue else ''}", _ip(request))
    db.commit()
    return {"status": u.status, "reason": reason, "pbx": pbx_now}


@router.post("/switchboard/agents/{uid}/resume")
async def resume_agent(uid: int, request: Request, queue: str | None = Body(None, embed=True), user: User = Depends(VIEW), db: Session = Depends(get_db)):
    u = _agent(db, uid)
    if not queue:
        u.status, u.status_reason = "available", None
    try:
        await switchboard.pause(phone.extension(db, u), False, "", queue)
        pbx_now = True
    except ami.AmiError:
        from . import telephony
        pbx_now = (await telephony.set_queue_state(phone.extension(db, u), True)).get("ok", False) if not queue else False
    audit(db, user, "agent_resume", u.username, queue or "all queues", _ip(request))
    db.commit()
    return {"status": u.status, "pbx": pbx_now}


@router.post("/switchboard/monitor")
def monitor(request: Request, ext: str = Body(..., max_length=6), mode: str = Body(...), user: User = Depends(require(*phone.SUPERVISE)),
            db: Session = Depends(get_db)):
    """Listen, whisper (agent only hears) or barge (both hear): logged, then the supervisor's own phone dials the code."""
    if mode not in MODES or not ext.isdigit():
        raise HTTPException(422, "mode must be listen, whisper or barge")
    if phone.has_phone(user) and ext == phone.extension(db, user):
        raise HTTPException(422, "You can't monitor your own phone")
    audit(db, user, f"call_{MODES[mode]}", ext, f"{mode} on extension {ext} (switchboard)", _ip(request))
    db.commit()
    return {"dial": phone.MONITOR_CODES[MODES[mode]] + ext}


@router.post("/switchboard/pause-reasons")
def set_pause_reasons(request: Request, reasons: list[str] = Body(..., embed=True), user: User = Depends(require("manager", "admin")),
                      db: Session = Depends(get_db)):
    clean = []
    for r in reasons:
        r = " ".join(str(r).split())[:40]
        if r and r not in clean:
            clean.append(r)
    if not clean:
        raise HTTPException(422, "Keep at least one reason")
    t = settings_store.get(db, "telephony")
    t["pause_reasons"] = clean[:20]
    settings_store.put(db, "telephony", t, user.username)
    audit(db, user, "pause_reasons", "telephony", ", ".join(clean)[:500], _ip(request))
    db.commit()
    return {"pause_reasons": clean[:20]}


# ------------------------------------------------------------------ chat between supervisors and agents
def _msgs(db: Session, agent_id: int, limit: int = 200) -> list[dict]:
    rows = list(db.scalars(select(AgentChat).where(AgentChat.agent_id == agent_id).order_by(AgentChat.at.desc()).limit(limit)))
    return [{"id": m.id, "from": m.sender_name, "lead": m.from_lead, "body": m.body, "at": m.at.isoformat(timespec="seconds")} for m in reversed(rows)]


@router.get("/chat/thread/{agent_id}")
def thread(agent_id: int, user: User = Depends(VIEW), db: Session = Depends(get_db)):
    u = _agent(db, agent_id)
    for m in db.scalars(select(AgentChat).where(AgentChat.agent_id == agent_id, AgentChat.from_lead.is_(False), AgentChat.read_by_lead.is_(False))):
        m.read_by_lead = True
    db.commit()
    return {"agent": {"id": u.id, "name": u.full_name}, "messages": _msgs(db, agent_id)}


@router.post("/chat/thread/{agent_id}")
def say(agent_id: int, body: str = Body(..., embed=True, min_length=1, max_length=2000), user: User = Depends(VIEW), db: Session = Depends(get_db)):
    _agent(db, agent_id)
    db.add(AgentChat(agent_id=agent_id, sender_id=user.id, sender_name=user.full_name, from_lead=True, body=body.strip(), read_by_lead=True))
    db.commit()
    return {"messages": _msgs(db, agent_id)}


@router.get("/chat/mine")
def my_chat(user: User = Depends(require(*phone.PHONE_ROLES)), db: Session = Depends(get_db)):
    unread = db.scalar(select(func.count()).select_from(AgentChat).where(AgentChat.agent_id == user.id, AgentChat.from_lead.is_(True),
                                                                          AgentChat.read_by_agent.is_(False))) or 0
    return {"unread": unread, "messages": _msgs(db, user.id, 50)}


@router.post("/chat/mine/read")
def my_chat_read(user: User = Depends(require(*phone.PHONE_ROLES)), db: Session = Depends(get_db)):
    for m in db.scalars(select(AgentChat).where(AgentChat.agent_id == user.id, AgentChat.read_by_agent.is_(False))):
        m.read_by_agent = True
    db.commit()
    return {"unread": 0}


@router.post("/chat/mine")
def my_reply(body: str = Body(..., embed=True, min_length=1, max_length=2000), user: User = Depends(require(*phone.PHONE_ROLES)), db: Session = Depends(get_db)):
    db.add(AgentChat(agent_id=user.id, sender_id=user.id, sender_name=user.full_name, from_lead=False, body=body.strip(), read_by_agent=True))
    db.commit()
    return {"messages": _msgs(db, user.id, 50)}


@router.get("/chat/export.csv")
def export_chats(agent_id: int | None = Query(None), days: int = Query(30, ge=1, le=3650), request: Request = None, user: User = Depends(VIEW),
                 db: Session = Depends(get_db)):
    """Saved chats as CSV (one agent, or everyone), times in the organisation's zone."""
    from datetime import timedelta

    from . import regional
    zone = regional.tz(db)
    q = select(AgentChat).where(AgentChat.at >= datetime.utcnow() - timedelta(days=days)).order_by(AgentChat.agent_id, AgentChat.at)
    if agent_id:
        q = q.where(AgentChat.agent_id == agent_id)
    names = {u.id: u.full_name for u in db.scalars(select(User))}
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow([f"Time ({zone.key})", "Agent", "From", "Direction", "Message"])
    for m in db.scalars(q):
        w.writerow([regional.fmt_dt(m.at, zone, seconds=True), names.get(m.agent_id, m.agent_id), m.sender_name,
                    "supervisor to agent" if m.from_lead else "agent to supervisor", ("'" + m.body) if m.body[:1] in "=+-@" else m.body])
    audit(db, user, "chat_export", str(agent_id or "all"), f"{days} days", _ip(request) if request else None)
    db.commit()
    return Response("\ufeff" + out.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="agent-chats-{datetime.utcnow():%Y%m%d}.csv"'})
