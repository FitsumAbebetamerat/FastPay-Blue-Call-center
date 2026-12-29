"""9.0: staff messaging: one-to-one, groups and department channels, files, delivery and read receipts, search, edits and
deletion under the organisation's rules, and retention. Who may use it follows each person's extension (service "text").

Every staff member is tied to their extension identity: messages show the sender's extension, and a person whose extension
has messaging switched off can neither send nor read.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta

from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session

from . import settings_store
from .models import CrmFile, Message, MsgChannel, MsgMember, User


class Refused(Exception):
    pass


def cfg(db: Session) -> dict:
    return settings_store.get(db, "messaging")


def allowed(db: Session, user: User) -> bool:
    from . import extmgr
    if not user.active:
        return False
    e = extmgr.for_user(db, user, create=False)     # administrators without a phone have no extension: messaging still allowed
    return bool(extmgr.effective(e)[0].get("text", True)) if e else True


def ext_of(db: Session, user: User) -> str | None:
    from .phone import extension, has_phone
    return extension(db, user) if has_phone(user) else None


def member(db: Session, ch: MsgChannel, user: User) -> MsgMember | None:
    return db.scalar(select(MsgMember).where(MsgMember.channel_id == ch.id, MsgMember.user_id == user.id))


def sync_departments(db: Session) -> None:
    """Department channels follow the teams in Staff & access: everyone in a team is a member."""
    if not cfg(db).get("department_channels", True):
        return
    teams = {}
    for u in db.scalars(select(User).where(User.active.is_(True), User.team.is_not(None))):
        if u.team and u.team.strip():
            teams.setdefault(u.team.strip(), []).append(u)
    for team, people in teams.items():
        ch = db.scalar(select(MsgChannel).where(MsgChannel.kind == "department", MsgChannel.department == team))
        if ch is None:
            ch = MsgChannel(kind="department", name=team, department=team, created_at=datetime.utcnow())
            db.add(ch)
            db.flush()
        have = set(db.scalars(select(MsgMember.user_id).where(MsgMember.channel_id == ch.id)))
        want = {u.id for u in people}
        for uid in want - have:
            db.add(MsgMember(channel_id=ch.id, user_id=uid))
        for uid in have - want:
            db.execute(MsgMember.__table__.delete().where(MsgMember.channel_id == ch.id, MsgMember.user_id == uid))


def direct(db: Session, me: User, other: User) -> MsgChannel:
    if other.id == me.id:
        raise Refused("Pick someone else")
    if not allowed(db, other):
        raise Refused(f"{other.full_name} can't use staff messaging (switched off for their extension)")
    key = ":".join(str(x) for x in sorted((me.id, other.id)))
    ch = db.scalar(select(MsgChannel).where(MsgChannel.kind == "direct", MsgChannel.direct_key == key))
    if ch is None:
        ch = MsgChannel(kind="direct", direct_key=key, created_by=me.id)
        db.add(ch)
        db.flush()
        db.add_all([MsgMember(channel_id=ch.id, user_id=me.id), MsgMember(channel_id=ch.id, user_id=other.id)])
        db.flush()
    return ch


def group(db: Session, me: User, name: str, people: list[User]) -> MsgChannel:
    name = (name or "").strip()
    if not 2 <= len(name) <= 80:
        raise Refused("Group name: 2-80 characters")
    if not people:
        raise Refused("Add at least one person")
    ch = MsgChannel(kind="group", name=name, created_by=me.id)
    db.add(ch)
    db.flush()
    db.add(MsgMember(channel_id=ch.id, user_id=me.id, role="owner"))
    for p in {p.id: p for p in people if p.id != me.id}.values():
        if not allowed(db, p):
            raise Refused(f"{p.full_name} can't use staff messaging")
        db.add(MsgMember(channel_id=ch.id, user_id=p.id))
    db.flush()
    return ch


def send(db: Session, ch: MsgChannel, me: User, body: str, file: CrmFile | None = None, reply_to: int | None = None) -> Message:
    if ch.archived:
        raise Refused("This conversation is closed")
    if member(db, ch, me) is None:
        raise Refused("You aren't in this conversation")
    body = (body or "").strip()
    if not body and file is None:
        raise Refused("Write something or attach a file")
    if len(body) > 4000:
        raise Refused("Up to 4000 characters")
    if reply_to and not db.scalar(select(Message.id).where(Message.id == reply_to, Message.channel_id == ch.id)):
        raise Refused("That message isn't in this conversation")
    m = Message(channel_id=ch.id, sender_id=me.id, body=body, file_id=file.id if file else None, reply_to=reply_to)
    db.add(m)
    db.flush()
    ch.last_message_at = m.created_at
    mm = member(db, ch, me)
    mm.last_read_id = mm.last_delivered_id = m.id
    return m


def edit(db: Session, m: Message, me: User, body: str) -> None:
    c = cfg(db)
    if m.sender_id != me.id:
        raise Refused("Only the sender can edit a message")
    if m.deleted_at:
        raise Refused("This message was deleted")
    if datetime.utcnow() - m.created_at > timedelta(minutes=int(c["edit_minutes"])):
        raise Refused(f"Messages can be edited for {c['edit_minutes']} minutes after sending")
    body = (body or "").strip()
    if not 1 <= len(body) <= 4000:
        raise Refused("1-4000 characters")
    m.body, m.edited_at = body, datetime.utcnow()


def delete(db: Session, m: Message, me: User) -> None:
    from . import roles
    c = cfg(db)
    mine = m.sender_id == me.id
    admin = roles.profile_name(me) in ("admin", "security_admin")
    if not ((mine and c.get("delete_own", True)) or admin):
        raise Refused("Only the sender (if allowed) or an administrator can delete a message")
    m.deleted_at, m.deleted_by, m.body = datetime.utcnow(), me.username, ""


def read_up_to(db: Session, ch: MsgChannel, me: User, mid: int) -> None:
    mm = member(db, ch, me)
    if mm is not None and mid > (mm.last_read_id or 0):
        mm.last_read_id = mid
        mm.last_delivered_id = max(mm.last_delivered_id or 0, mid)


def channels_for(db: Session, me: User) -> list[dict]:
    rows = []
    mine = list(db.scalars(select(MsgMember).where(MsgMember.user_id == me.id)))
    ids = [m.channel_id for m in mine]
    if not ids:
        return []
    chans = {c.id: c for c in db.scalars(select(MsgChannel).where(MsgChannel.id.in_(ids), MsgChannel.archived.is_(False)))}
    unread = dict(db.execute(select(Message.channel_id, func.count()).join(MsgMember, (MsgMember.channel_id == Message.channel_id) & (MsgMember.user_id == me.id))
                             .where(Message.channel_id.in_(ids), Message.id > MsgMember.last_read_id, Message.sender_id != me.id, Message.deleted_at.is_(None))
                             .group_by(Message.channel_id)).all())
    for mm in mine:
        c = chans.get(mm.channel_id)
        if c is None:
            continue
        title, other = c.name, None
        if c.kind == "direct":
            oid = next((int(x) for x in (c.direct_key or "").split(":") if x and int(x) != me.id), None)
            other = db.get(User, oid) if oid else None
            title = (other.full_name or other.username) if other else "(left)"
        last = db.scalar(select(Message).where(Message.channel_id == c.id, Message.deleted_at.is_(None)).order_by(Message.id.desc()).limit(1))
        rows.append({"id": c.id, "kind": c.kind, "title": title, "unread": unread.get(c.id, 0), "muted": mm.muted,
                     "with": {"id": other.id, "ext": ext_of(db, other), "role": other.role} if other else None,
                     "last": {"text": (last.body or ("📎 file" if last.file_id else ""))[:80], "at": last.created_at.isoformat(timespec="minutes")} if last else None,
                     "at": (c.last_message_at or c.created_at).isoformat(timespec="seconds")})
    rows.sort(key=lambda r: r["at"], reverse=True)
    return rows


def as_dict(db: Session, m: Message, me: User, members: list[MsgMember], names: dict) -> dict:
    out = {"id": m.id, "channel": m.channel_id, "from": names.get(m.sender_id, {}), "mine": m.sender_id == me.id, "at": m.created_at.isoformat(timespec="seconds"),
           "body": "" if m.deleted_at else m.body, "deleted": bool(m.deleted_at), "edited": bool(m.edited_at), "reply_to": m.reply_to}
    if m.file_id and not m.deleted_at:
        f = db.get(CrmFile, m.file_id)
        out["file"] = {"id": f.id, "name": f.filename, "size": f.size, "type": f.content_type} if f else None
    if m.sender_id == me.id:
        others = [x for x in members if x.user_id != me.id]
        out["receipt"] = ("read" if others and all((x.last_read_id or 0) >= m.id for x in others) else
                          "delivered" if others and all((x.last_delivered_id or 0) >= m.id for x in others) else "sent")
        out["read_by"] = sum(1 for x in others if (x.last_read_id or 0) >= m.id)
    return out


def names(db: Session, ids) -> dict:
    out = {}
    for u in db.scalars(select(User).where(User.id.in_(list(ids)))):
        out[u.id] = {"id": u.id, "name": u.full_name or u.username, "ext": ext_of(db, u)}
    return out


def search(db: Session, me: User, q: str, limit: int = 50) -> list[Message]:
    ids = list(db.scalars(select(MsgMember.channel_id).where(MsgMember.user_id == me.id)))
    if not ids or len(q.strip()) < 2:
        return []
    return list(db.scalars(select(Message).where(Message.channel_id.in_(ids), Message.deleted_at.is_(None), Message.body.ilike(f"%{q.strip()}%"))
                           .order_by(Message.id.desc()).limit(limit)))


def purge(db: Session) -> int:
    """Jobs: messages older than the retention period are removed (files too)."""
    days = int(cfg(db).get("retention_days") or 0)
    if days <= 0:
        return 0
    cut = datetime.utcnow() - timedelta(days=days)
    old = list(db.scalars(select(Message).where(Message.created_at < cut)))
    for m in old:
        if m.file_id:
            f = db.get(CrmFile, m.file_id)
            if f is not None and not f.deleted_at:
                f.deleted_at = datetime.utcnow()
                try:
                    from .crm import folder
                    (folder() / f.id).unlink(missing_ok=True)
                except OSError:
                    pass
        db.delete(m)
    return len(old)
