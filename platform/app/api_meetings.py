"""9.0: video calls and meetings API (/api/meetings) and the video server's reports (/api/meetings/events)."""
from __future__ import annotations

import csv
import io
from datetime import datetime, timedelta

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from . import db as dbm, meetings, messaging, roles, settings_store
from .db import get_db
from .models import Meeting, MeetingParticipant, User
from .security import audit, client_ip, current_user

router = APIRouter(prefix="/api/meetings")
events = APIRouter()


def _m(db: Session, mid: str, user: User, need_member: bool = False) -> Meeting:
    m = db.get(Meeting, mid)
    if m is None:
        raise HTTPException(404, "No such meeting")
    if need_member and meetings.part(db, m, user) is None and roles.profile_name(user) not in ("admin", "security_admin", "auditor"):
        raise HTTPException(404, "No such meeting")
    return m


def _when(s: str | None, tz_minutes: int) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "")) + timedelta(minutes=tz_minutes)   # local time from the browser → UTC
    except ValueError:
        raise HTTPException(422, "Date and time: YYYY-MM-DDTHH:MM")


def _invite_messages(db: Session, m: Meeting, host: User, people: list[User]) -> None:
    """Invitations go to each person as a staff message from the host, with the link."""
    when = f" on {m.scheduled_for.strftime('%Y-%m-%d %H:%M')} UTC" if m.scheduled_for else " now"
    for p in people:
        try:
            if messaging.allowed(db, host) and messaging.allowed(db, p):
                ch = messaging.direct(db, host, p)
                messaging.send(db, ch, host, f"Meeting invitation: {m.title}{when} ({m.minutes} min). Join: /meet/{m.id}")
        except messaging.Refused:
            pass


@router.get("")
def overview(user: User = Depends(current_user), db: Session = Depends(get_db)):
    ok, camera = meetings.allowed(db, user)
    mine = list(db.scalars(select(Meeting).join(MeetingParticipant, MeetingParticipant.meeting_id == Meeting.id)
                           .where(MeetingParticipant.user_id == user.id, Meeting.kind == "meeting").order_by(Meeting.created_at.desc()).limit(200)))
    now = datetime.utcnow()
    up = [meetings.as_dict(db, m, user) for m in mine if m.status in ("scheduled", "live")]
    up.sort(key=lambda d: d["scheduled_for"] or "0")
    past = [meetings.as_dict(db, m, user) for m in mine if m.status in ("ended", "cancelled")][:50]
    people = [{"id": u.id, "name": u.full_name or u.username, "ext": messaging.ext_of(db, u), "team": u.team, "role": roles.label(u)}
              for u in db.scalars(select(User).where(User.active.is_(True), User.id != user.id).order_by(User.full_name)) if meetings.allowed(db, u)[0]]
    c = meetings.cfg(db)
    return {"allowed": ok and c["enabled"], "camera": camera, "ready": meetings.configured(), "upcoming": up, "past": past, "people": people,
            "rules": {k: c[k] for k in ("max_participants", "waiting_room", "default_minutes", "max_minutes", "screen_share", "join_early_minutes")},
            "now": now.isoformat(timespec="minutes")}


@router.post("")
def schedule(request: Request, title: str = Body(...), people: list[int] = Body([]), when: str | None = Body(None), tz_minutes: int = Body(0),
             minutes: int | None = Body(None), waiting_room: bool | None = Body(None), moderators: list[int] = Body([]), agenda: str | None = Body(None),
             user: User = Depends(current_user), db: Session = Depends(get_db)):
    us = list(db.scalars(select(User).where(User.id.in_(people[:500]), User.active.is_(True))))
    try:
        m = meetings.create(db, user, "meeting", title, us, _when(when, tz_minutes), minutes, waiting_room, moderators, agenda)
    except meetings.Refused as e:
        raise HTTPException(422, str(e))
    _invite_messages(db, m, user, us)
    audit(db, user, "meeting_scheduled", m.id, f"{m.title} ({len(us)} invited)", client_ip(request))
    db.commit()
    return {"id": m.id}


@router.post("/call")
def video_call(request: Request, user_id: int = Body(..., embed=True), user: User = Depends(current_user), db: Session = Depends(get_db)):
    other = db.get(User, user_id)
    if other is None or not other.active or other.id == user.id:
        raise HTTPException(404, "No such person")
    try:
        m = meetings.create(db, user, "call", f"{user.full_name or user.username} and {other.full_name or other.username}", [other])
    except meetings.Refused as e:
        raise HTTPException(422, str(e))
    audit(db, user, "video_call", m.id, f"to user {other.id}", client_ip(request))
    db.commit()
    return {"id": m.id}


@router.get("/ringing")
def ringing(user: User = Depends(current_user), db: Session = Depends(get_db)):
    secs = int(meetings.cfg(db)["ring_seconds"])
    out = []
    for p in db.scalars(select(MeetingParticipant).where(MeetingParticipant.user_id == user.id, MeetingParticipant.state == "ringing")):
        if p.asked_at and datetime.utcnow() - p.asked_at <= timedelta(seconds=secs):
            m = db.get(Meeting, p.meeting_id)
            if m and m.status in ("scheduled", "live"):
                h = db.get(User, m.host_id)
                out.append({"id": m.id, "from": (h.full_name or h.username) if h else "Someone"})
    return {"calls": out}


@router.get("/settings")
def get_settings_(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return {"value": meetings.cfg(db), "can_edit": roles.profile_name(user) in ("admin", "security_admin"), "server": meetings.server_up(),
            "configured": meetings.configured(), "turn": bool(meetings.turn_servers(user))}


@router.post("/settings")
def save_settings(request: Request, value: dict = Body(..., embed=True), user: User = Depends(current_user), db: Session = Depends(get_db)):
    if roles.profile_name(user) not in ("admin", "security_admin"):
        raise HTTPException(403, "Meeting rules: system and security administrators")
    v = {**meetings.cfg(db), **value}
    try:
        v = {"enabled": bool(v["enabled"]), "max_participants": int(v["max_participants"]), "waiting_room": bool(v["waiting_room"]),
             "record_attendance": bool(v["record_attendance"]), "screen_share": bool(v["screen_share"]), "ring_seconds": int(v["ring_seconds"]),
             "default_minutes": int(v["default_minutes"]), "join_early_minutes": int(v["join_early_minutes"]), "max_minutes": int(v["max_minutes"])}
    except (KeyError, TypeError, ValueError):
        raise HTTPException(422, "Numbers for people and minutes")
    if not (2 <= v["max_participants"] <= 200 and 15 <= v["ring_seconds"] <= 120 and 5 <= v["default_minutes"] <= v["max_minutes"] <= 1440
            and 0 <= v["join_early_minutes"] <= 60):
        raise HTTPException(422, "2-200 people; ring 15-120 seconds; default length 5 minutes up to the longest (at most 1440); join early 0-60 minutes")
    settings_store.put(db, "meetings", v, user.username)
    audit(db, user, "setting_changed", "meetings", str(v), client_ip(request))
    db.commit()
    return {"value": v}


@router.get("/{mid}")
def detail(mid: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    m = _m(db, mid, user)
    d = meetings.as_dict(db, m, user)
    p = meetings.part(db, m, user)
    if p is not None or roles.profile_name(user) in ("admin", "security_admin", "auditor"):
        d["attendance"] = meetings.attendance(db, m)
        d["waiting"] = [a for a in d["attendance"] if a["state"] == "waiting"] if meetings.is_mod(p) else []
    else:
        d.pop("agenda", None)
    d["moderator"] = meetings.is_mod(p)
    return d


@router.post("/{mid}/join")
def join(mid: str, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    m = _m(db, mid, user)
    try:
        r = meetings.join(db, m, user)
    except meetings.Refused as e:
        db.commit()
        raise HTTPException(422, str(e))
    except Exception as e:      # video server not reachable
        raise HTTPException(503, f"The video server isn't answering ({type(e).__name__}). Ask the system administrator: sudo fastpay-blue status")
    if r["state"] == "admitted":
        https = request.headers.get("x-forwarded-proto", request.url.scheme) == "https"
        r["url"] = meetings.public_url(request.headers.get("host"), https)
        r["ice_servers"] = meetings.turn_servers(user)
        audit(db, user, "meeting_joined", m.id, m.title, client_ip(request))
    db.commit()
    return r


@router.post("/{mid}/decline")
def decline(mid: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    m = _m(db, mid, user, need_member=True)
    p = meetings.part(db, m, user)
    if p and p.state in ("ringing", "invited"):
        p.state = "declined"
        if m.kind == "call":
            meetings.end(db, m, None)
    db.commit()
    return {"ok": True}


@router.post("/{mid}/admit")
def admit(mid: str, request: Request, user_id: int = Body(...), allow: bool = Body(True), user: User = Depends(current_user), db: Session = Depends(get_db)):
    m = _m(db, mid, user, need_member=True)
    try:
        meetings.admit(db, m, user, user_id, allow)
    except meetings.Refused as e:
        raise HTTPException(422, str(e))
    audit(db, user, "meeting_admitted" if allow else "meeting_refused_entry", m.id, f"user {user_id}", client_ip(request))
    db.commit()
    return {"ok": True}


@router.post("/{mid}/moderate")
def moderate(mid: str, request: Request, user_id: int = Body(...), action: str = Body(...), user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Host and moderators: mute someone's microphone, remove them, or make them a moderator."""
    m = _m(db, mid, user, need_member=True)
    if not meetings.is_mod(meetings.part(db, m, user)):
        raise HTTPException(403, "Only the host and moderators")
    target = db.scalar(select(MeetingParticipant).where(MeetingParticipant.meeting_id == m.id, MeetingParticipant.user_id == user_id))
    if target is None:
        raise HTTPException(404, "That person isn't in this meeting")
    if target.role == "host" and action != "mute":
        raise HTTPException(422, "The host can't be removed or changed")
    try:
        if action == "mute":
            n = meetings.mute(m, f"u{user_id}")
        elif action == "remove":
            target.state = "removed"
            meetings.remove(m, f"u{user_id}")
            n = 1
        elif action in ("make_moderator", "make_attendee"):
            target.role = "moderator" if action == "make_moderator" else "attendee"
            n = 1
        else:
            raise HTTPException(422, "Actions: mute, remove, make_moderator, make_attendee")
    except meetings.Refused as e:
        raise HTTPException(422, str(e))
    audit(db, user, f"meeting_{action}", m.id, f"user {user_id}", client_ip(request))
    db.commit()
    return {"ok": True, "changed": n}


@router.post("/{mid}/end")
def end(mid: str, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    m = _m(db, mid, user, need_member=True)
    try:
        meetings.end(db, m, user)
    except meetings.Refused as e:
        raise HTTPException(403, str(e))
    audit(db, user, "meeting_ended", m.id, m.title, client_ip(request))
    db.commit()
    return {"ok": True}


@router.get("/{mid}/attendance.csv")
def attendance_csv(mid: str, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    m = _m(db, mid, user, need_member=True)
    if not (meetings.is_mod(meetings.part(db, m, user)) or roles.profile_name(user) in ("admin", "security_admin", "auditor", "manager")):
        raise HTTPException(403, "Attendance: the host, moderators and managers")
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["meeting", "title", "name", "role", "attended", "joins", "minutes", "first_joined_utc"])
    for a in meetings.attendance(db, m):
        w.writerow([m.id, m.title, a["name"], a["role"], "yes" if a["attended"] else "no", a["joins"], a["minutes"], a["first_joined"] or ""])
    audit(db, user, "meeting_attendance_exported", m.id, m.title, client_ip(request))
    db.commit()
    return Response(out.getvalue(), media_type="text/csv", headers={"Content-Disposition": f'attachment; filename="attendance-{m.id}.csv"'})


@events.post("/api/meetings/events", include_in_schema=False)
async def video_server_report(request: Request):
    """The video server's reports (LiveKit webhooks), signed with the shared secret; from this machine only."""
    body = await request.body()
    host = request.client.host if request.client else ""
    if host not in ("127.0.0.1", "::1", "testclient"):
        raise HTTPException(403, "Local only")
    try:
        ev = meetings.verify_event(body, request.headers.get("authorization"))
    except Exception:
        raise HTTPException(401, "Not signed by the video server")
    with dbm.system_session() as db:
        r = meetings.on_event(db, ev)
        db.commit()
    return {"ok": True, "result": r}
