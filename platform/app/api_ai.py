"""AI agent & safety (8.6): safety settings, safety events, a sandbox to try the rules, and agent assist."""
from __future__ import annotations

import hashlib
import hmac
from datetime import datetime, timedelta

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import ai, ai_safety, channels, knowledge, settings_store
from .db import get_db
from .models import AiCallLog, ChannelMessage, Conversation, Customer, IvrSession, LiveCall, User, VoiceSession
from .security import audit, require
from . import secrets_service as _sv

router = APIRouter(prefix="/api")
ADMIN = require("admin")
SEE = require("admin", "compliance", "manager")
STAFF = require("agent", "supervisor", "manager", "admin")


def _ip(r: Request) -> str:
    return (r.client.host if r.client else "")[:45]


@router.get("/ai-safety")
def get_safety(user: User = Depends(SEE), db: Session = Depends(get_db)):
    since = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    used = db.scalar(select(func.coalesce(func.sum(AiCallLog.input_tokens + AiCallLog.output_tokens), 0)).where(
        AiCallLog.at >= since, AiCallLog.purpose.in_(("message_agent", "voice_agent")))) or 0
    week = datetime.utcnow() - timedelta(days=7)
    rows = dict(db.execute(select(AiCallLog.purpose, func.count()).where(AiCallLog.at >= week, AiCallLog.purpose.in_(("message_agent", "voice_agent", "copilot", "call_summary")))
                           .group_by(AiCallLog.purpose)).all())
    ev = ai_safety.events(db)
    convs = db.scalar(select(func.count()).select_from(Conversation).where(Conversation.ai_state.is_not(None), Conversation.last_message_at >= week)) or 0
    handed = db.scalar(select(func.count()).select_from(Conversation).where(Conversation.ai_state == "handed_over", Conversation.last_message_at >= week)) or 0
    prov, cfg = ai.provider(db)
    return {"value": ai_safety.cfg(db), "topics": {k: v[0] for k, v in ai_safety.TOPICS.items()}, "locked_topics": ["human", "fraud", "vulnerable"],
            "events": ev, "can_edit": user.role == "admin", "provider": {"name": prov.name, "model": cfg.get("model"), "is_ai": prov.name != "test"},
            "today": {"tokens": int(used), "budget": int(ai_safety.cfg(db).get("daily_token_budget", 0))},
            "week": {"ai_messages": rows.get("message_agent", 0), "ai_voice_turns": rows.get("voice_agent", 0), "assist": rows.get("copilot", 0) + rows.get("call_summary", 0),
                     "conversations": convs, "handed_over": handed, "resolved_by_ai": max(0, convs - handed),
                     "blocked": sum(1 for e in ev if e["kind"] == "blocked"), "handovers": sum(1 for e in ev if e["kind"] == "handover")},
            "sms_inbound_url": "/api/channels/sms/inbound?token=" + sms_token(user.tenant_id) + ("" if user.tenant_id == "fastpay" else "&tenant=" + user.tenant_id)}


@router.post("/ai-safety")
def save_safety(request: Request, value: dict = Body(..., embed=True), user: User = Depends(ADMIN), db: Session = Depends(get_db)):
    old = ai_safety.cfg(db)
    try:
        new = ai_safety.check_settings(value, old)
    except ValueError as e:
        raise HTTPException(422, str(e))
    settings_store.put(db, "ai_safety", new, user.username)
    changed = [k for k in new if new[k] != old.get(k)]
    audit(db, user, "ai_safety_changed", ", ".join(changed)[:120] or "nothing", ("KILL SWITCH ON" if new["kill_switch"] and not old.get("kill_switch") else "")[:200], _ip(request))
    db.commit()
    return {"value": ai_safety.cfg(db)}


@router.post("/ai-safety/try")
def try_rules(text: str = Body(..., embed=True), reply: str = Body("", embed=True), user: User = Depends(SEE), db: Session = Depends(get_db)):
    """Check a customer message and a reply against the rules, without sending anything."""
    t = text[:2000]
    topics = ai_safety.topics_in(db, t)
    out = {"handover": [ai_safety.TOPICS[x][0] for x in topics], "reply_problems": ai_safety.check_reply(db, reply[:2000]) if reply else []}
    if not topics and not reply:
        kn = [{"id": h["id"], "text": h["text"]} for h in knowledge.search(db, t, "agent", 3)]
        try:
            r = ai.run(db, user.username, "message_turn_v1", {"CHANNEL": "WhatsApp", "TRANSCRIPT": [{"who": "customer", "text": t}],
                                                               "FACTS": [{"id": "F-verify", "text": "Sandbox: no customer account."}], "KNOWLEDGE": kn})
            out["ai"] = {"reply": r.get("reply"), "action": r.get("action"), "confidence": r.get("confidence"), "reason": r.get("handover_reason"),
                         "problems": ai_safety.check_reply(db, r.get("reply") or ""), "label": r["_meta"]["label"],
                         "below_confidence": float(r.get("confidence") or 0) < float(ai_safety.cfg(db).get("min_confidence", 0.6))}
        except ai.AiError as e:
            out["ai"] = {"error": str(e)[:200]}
    db.commit()
    return out


# ------------------------------------------------------------------ SMS from customers
def sms_token(tenant: str = "fastpay", key: str | None = None) -> str:
    """Each tenant has its own address: …/sms/inbound?token=<token>[&tenant=<id>]; the token is tied to the tenant."""
    k = (key or _sv.secret("pbx/phone-secret", "api_ai") or _sv.secret("platform/secret-key", "api_ai")).encode()
    return hmac.new(k, b"sms-inbound:" + tenant.encode(), hashlib.sha256).hexdigest()[:32]


def sms_token_ok(token: str, tenant: str) -> bool:
    """9.3: the address given to the SMS provider keeps working after a key rotation until the provider is updated."""
    keys = _sv.keyring("pbx/phone-secret", "api_ai") or _sv.keyring("platform/secret-key", "api_ai")
    return any(hmac.compare_digest(token, sms_token(tenant, k)) for k in keys)


@router.post("/channels/sms/inbound", include_in_schema=False)
async def sms_inbound(request: Request, token: str = "", tenant: str = "", db: Session = Depends(get_db)):
    from . import db as dbm
    from .models import TENANT, Tenant
    tid = (tenant or TENANT).strip().lower()[:40]
    if not sms_token_ok(token, tid):
        raise HTTPException(403, "Wrong token")
    if tid != TENANT:
        t = db.get(Tenant, tid)
        if not t or not t.active:
            raise HTTPException(404, "Unknown tenant")
    dbm.scope(db, tid)
    ctype = request.headers.get("content-type", "")
    if "json" in ctype:
        form = await request.json()
    else:
        form = dict(await request.form())
    if not isinstance(form, dict):
        raise HTTPException(422, "Unexpected body")
    m = channels.sms_inbound(db, form)
    db.commit()
    return {"ok": True, "stored": bool(m)}


# ------------------------------------------------------------------ agent assist
def _customer_facts(db: Session, cid: str | None) -> list[dict]:
    c = db.get(Customer, cid) if cid else None
    if not c:
        return []
    from .models import TransferSnapshot
    f = [{"id": "F-acc", "text": f"Customer account is {c.account_status}; KYC is {(c.kyc_status or '').replace('_', ' ')}"
                                 + (f", documents expire {c.kyc_expiry:%d %b %Y}" if c.kyc_expiry else "") + "."}]
    t = db.scalar(select(TransferSnapshot).where(TransferSnapshot.customer_id == c.id).order_by(TransferSnapshot.created_at.desc()).limit(1))
    if t:
        f.append({"id": "F-tr", "text": f"Latest transfer {t.ref}: status {t.status}, {t.amount_usd:,.2f} USD, sent {t.created_at:%d %b %H:%M} UTC."})
    return f


@router.post("/assist/reply")
def assist_reply(conversation_id: str = Body(..., embed=True), user: User = Depends(STAFF), db: Session = Depends(get_db)):
    """A suggested answer for the agent in a WhatsApp, Telegram, email or SMS conversation (the agent edits and sends it)."""
    conv = db.get(Conversation, conversation_id)
    if not conv:
        raise HTTPException(404, "No such conversation")
    msgs = list(db.scalars(select(ChannelMessage).where(ChannelMessage.conversation_id == conv.id, ChannelMessage.direction.in_(("in", "out")))
                           .order_by(ChannelMessage.created_at.desc()).limit(14)))[::-1]
    tr = [{"who": "customer" if m.direction == "in" else "agent", "text": (m.body or "")[:800]} for m in msgs]
    last = " ".join(x["text"] for x in tr[-3:] if x["who"] == "customer")
    kn = [{"id": k["id"], "text": k["text"][:700], "doc": k["doc"]} for k in knowledge.search(db, last, user.role, 3)]
    try:
        out = ai.run(db, user.username, "copilot_v1", {"TRANSCRIPT": tr, "FACTS": _customer_facts(db, conv.customer_id), "KNOWLEDGE": kn})
    except ai.AiError as e:
        db.commit()
        raise ai.http_error(e)
    out["safety"] = ai_safety.check_reply(db, out.get("suggested_reply") or "")
    out["sources"] = [{"id": k["id"], "doc": k["doc"]} for k in kn]
    db.commit()
    return out


@router.post("/assist/call")
def assist_call(uniqueid: str = Body(..., embed=True), user: User = Depends(STAFF), db: Session = Depends(get_db)):
    """Suggested answers for the call the agent is on (or just had): what the caller said to the phone menu or the AI,
    the customer's account and latest transfer, and approved knowledge for the reason they called."""
    lc = db.get(LiveCall, uniqueid[:80])
    from .models import Call
    call = db.scalar(select(Call).where(Call.external_id == uniqueid[:80]).order_by(Call.id.desc()).limit(1))
    cid = (lc.customer_id if lc else None) or (call.customer_id if call else None)
    intent = (lc.intent if lc else None) or (call.intent if call else None) or ""
    tr = []
    ivr_id = lc.ivr_session if lc else None
    vs = db.scalar(select(VoiceSession).where(VoiceSession.ivr_session_id == ivr_id).order_by(VoiceSession.started_at.desc()).limit(1)) if ivr_id else None
    if vs and vs.transcript:
        tr = [{"who": x["who"], "text": x["text"]} for x in vs.transcript if x.get("who") != "system"][-16:]
    if not tr:
        tr = [{"who": "system", "text": f"The caller chose: {intent or 'unknown reason'} in the phone menu."}]
    kn = [{"id": k["id"], "text": k["text"][:700], "doc": k["doc"]} for k in knowledge.search(db, intent + " " + " ".join(x["text"] for x in tr[-3:]), user.role, 3)]
    try:
        out = ai.run(db, user.username, "copilot_v1", {"TRANSCRIPT": tr, "FACTS": _customer_facts(db, cid), "KNOWLEDGE": kn})
    except ai.AiError as e:
        db.commit()
        raise ai.http_error(e)
    out["sources"] = [{"id": k["id"], "doc": k["doc"]} for k in kn]
    out["intent"] = out.get("intent") or intent
    db.commit()
    return out


@router.post("/assist/summary")
def assist_summary(uniqueid: str = Body("", embed=True), conversation_id: str = Body("", embed=True), note: str = Body("", embed=True),
                   user: User = Depends(STAFF), db: Session = Depends(get_db)):
    """A wrap-up draft: summary, outcome and follow-ups, for the agent to check before saving."""
    tr = []
    if conversation_id:
        tr = [{"who": "customer" if m.direction == "in" else "agent", "text": (m.body or "")[:800]} for m in db.scalars(
            select(ChannelMessage).where(ChannelMessage.conversation_id == conversation_id, ChannelMessage.direction.in_(("in", "out"))).order_by(ChannelMessage.created_at).limit(60))]
    elif uniqueid:
        lc = db.get(LiveCall, uniqueid[:80])
        from .models import Call
        call = db.scalar(select(Call).where(Call.external_id == uniqueid[:80]).order_by(Call.id.desc()).limit(1))
        vs = db.scalar(select(VoiceSession).where(VoiceSession.call_external_id == uniqueid[:80]).limit(1))
        if vs and vs.transcript:
            tr = [{"who": x["who"], "text": x["text"]} for x in vs.transcript if x.get("who") != "system"]
        if call and call.transcript:
            tr.append({"who": "system", "text": call.transcript[:3000]})
        tr.append({"who": "system", "text": f"Reason: {(lc.intent if lc else None) or (call.intent if call else '') or 'unknown'}; queue {(lc.queue if lc else None) or (call.queue if call else '')}."})
    if note:
        tr.append({"who": "agent-notes", "text": note[:2000]})
    if not tr:
        raise HTTPException(422, "Nothing to summarise yet: add your notes")
    try:
        out = ai.run(db, user.username, "summary_v1", {"TRANSCRIPT": tr[-60:]})
    except ai.AiError as e:
        db.commit()
        raise ai.http_error(e)
    db.commit()
    return out
