"""AI agent on WhatsApp, Telegram, email and SMS (8.6).

A new message in a conversation nobody has picked up is answered by the AI when it's switched on for that channel
(Administration › AI agent & safety). The first reply says it's an AI assistant and how to reach a person. The AI
answers only from approved knowledge and, for a customer whose WhatsApp or SMS number is the one on their account,
the customer-facing status of their latest transfer. Every reply passes the safety limits (app/ai_safety.py);
anything the rules don't allow — a person asked for, fraud, a complaint, a refund, low confidence, too many turns —
goes to a person: the conversation is left unassigned and marked for the team, with the reason as an internal note.
As soon as a member of staff writes in the conversation, the AI stops there.
"""
from __future__ import annotations

import logging
import re
import uuid
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import ai, ai_safety, channels, knowledge
from .models import ChannelMessage, Conversation, Customer, TransferSnapshot

log = logging.getLogger("cc_ai_agent")
AI = "ai-agent"
SYSTEM_AUTHORS = (AI, "auto-reply")
REF = re.compile(r"\b([A-Z]{2,4}\d{5,12}|\d{8,14})\b")
def _note(db: Session, conv: Conversation, text: str) -> None:
    db.add(ChannelMessage(id=uuid.uuid4().hex, conversation_id=conv.id, direction="note", body=text[:1000], author=AI, status="sent", created_at=datetime.utcnow()))


def _channel_verified(db: Session, conv: Conversation) -> bool:
    if conv.channel not in ("whatsapp", "sms") or not conv.customer_id:
        return False
    c = db.get(Customer, conv.customer_id)
    d = channels.digits(c.phone if c else "")
    return bool(d) and (d == conv.contact_key or d.endswith(conv.contact_key[-9:]))


def _facts(db: Session, conv: Conversation, text: str) -> list[dict]:
    out = []
    if _channel_verified(db, conv):
        t = db.scalar(select(TransferSnapshot).where(TransferSnapshot.customer_id == conv.customer_id).order_by(TransferSnapshot.created_at.desc()).limit(1))
        if t:
            from .voice_agent import FACE_OF, SAY_STATUS          # the same approved wording as on the phone
            face = FACE_OF.get(t.status, "in_progress")
            out.append({"id": "F-latest", "text": SAY_STATUS.get(face, SAY_STATUS["in_progress"]) + (f" It was sent on {t.created_at:%d %B}." if t.created_at else "")})
        else:
            out.append({"id": "F-latest", "text": "There's no recent transfer on this account."})
    else:
        out.append({"id": "F-verify", "text": "This chat isn't linked to a verified customer account: don't share any account or transfer details; "
                                              "for account questions, offer to pass the customer to a colleague."})
    return out


def _handover(db: Session, conv: Conversation, reason: str, say: bool = True) -> None:
    c = ai_safety.cfg(db)
    conv.ai_state = "handed_over"
    conv.status = "open"
    if say and c.get("handover_text"):
        try:
            m = channels.send(db, conv, None, c["handover_text"], auto=True)
            m.author = AI
        except channels.Invalid:
            pass
    _note(db, conv, f"AI handed over to a person: {reason}")
    ai_safety.event(db, "handover", conv.channel, reason)


def needs_reply(db: Session, conv: Conversation) -> bool:
    last = db.scalar(select(ChannelMessage).where(ChannelMessage.conversation_id == conv.id, ChannelMessage.direction.in_(("in", "out")),
                                                  (ChannelMessage.author.is_(None)) | (ChannelMessage.author != "auto-reply"))
                     .order_by(ChannelMessage.created_at.desc()).limit(1))
    return bool(last and last.direction == "in")


def staff_wrote(db: Session, conv: Conversation) -> bool:
    return bool(db.scalar(select(ChannelMessage.id).where(ChannelMessage.conversation_id == conv.id, ChannelMessage.direction == "out",
                                                          ChannelMessage.author.is_not(None), ChannelMessage.author.notin_(SYSTEM_AUTHORS)).limit(1)))


def reply(db: Session, conv: Conversation) -> str:
    """Answer the latest customer message. Returns what happened: replied | handover | skipped:<why>."""
    ok, why = ai_safety.channel_on(db, conv.channel)
    if not ok:
        return "skipped:" + why
    if conv.assigned_to or conv.status == "closed" or conv.ai_state in ("handed_over", "off"):
        return "skipped:a person has it"
    if staff_wrote(db, conv):
        conv.ai_state = "off"
        return "skipped:staff are answering"
    if not needs_reply(db, conv):
        return "skipped:nothing new"
    c = ai_safety.cfg(db)
    msgs = list(db.scalars(select(ChannelMessage).where(ChannelMessage.conversation_id == conv.id, ChannelMessage.direction.in_(("in", "out")),
                                                        (ChannelMessage.author.is_(None)) | (ChannelMessage.author != "auto-reply"))
                           .order_by(ChannelMessage.created_at.desc()).limit(12)))[::-1]
    said = next((m.body or "" for m in reversed(msgs) if m.direction == "in"), "")
    first = conv.ai_state is None
    conv.ai_state = "active"
    topics = ai_safety.topics_in(db, said)
    if topics:
        _handover(db, conv, "; ".join(ai_safety.TOPICS[t][0] for t in topics))
        return "handover"
    if (conv.ai_turns or 0) >= int(c.get("max_turns", 8)):
        _handover(db, conv, f"{conv.ai_turns} AI replies without resolving it")
        return "handover"
    hour = db.scalar(select(func.count()).select_from(ChannelMessage).where(ChannelMessage.conversation_id == conv.id, ChannelMessage.author == AI,
                                                                            ChannelMessage.created_at >= datetime.utcnow() - timedelta(hours=1))) or 0
    if hour >= int(c.get("max_replies_per_hour", 20)):
        _handover(db, conv, "AI reply limit per hour reached", say=False)
        ai_safety.event(db, "limit", conv.channel, "replies per hour")
        return "handover"
    if not ai_safety.budget_left(db):
        _handover(db, conv, "Daily AI budget used up", say=False)
        ai_safety.event(db, "limit", conv.channel, "daily token budget")
        return "handover"
    kn = [{"id": h["id"], "text": h["text"]} for h in knowledge.search(db, said, "agent", 3)]
    payload = {"CHANNEL": channels.NAMES.get(conv.channel, conv.channel),
               "TRANSCRIPT": [{"who": "customer" if m.direction == "in" else "assistant", "text": (m.body or "")[:800]} for m in msgs],
               "FACTS": _facts(db, conv, said), "KNOWLEDGE": kn}
    try:
        out = ai.run(db, AI, "message_turn_v1", payload)
    except ai.AiError as e:
        _handover(db, conv, f"AI unavailable: {str(e)[:120]}")
        return "handover"
    text = (out.get("reply") or "").strip()
    conf = float(out.get("confidence") or 0)
    if out.get("action") == "handover" or not text:
        _handover(db, conv, out.get("handover_reason") or "The AI couldn't answer from approved information")
        return "handover"
    if conf < float(c.get("min_confidence", 0.6)):
        _handover(db, conv, f"AI not sure enough ({conf:.2f})")
        return "handover"
    bad = ai_safety.check_reply(db, text)
    if bad:
        ai_safety.event(db, "blocked", conv.channel, "; ".join(bad))
        _handover(db, conv, "AI reply stopped by the safety rules: " + "; ".join(bad))
        return "handover"
    if conv.channel == "sms":
        text = text[:300]
    if first and c.get("disclosure"):
        text = c["disclosure"].strip() + ("\n\n" if conv.channel != "sms" else " ") + text
    try:
        m = channels.send(db, conv, None, text, auto=True)
    except channels.Invalid as e:
        _handover(db, conv, f"Couldn't send: {e}", say=False)
        return "handover"
    m.author = AI
    conv.ai_turns = (conv.ai_turns or 0) + 1
    if out.get("action") == "end":
        conv.status = "pending"
    return "replied"


def process(db: Session, limit: int = 30) -> dict:
    """Run by the jobs service every few seconds: answer conversations waiting for a reply."""
    done = {"replied": 0, "handover": 0}
    since = datetime.utcnow() - timedelta(hours=24)
    convs = list(db.scalars(select(Conversation).where(Conversation.status != "closed", Conversation.assigned_to.is_(None),
                                                       Conversation.last_inbound_at >= since,
                                                       (Conversation.ai_state.is_(None)) | (Conversation.ai_state == "active"))
                            .order_by(Conversation.last_inbound_at).limit(limit)))
    for conv in convs:
        try:
            r = reply(db, conv)
        except Exception:  # noqa: BLE001 - one conversation must not stop the others
            log.exception("AI agent")
            db.rollback()
            continue
        if r in done:
            done[r] += 1
        db.commit()
    return done
