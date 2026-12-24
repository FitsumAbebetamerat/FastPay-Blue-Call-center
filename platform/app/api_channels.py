"""Inbox (agents, supervisors, managers, administrators), channel setup (administrators) and the WhatsApp webhook (Meta)."""
from __future__ import annotations

import re
from datetime import datetime

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, PlainTextResponse
from sqlalchemy import false, func, or_, select
from sqlalchemy.orm import Session

from . import channels, mailer, settings_store
from .api_v2 import _cust_row
from .db import get_db
from .models import Case, ChannelMessage, Conversation, Customer, User
from .security import audit, mask_phone, require, sees_full_pii
from .sla import create_case

router = APIRouter(prefix="/api")
INBOX_ROLES = ("agent", "supervisor", "manager", "admin")
LEADS = ("supervisor", "manager", "admin")


def _ip(r: Request):
    return r.client.host if r.client else None


def _mask_handle(conv: Conversation, user: User) -> str:
    h = conv.contact_handle or conv.contact_key
    if sees_full_pii(user):
        return h
    if conv.channel == "whatsapp":
        return mask_phone(h)
    if conv.channel == "email" and "@" in h:
        local, _, dom = h.partition("@")
        return local[:2] + "***@" + dom
    return h


def _row(db: Session, conv: Conversation, user: User, last: ChannelMessage | None = None) -> dict:
    last = last or db.scalar(select(ChannelMessage).where(ChannelMessage.conversation_id == conv.id, ChannelMessage.direction != "note")
                             .order_by(ChannelMessage.created_at.desc()))
    return {"id": conv.id, "channel": conv.channel, "name": conv.contact_name or _mask_handle(conv, user), "handle": _mask_handle(conv, user),
            "subject": conv.subject, "status": conv.status, "assigned_to": conv.assigned_to, "unread": conv.unread, "customer_id": conv.customer_id,
            "last_at": conv.last_message_at.isoformat() + "Z", "window": channels.window(conv),
            "preview": ((("You: " if last.direction == "out" else "") + (last.body or ("📎 " + ", ".join(a.get("name", "") for a in last.attachments or [])))
                         )[:140] if last else ""),
            "last_dir": last.direction if last else None}


def _get(db: Session, cid: str, user: User) -> Conversation:
    conv = db.get(Conversation, cid)
    if not conv:
        raise HTTPException(404, "No such conversation")
    if user.role == "agent" and conv.assigned_to not in (None, user.username):
        raise HTTPException(403, f"This conversation is with {conv.assigned_to}.")
    return conv


@router.get("/inbox")
def inbox(view: str = Query("mine", pattern="^(mine|unassigned|all|closed)$"), channel: str = Query("", pattern="^(|whatsapp|telegram|email)$"),
          q: str = Query("", max_length=80), user: User = Depends(require(*INBOX_ROLES)), db: Session = Depends(get_db)):
    st = select(Conversation).where(channels.visible(user))
    if view == "mine":
        st = st.where(Conversation.assigned_to == user.username, Conversation.status != "closed")
    elif view == "unassigned":
        st = st.where(Conversation.assigned_to.is_(None), Conversation.status != "closed")
    elif view == "all":
        st = st.where(Conversation.status != "closed")
    else:
        st = st.where(Conversation.status == "closed")
    if channel:
        st = st.where(Conversation.channel == channel)
    if q.strip():
        like = f"%{q.strip()}%"
        st = st.where(or_(Conversation.contact_name.ilike(like), Conversation.customer_id.ilike(like), Conversation.subject.ilike(like),
                          Conversation.contact_handle.ilike(like) if sees_full_pii(user) else false()))
    rows = list(db.scalars(st.order_by(Conversation.last_message_at.desc()).limit(200)))
    c = channels.cfg(db)
    return {"items": [_row(db, r, user) for r in rows], "counts": channels.counts(db, user),
            "channels": {k: bool(c[k].get("enabled")) for k in channels.NAMES}, "lead": user.role in LEADS, "me": user.username}


@router.get("/inbox/agents")
def inbox_agents(user: User = Depends(require(*LEADS)), db: Session = Depends(get_db)):
    rows = db.scalars(select(User).where(User.active.is_(True), User.role.in_(("agent", "supervisor"))).order_by(User.full_name))
    load = dict(db.execute(select(Conversation.assigned_to, func.count()).where(Conversation.status != "closed").group_by(Conversation.assigned_to)).all())
    return [{"username": u.username, "name": u.full_name, "role": u.role, "status": u.status, "open": load.get(u.username, 0)} for u in rows]


@router.get("/inbox/templates")
def inbox_templates(user: User = Depends(require(*INBOX_ROLES)), db: Session = Depends(get_db)):
    return {"templates": channels.cfg(db)["whatsapp"]["templates"]}


@router.get("/inbox/{cid}")
def conversation(cid: str, user: User = Depends(require(*INBOX_ROLES)), db: Session = Depends(get_db)):
    conv = _get(db, cid, user)
    if conv.assigned_to == user.username:
        conv.unread = 0
        db.commit()
    msgs = db.scalars(select(ChannelMessage).where(ChannelMessage.conversation_id == conv.id).order_by(ChannelMessage.created_at))
    cust = db.get(Customer, conv.customer_id) if conv.customer_id else None
    earlier = db.scalars(select(Conversation).where(Conversation.id != conv.id, or_(
        (Conversation.channel == conv.channel) & (Conversation.contact_key == conv.contact_key),
        (Conversation.customer_id == conv.customer_id) if conv.customer_id else false())).order_by(Conversation.last_message_at.desc()).limit(10))
    c = channels.cfg(db)
    case = db.get(Case, conv.case_id) if conv.case_id else None
    return {**_row(db, conv, user), "messages": [{
        "id": m.id, "dir": m.direction, "body": m.body, "author": m.author, "status": m.status, "error": m.error, "template": m.template,
        "at": m.created_at.isoformat() + "Z", "files": [a for a in (m.attachments or []) if "name" in a]} for m in msgs],
        "customer": _cust_row(cust, user) | {"risk": cust.risk_level} if cust else None,
        "case": {"id": case.id, "status": case.status, "category": case.category, "priority": case.priority} if case else None,
        "earlier": [{"id": e.id, "channel": e.channel, "status": e.status, "at": e.last_message_at.isoformat() + "Z", "subject": e.subject}
                    for e in earlier if user.role != "agent" or e.assigned_to in (None, user.username)],
        "templates": c["whatsapp"]["templates"] if conv.channel == "whatsapp" else [],
        "quick_replies": c["general"]["quick_replies"], "can_assign": user.role in LEADS,
        "case_types": list(settings_store.get(db, "sla")["category_priority"])}


def _reply_out(m: ChannelMessage) -> dict:
    return {"id": m.id, "status": m.status, "error": m.error}


@router.post("/inbox/{cid}/reply")
def reply(cid: str, request: Request, text: str = Body("", embed=True), template: str | None = Body(None, embed=True), params: list[str] | None = Body(None, embed=True),
          user: User = Depends(require(*INBOX_ROLES)), db: Session = Depends(get_db)):
    conv = _get(db, cid, user)
    try:
        m = channels.send(db, conv, user, text, template=template, params=params)
    except channels.Invalid as e:
        raise HTTPException(422, str(e))
    audit(db, user, "message_sent", conv.id, f"{conv.channel} {m.status}" + (f" template {template}" if template else ""), _ip(request))
    db.commit()
    return _reply_out(m)


@router.post("/inbox/{cid}/note")
def note(cid: str, text: str = Body(..., embed=True, min_length=1, max_length=4000), user: User = Depends(require(*INBOX_ROLES)), db: Session = Depends(get_db)):
    conv = _get(db, cid, user)
    import uuid
    db.add(ChannelMessage(id=uuid.uuid4().hex, conversation_id=conv.id, direction="note", body=text.strip(), author=user.username, status="note", attempts=0))
    db.commit()
    return {"ok": True}


@router.post("/inbox/{cid}/assign")
def assign(cid: str, request: Request, username: str | None = Body(None, embed=True), user: User = Depends(require(*INBOX_ROLES)), db: Session = Depends(get_db)):
    conv = _get(db, cid, user)
    if user.role not in LEADS:
        if username not in (user.username, None):
            raise HTTPException(403, "Agents can take a conversation or hand it back; a supervisor assigns it to someone else.")
        if username and conv.assigned_to and conv.assigned_to != user.username:
            raise HTTPException(409, f"{conv.assigned_to} already took it.")
    if username:
        who = db.scalar(select(User).where(User.username == username, User.active.is_(True)))
        if not who or who.role not in ("agent", "supervisor", "manager", "admin"):
            raise HTTPException(404, "No such active person")
    conv.assigned_to = username
    if username == user.username:
        conv.unread = 0
    audit(db, user, "conversation_assigned", conv.id, username or "unassigned", _ip(request))
    db.commit()
    return {"ok": True, "assigned_to": username}


@router.post("/inbox/{cid}/status")
def set_status(cid: str, request: Request, status: str = Body(..., embed=True, pattern="^(open|pending|closed)$"), user: User = Depends(require(*INBOX_ROLES)),
               db: Session = Depends(get_db)):
    conv = _get(db, cid, user)
    conv.status = status
    conv.closed_at = datetime.utcnow() if status == "closed" else None
    if status == "closed":
        conv.unread = 0
    audit(db, user, "conversation_" + status, conv.id, None, _ip(request))
    db.commit()
    return {"ok": True}


@router.post("/inbox/{cid}/customer")
def link_customer(cid: str, request: Request, customer_id: str | None = Body(None, embed=True), user: User = Depends(require(*INBOX_ROLES)), db: Session = Depends(get_db)):
    conv = _get(db, cid, user)
    if customer_id:
        cust = db.get(Customer, customer_id.strip().upper())
        if not cust:
            raise HTTPException(404, "No customer with that ID")
        customer_id = cust.id
    conv.customer_id = customer_id
    audit(db, user, "conversation_customer", conv.id, customer_id or "unlinked", _ip(request))
    db.commit()
    return {"ok": True}


@router.post("/inbox/{cid}/case")
def make_case(cid: str, request: Request, category: str = Body(..., embed=True), description: str = Body(..., embed=True, min_length=5, max_length=2000),
              user: User = Depends(require("agent", "supervisor", "manager")), db: Session = Depends(get_db)):
    conv = _get(db, cid, user)
    if category not in settings_store.get(db, "sla")["category_priority"]:
        raise HTTPException(422, "Unknown case type")
    c = create_case(db, category, customer_id=conv.customer_id, created_by=user.username,
                    description=f"[{channels.NAMES[conv.channel]} conversation {conv.id[:8]}] {description}",
                    assignee_id=user.id if user.role == "agent" else None)
    conv.case_id = c.id
    audit(db, user, "case_created", c.id, f"{category} from {conv.channel} conversation {conv.id}", _ip(request))
    db.commit()
    return {"id": c.id, "priority": c.priority, "department": c.department}


@router.post("/inbox/new")
def start(request: Request, channel: str = Body(..., embed=True, pattern="^(whatsapp|email)$"), to: str = Body(..., embed=True, max_length=254),
          subject: str = Body("", embed=True, max_length=200), text: str = Body("", embed=True), template: str | None = Body(None, embed=True),
          params: list[str] | None = Body(None, embed=True), customer_id: str | None = Body(None, embed=True),
          user: User = Depends(require(*INBOX_ROLES)), db: Session = Depends(get_db)):
    """Start a conversation: email to an address, or WhatsApp to a number with an approved template (Meta's rule)."""
    import uuid
    to = to.strip()
    if channel == "whatsapp":
        key = channels.digits(to)
        if not 8 <= len(key) <= 15:
            raise HTTPException(422, "WhatsApp number: the full international number, e.g. +1 202 555 0123.")
        if not template:
            raise HTTPException(422, "A new WhatsApp conversation must start with an approved template.")
        handle = "+" + key
    else:
        key = to.lower()
        if not mailer.EMAIL_RE.match(key):
            raise HTTPException(422, "Not a valid email address.")
        if not subject.strip():
            raise HTTPException(422, "Give the email a subject.")
        handle = key
    if customer_id and not db.get(Customer, customer_id):
        raise HTTPException(404, "No customer with that ID")
    conv = Conversation(id=uuid.uuid4().hex, channel=channel, contact_key=key, contact_handle=handle, status="pending", unread=0,
                        assigned_to=user.username, subject=subject.strip() or None, last_message_at=datetime.utcnow(),
                        customer_id=customer_id or channels.match_customer(db, channel, key))
    db.add(conv)
    db.flush()
    try:
        m = channels.send(db, conv, user, text, template=template, params=params)
    except channels.Invalid as e:
        db.rollback()
        raise HTTPException(422, str(e))
    audit(db, user, "conversation_started", conv.id, f"{channel} {m.status}", _ip(request))
    db.commit()
    return {"id": conv.id, **_reply_out(m)}


@router.post("/inbox/messages/{mid}/retry")
def retry(mid: str, user: User = Depends(require(*INBOX_ROLES)), db: Session = Depends(get_db)):
    m = db.get(ChannelMessage, mid)
    if not m or m.direction != "out":
        raise HTTPException(404, "No such message")
    conv = _get(db, m.conversation_id, user)
    channels.attempt(db, channels.cfg(db), conv, m)
    db.commit()
    return _reply_out(m)


@router.get("/inbox/files/{mid}/{name}")
def file(mid: str, name: str, user: User = Depends(require(*INBOX_ROLES)), db: Session = Depends(get_db)):
    m = db.get(ChannelMessage, mid)
    if not m or not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", name):
        raise HTTPException(404, "No such file")
    _get(db, m.conversation_id, user)
    att = next((a for a in m.attachments or [] if a.get("name") == name and not a.get("skipped")), None)
    p = channels.storage(m.id) / name
    if not att or not p.is_file():
        raise HTTPException(404, "No such file")
    inline = att["type"].startswith(("image/", "audio/", "video/")) or att["type"] == "application/pdf"
    return FileResponse(p, media_type=att["type"], filename=name, content_disposition_type="inline" if inline else "attachment",
                        headers={"X-Content-Type-Options": "nosniff", "Content-Security-Policy": "sandbox"})


# ------------------------------------------------------------------ setup (administrators)
def _state(db: Session, request: Request) -> dict:
    base = (mailer.cfg(db).get("public_url") or str(request.base_url)).rstrip("/")
    sent = db.scalar(select(func.count()).select_from(ChannelMessage).where(ChannelMessage.direction == "out", ChannelMessage.status.in_(("sent", "delivered", "read")))) or 0
    got = db.scalar(select(func.count()).select_from(ChannelMessage).where(ChannelMessage.direction == "in")) or 0
    failed = db.scalar(select(func.count()).select_from(ChannelMessage).where(ChannelMessage.status == "failed")) or 0
    return {"config": channels.public_cfg(db), "webhook_url": base + "/api/channels/whatsapp/webhook", "system_email_on": bool(mailer.cfg(db)["enabled"]),
            "stats": {"received": got, "sent": sent, "failed": failed}}


@router.get("/system/channels")
def get_channels(request: Request, user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    return _state(db, request)


@router.post("/system/channels")
def put_channels(request: Request, value: dict = Body(..., embed=True), user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    old = channels.cfg(db)
    try:
        new = channels.validate(db, value)
    except channels.Invalid as e:
        raise HTTPException(422, str(e))
    settings_store.put(db, "channels", new, user.username)
    changed = []
    for ch, v in new.items():
        if isinstance(v, dict):
            changed += [f"{ch}.{k}" for k in v if k != "secrets" and v[k] != (old.get(ch) or {}).get(k)]
            changed += [f"{ch}.{k} (secret)" for k in (v.get("secrets") or {}) if v["secrets"].get(k) != ((old.get(ch) or {}).get("secrets") or {}).get(k)]
    audit(db, user, "setting_changed", "channels", ", ".join(changed)[:900] or "nothing", _ip(request))
    db.commit()
    return _state(db, request)


@router.post("/system/channels/test/{channel}")
def test_channel(channel: str, request: Request, user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    if channel not in channels.NAMES:
        raise HTTPException(404, "Unknown channel")
    r = channels.test(db, channel)
    audit(db, user, "channel_test", channel, ("ok " if r["ok"] else "failed ") + r["detail"][:200], _ip(request))
    db.commit()
    return r | _state(db, request)


# ------------------------------------------------------------------ WhatsApp webhook (called by Meta)
@router.get("/channels/whatsapp/webhook", include_in_schema=False)
def wa_verify(request: Request, db: Session = Depends(get_db)):
    q = request.query_params
    want = channels.cfg(db)["whatsapp"].get("verify_token")
    if q.get("hub.mode") == "subscribe" and want and q.get("hub.verify_token") == want:
        return PlainTextResponse(q.get("hub.challenge", ""))
    raise HTTPException(403, "Verify token doesn't match")


@router.post("/channels/whatsapp/webhook", include_in_schema=False)
async def wa_incoming(request: Request, db: Session = Depends(get_db)):
    raw = await request.body()
    if len(raw) > 2_000_000 or not channels.wa_signature_ok(db, raw, request.headers.get("x-hub-signature-256")):
        raise HTTPException(401, "Bad signature")
    if not channels.cfg(db)["whatsapp"].get("enabled"):
        return {"ok": True, "ignored": "WhatsApp is switched off"}
    import json
    from starlette.concurrency import run_in_threadpool
    try:
        payload = json.loads(raw)
    except ValueError:
        raise HTTPException(400, "Not JSON")
    return await run_in_threadpool(channels.wa_webhook, db, payload)   # media downloads must not hold up the server
