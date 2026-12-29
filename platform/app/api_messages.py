"""9.0: staff messaging API (/api/messages) and the Messages page."""
from __future__ import annotations

from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import messaging, roles, settings_store
from .db import get_db
from .models import CrmFile, Message, MsgChannel, MsgMember, User
from .security import audit, client_ip, current_user

router = APIRouter(prefix="/api/messages")


def _me(user: User = Depends(current_user), db: Session = Depends(get_db)) -> User:
    if not messaging.allowed(db, user):
        raise HTTPException(403, "Staff messaging is switched off for your extension. Ask a telephony administrator.")
    return user


def _ch(db: Session, cid: int, user: User) -> MsgChannel:
    ch = db.get(MsgChannel, cid)
    if ch is None or messaging.member(db, ch, user) is None:
        raise HTTPException(404, "No such conversation")
    return ch


def _r(e: messaging.Refused):
    raise HTTPException(422, str(e))


@router.get("")
def overview(user: User = Depends(_me), db: Session = Depends(get_db)):
    messaging.sync_departments(db)
    db.commit()
    people = [{"id": u.id, "name": u.full_name or u.username, "ext": messaging.ext_of(db, u), "role": roles.label(u), "team": u.team}
              for u in db.scalars(select(User).where(User.active.is_(True), User.id != user.id).order_by(User.full_name)) if messaging.allowed(db, u)]
    c = messaging.cfg(db)
    return {"channels": messaging.channels_for(db, user), "people": people, "me": {"id": user.id, "ext": messaging.ext_of(db, user)},
            "rules": {"edit_minutes": c["edit_minutes"], "delete_own": c["delete_own"], "max_file_mb": c["max_file_mb"], "retention_days": c["retention_days"]}}


@router.get("/unread")
def unread(user: User = Depends(current_user), db: Session = Depends(get_db)):
    if not messaging.allowed(db, user):
        return {"unread": 0}
    return {"unread": sum(c["unread"] for c in messaging.channels_for(db, user) if not c["muted"])}


@router.post("/direct")
def open_direct(user_id: int = Body(..., embed=True), user: User = Depends(_me), db: Session = Depends(get_db)):
    other = db.get(User, user_id)
    if other is None or not other.active:
        raise HTTPException(404, "No such person")
    try:
        ch = messaging.direct(db, user, other)
    except messaging.Refused as e:
        _r(e)
    db.commit()
    return {"id": ch.id}


@router.post("/groups")
def new_group(request: Request, name: str = Body(...), people: list[int] = Body(...), user: User = Depends(_me), db: Session = Depends(get_db)):
    us = list(db.scalars(select(User).where(User.id.in_(people[:200]), User.active.is_(True))))
    try:
        ch = messaging.group(db, user, name, us)
    except messaging.Refused as e:
        _r(e)
    audit(db, user, "message_group_created", str(ch.id), f"{name[:60]} ({len(us)} people)", client_ip(request))
    db.commit()
    return {"id": ch.id}


@router.get("/{cid:int}")
def history(cid: int, before: int | None = None, after: int | None = None, user: User = Depends(_me), db: Session = Depends(get_db)):
    """The conversation's messages (newest 50, or older / newer than an id). Fetching marks them delivered."""
    ch = _ch(db, cid, user)
    st = select(Message).where(Message.channel_id == ch.id)
    if before:
        st = st.where(Message.id < before)
    if after:
        st = st.where(Message.id > after)
    rows = list(db.scalars(st.order_by(Message.id.desc()).limit(50)))[::-1]
    mm = messaging.member(db, ch, user)
    if rows and rows[-1].id > (mm.last_delivered_id or 0):
        mm.last_delivered_id = rows[-1].id
    members = list(db.scalars(select(MsgMember).where(MsgMember.channel_id == ch.id)))
    nm = messaging.names(db, {m.sender_id for m in rows} | {m.user_id for m in members})
    db.commit()
    return {"id": ch.id, "kind": ch.kind, "title": ch.name, "members": [nm.get(m.user_id, {}) | {"role": m.role} for m in members],
            "messages": [messaging.as_dict(db, m, user, members, nm) for m in rows], "more": len(rows) == 50 and not after}


@router.post("/{cid:int}")
def send(cid: int, body: str = Body("", embed=True), reply_to: int | None = Body(None, embed=True), user: User = Depends(_me), db: Session = Depends(get_db)):
    ch = _ch(db, cid, user)
    try:
        m = messaging.send(db, ch, user, body, reply_to=reply_to)
    except messaging.Refused as e:
        _r(e)
    db.commit()
    return {"id": m.id}


@router.post("/{cid:int}/file")
async def send_file(cid: int, request: Request, file: UploadFile = File(...), body: str = Form(""), user: User = Depends(_me), db: Session = Depends(get_db)):
    from . import crm
    ch = _ch(db, cid, user)
    data = await file.read()
    if len(data) > int(messaging.cfg(db)["max_file_mb"]) * 1024 * 1024:
        raise HTTPException(422, f"Up to {messaging.cfg(db)['max_file_mb']} MB per file")
    try:
        f = crm.save_file(db, data, file.filename or "file", file.content_type or "", user.username, kind="chat")
        m = messaging.send(db, ch, user, body, file=f)
    except (crm.Refused, messaging.Refused) as e:
        raise HTTPException(422, str(e))
    audit(db, user, "message_file_sent", str(ch.id), f"{f.filename} ({f.size} bytes)", client_ip(request))
    db.commit()
    return {"id": m.id}


@router.post("/{cid:int}/read")
def mark_read(cid: int, up_to: int = Body(..., embed=True), user: User = Depends(_me), db: Session = Depends(get_db)):
    messaging.read_up_to(db, _ch(db, cid, user), user, up_to)
    db.commit()
    return {"ok": True}


@router.post("/{cid:int}/mute")
def mute(cid: int, muted: bool = Body(..., embed=True), user: User = Depends(_me), db: Session = Depends(get_db)):
    messaging.member(db, _ch(db, cid, user), user).muted = muted
    db.commit()
    return {"ok": True}


@router.post("/{cid:int}/members")
def add_members(cid: int, people: list[int] = Body(..., embed=True), user: User = Depends(_me), db: Session = Depends(get_db)):
    ch = _ch(db, cid, user)
    if ch.kind != "group" or messaging.member(db, ch, user).role != "owner":
        raise HTTPException(403, "Only the group's owner adds people")
    for u in db.scalars(select(User).where(User.id.in_(people[:200]), User.active.is_(True))):
        if messaging.member(db, ch, u) is None and messaging.allowed(db, u):
            db.add(MsgMember(channel_id=ch.id, user_id=u.id))
    db.commit()
    return {"ok": True}


@router.post("/{cid:int}/leave")
def leave(cid: int, user: User = Depends(_me), db: Session = Depends(get_db)):
    ch = _ch(db, cid, user)
    if ch.kind != "group":
        raise HTTPException(422, "You can leave groups only")
    db.delete(messaging.member(db, ch, user))
    db.commit()
    return {"ok": True}


@router.post("/m/{mid:int}/edit")
def edit(mid: int, body: str = Body(..., embed=True), user: User = Depends(_me), db: Session = Depends(get_db)):
    m = db.get(Message, mid)
    if m is None:
        raise HTTPException(404, "No such message")
    _ch(db, m.channel_id, user)
    try:
        messaging.edit(db, m, user, body)
    except messaging.Refused as e:
        _r(e)
    db.commit()
    return {"ok": True}


@router.delete("/m/{mid:int}")
def delete(mid: int, request: Request, user: User = Depends(_me), db: Session = Depends(get_db)):
    m = db.get(Message, mid)
    if m is None:
        raise HTTPException(404, "No such message")
    if roles.profile_name(user) not in ("admin", "security_admin"):
        _ch(db, m.channel_id, user)
    try:
        messaging.delete(db, m, user)
    except messaging.Refused as e:
        raise HTTPException(403, str(e))
    audit(db, user, "message_deleted", str(m.channel_id), f"message {m.id}", client_ip(request))
    db.commit()
    return {"ok": True}


@router.get("/search")
def search(q: str, user: User = Depends(_me), db: Session = Depends(get_db)):
    rows = messaging.search(db, user, q)
    nm = messaging.names(db, {m.sender_id for m in rows})
    return {"results": [{"id": m.id, "channel": m.channel_id, "from": nm.get(m.sender_id, {}), "at": m.created_at.isoformat(timespec="minutes"),
                         "body": m.body[:300]} for m in rows]}


@router.get("/files/{fid}")
def file(fid: str, request: Request, user: User = Depends(_me), db: Session = Depends(get_db)):
    from . import crm
    m = db.scalar(select(Message).where(Message.file_id == fid, Message.deleted_at.is_(None)))
    f = db.get(CrmFile, fid)
    if m is None or f is None or f.deleted_at:
        raise HTTPException(404, "No such file")
    _ch(db, m.channel_id, user)
    data = crm.read_file(f)
    audit(db, user, "message_file_downloaded", str(m.channel_id), f.filename, client_ip(request))
    db.commit()
    return Response(data, media_type="application/octet-stream", headers={"Content-Disposition": f'attachment; filename="{f.filename.replace(chr(34), "")}"',
                                                                          "X-Content-Type-Options": "nosniff"})


@router.get("/settings")
def get_settings_(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return {"value": messaging.cfg(db), "can_edit": roles.profile_name(user) in ("admin", "security_admin")}


@router.post("/settings")
def save_settings(request: Request, value: dict = Body(..., embed=True), user: User = Depends(current_user), db: Session = Depends(get_db)):
    if roles.profile_name(user) not in ("admin", "security_admin"):
        raise HTTPException(403, "Messaging rules: system and security administrators")
    v = {**messaging.cfg(db), **value}
    try:
        v = {"retention_days": int(v["retention_days"]), "edit_minutes": int(v["edit_minutes"]), "delete_own": bool(v["delete_own"]),
             "max_file_mb": int(v["max_file_mb"]), "department_channels": bool(v["department_channels"])}
    except (TypeError, ValueError, KeyError):
        raise HTTPException(422, "Numbers for days, minutes and MB")
    if not (0 <= v["retention_days"] <= 3650 and 0 <= v["edit_minutes"] <= 1440 and 1 <= v["max_file_mb"] <= 50):
        raise HTTPException(422, "Keep 0-3650 days (0 = for ever), edit within 0-1440 minutes, files 1-50 MB")
    settings_store.put(db, "messaging", v, user.username)
    audit(db, user, "setting_changed", "messaging", str(v), client_ip(request))
    db.commit()
    return {"value": v}
