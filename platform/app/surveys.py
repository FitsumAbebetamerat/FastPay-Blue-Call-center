"""9.1: customer satisfaction surveys after calls and conversations.

The background worker picks finished calls (answered by a person) and closed conversations, waits a few minutes, and sends
one short survey with a personal link: by SMS after a call, and on the conversation's own channel (WhatsApp, Telegram,
e-mail) after a conversation. Customers answer on the link (1-5 and a comment), or simply reply with a digit 1-5 on
WhatsApp, Telegram or SMS. The mobile app uses the same answers through its own key (/api/public/surveys/app).

Rules (System settings: surveys): on/off per channel and source, share of contacts asked, wait after the contact, no
second survey to the same person within N days, quiet hours (local time), link lifetime. A low score raises a follow-up
case for the customer's team. The survey never says anything about screening or compliance, and numbers are stored masked.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import random
import re
import secrets
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import regional, settings_store
from .models import Call, Conversation, SurveyInvite, User
from . import secrets_service as _sv

DIGIT = re.compile(r"^\s*([1-5])\s*(?:[/⭐*★]|stars?|out of 5)?\s*$", re.I)


class Refused(Exception):
    pass


def cfg(db: Session) -> dict:
    return settings_store.get(db, "surveys")


def key_of(channel: str, contact: str, key: str | None = None) -> str:
    """Contacts are kept as a keyed hash: enough to match a reply and keep the cool-down, not to read the number back."""
    k = key or _sv.secret("platform/secret-key", "surveys")
    norm = re.sub(r"[^\d]", "", contact) if channel in ("sms", "whatsapp") else contact.strip().lower()
    return hmac.new(k.encode(), f"{channel if channel != 'sms' else 'phone'}:{norm}".encode(), hashlib.sha256).hexdigest()[:40]


def mask(contact: str) -> str:
    if "@" in contact:
        a, _, d = contact.partition("@")
        return (a[:1] + "***@" + d)[:40]
    d = re.sub(r"[^\d+]", "", contact)
    return (d[:4] + "****" + d[-2:])[:40] if len(d) > 6 else "****"


def base_url(db: Session) -> str:
    return (cfg(db).get("public_url") or os.environ.get("CC_PUBLIC_URL", "")).rstrip("/")


def link(db: Session, inv: SurveyInvite) -> str:
    return f"{base_url(db)}/s/{inv.id}"


def text(db: Session, inv: SurveyInvite) -> str:
    c = cfg(db)
    return (f"{c['question']} Reply with a number from 1 (very unhappy) to 5 (very happy)"
            + (f", or answer here: {link(db, inv)}" if base_url(db) else "") + ". Thank you, FastPay.")


def quiet(db: Session, now: datetime) -> bool:
    c = cfg(db)
    h = regional.to_local(now, regional.tz(db)).hour
    f, t = int(c["quiet_from"]), int(c["quiet_to"])
    return (f <= h or h < t) if f > t else (f <= h < t)


def _new(db: Session, channel: str, source: str, contact: str | None, **kw) -> SurveyInvite:
    c = cfg(db)
    inv = SurveyInvite(id=secrets.token_urlsafe(12), channel=channel, source=source, contact_key=key_of(channel, contact) if contact else None,
                       to_masked=mask(contact) if contact else None, expires_at=datetime.utcnow() + timedelta(hours=int(c["expires_hours"])), **kw)
    db.add(inv)
    db.flush()
    return inv


def run(db: Session, now: datetime | None = None, rnd: random.Random | None = None) -> dict:
    """Jobs (every few minutes): send due surveys, expire old ones."""
    from . import channels, sms
    now = now or datetime.utcnow()
    rnd = rnd or random.Random()
    c = cfg(db)
    out = {"sent": 0, "failed": 0, "skipped": 0, "expired": 0}
    for inv in db.scalars(select(SurveyInvite).where(SurveyInvite.status == "sent", SurveyInvite.expires_at < now)):
        inv.status = "expired"
        out["expired"] += 1
    if not c["enabled"] or quiet(db, now):
        return out
    due = now - timedelta(minutes=int(c["delay_minutes"]))
    window = now - timedelta(hours=6)          # never survey something older (e.g. after the system was off for a while)
    if c["after_calls"] and c["sms"]:
        asked = set(db.scalars(select(SurveyInvite.call_id).where(SurveyInvite.call_id.is_not(None), SurveyInvite.sent_at >= window - timedelta(days=1))))
        for call in db.scalars(select(Call).where(Call.started_at.between(window, due), Call.agent_id.is_not(None), Call.is_test.is_(False),
                                                  Call.direction == "inbound", Call.caller.is_not(None), Call.handle_s > 0)):
            if call.id in asked or call.started_at + timedelta(seconds=(call.wait_s or 0) + (call.handle_s or 0)) > due:
                continue
            inv = _new(db, "sms", "call", call.caller, call_id=call.id, customer_id=call.customer_id, agent_id=call.agent_id)
            if _cooling_other(db, inv.contact_key, inv.id) or rnd.random() * 100 >= float(c["sample_percent"]):
                inv.status, inv.error = "failed", "not asked (cool-down or sample)"
                out["skipped"] += 1
                continue
            if sms.send(db, call.caller, text(db, inv), "survey"):
                out["sent"] += 1
            else:
                inv.status, inv.error = "failed", "SMS not sent (System settings › Integrations › SMS)"
                out["failed"] += 1
    if c["after_conversations"]:
        asked = set(db.scalars(select(SurveyInvite.conversation_id).where(SurveyInvite.conversation_id.is_not(None))))
        for conv in db.scalars(select(Conversation).where(Conversation.status == "closed", Conversation.closed_at.between(window, due))):
            if conv.id in asked or not c.get(conv.channel, False):
                continue
            agent = db.scalar(select(User).where(User.username == conv.assigned_to)) if conv.assigned_to else None
            if agent is None:
                continue                                   # nobody from FastPay answered: nothing to rate
            inv = _new(db, conv.channel, "conversation", conv.contact_key, conversation_id=conv.id, customer_id=conv.customer_id, agent_id=agent.id)
            if _cooling_other(db, inv.contact_key, inv.id) or rnd.random() * 100 >= float(c["sample_percent"]):
                inv.status, inv.error = "failed", "not asked (cool-down or sample)"
                out["skipped"] += 1
                continue
            try:
                channels.send(db, conv, None, text(db, inv), auto=True, keep_status=True)
                out["sent"] += 1
            except channels.Invalid as e:
                inv.status, inv.error = "failed", str(e)[:200]
                out["failed"] += 1
    return out


def _cooling_other(db: Session, ck: str, own: str) -> bool:
    days = int(cfg(db)["cooldown_days"])
    return bool(db.scalar(select(SurveyInvite.id).where(SurveyInvite.contact_key == ck, SurveyInvite.id != own, SurveyInvite.status != "failed",
                                                        SurveyInvite.sent_at >= datetime.utcnow() - timedelta(days=days)).limit(1)))


def answer(db: Session, inv: SurveyInvite, rating: int, comment: str | None, via: str) -> SurveyInvite:
    if inv.status == "answered":
        raise Refused("Thank you, we already have your answer.")
    if inv.status != "sent" or inv.expires_at < datetime.utcnow():
        raise Refused("This survey has closed. Thank you.")
    try:
        rating = int(rating)
    except (TypeError, ValueError):
        raise Refused("Choose 1 to 5")
    if not 1 <= rating <= 5:
        raise Refused("Choose 1 to 5")
    inv.rating, inv.comment, inv.answered_at, inv.answered_via, inv.status = rating, (comment or "").strip()[:1000] or None, datetime.utcnow(), via, "answered"
    if inv.call_id:
        call = db.get(Call, inv.call_id)
        if call is not None and call.csat is None:
            call.csat = rating                       # same figure as the keypad rating in every report
    c = cfg(db)
    if rating <= int(c["low_score"]) and c.get("low_score_case") and inv.customer_id:
        from . import sla
        case = sla.create_case(db, "Customer complaints", customer_id=inv.customer_id, created_by="survey", channel=inv.channel,
                               subject=f"Low satisfaction score {rating}/5 " + {"call": "after a call", "conversation": "after a conversation"}.get(inv.source, "in the app"),
                               description=f"Survey answer {rating}/5" + (f": {inv.comment}" if inv.comment else "") + ". Call the customer back.")
        inv.followup_case_id = case.id
    if rating <= int(c["low_score"]):
        from . import updates
        updates.post(db, "survey", f"Low satisfaction score: {rating}/5", (inv.comment or "No comment.")[:300], roles=("supervisor", "manager"),
                     severity="warning", link=f"/customers#case={inv.followup_case_id}" if inv.followup_case_id else "/quality#csat", ref=f"srv{inv.id}")
    return inv


def capture_reply(db: Session, channel: str, contact: str, body: str) -> bool:
    """A reply of just "1".."5" to a survey we sent on this channel is the answer (not a new conversation)."""
    m = DIGIT.match(body or "")
    if not m:
        return False
    cks = [key_of(channel, contact, k) for k in _sv.keyring("platform/secret-key", "surveys")]   # 9.3: invites sent before a rotation
    inv = db.scalar(select(SurveyInvite).where(SurveyInvite.contact_key.in_(cks), SurveyInvite.status == "sent",
                                               SurveyInvite.expires_at > datetime.utcnow()).order_by(SurveyInvite.sent_at.desc()))
    if inv is None:
        return False
    answer(db, inv, int(m.group(1)), None, "reply")
    return True


def app_key_ok(db: Session, key: str | None) -> bool:
    h = cfg(db).get("app_key_hash") or ""
    return bool(h and key and hmac.compare_digest(h, hashlib.sha256(key.encode()).hexdigest()))


def results(db: Session, days: int = 30) -> dict:
    since = datetime.utcnow() - timedelta(days=days)
    rows = list(db.scalars(select(SurveyInvite).where(SurveyInvite.sent_at >= since)))
    asked = [r for r in rows if r.status != "failed" or r.answered_at]
    ans = [r for r in rows if r.status == "answered"]
    by_ch: dict[str, dict] = {}
    for r in rows:
        if r.status == "failed" and not r.answered_at:
            continue
        d = by_ch.setdefault(r.channel, {"channel": r.channel, "sent": 0, "answered": 0, "ratings": []})
        d["sent"] += 1
        if r.status == "answered":
            d["answered"] += 1
            d["ratings"].append(r.rating)
    chans = [{"channel": k, "sent": v["sent"], "answered": v["answered"], "response_rate": round(100 * v["answered"] / v["sent"], 1) if v["sent"] else None,
              "csat": round(sum(v["ratings"]) / len(v["ratings"]), 2) if v["ratings"] else None,
              "satisfied_pct": round(100 * sum(1 for x in v["ratings"] if x >= 4) / len(v["ratings"]), 1) if v["ratings"] else None}
             for k, v in sorted(by_ch.items())]
    agents: dict[int, list[int]] = {}
    for r in ans:
        if r.agent_id:
            agents.setdefault(r.agent_id, []).append(r.rating)
    per = []
    for aid, rs in agents.items():
        u = db.get(User, aid)
        per.append({"agent_id": aid, "agent": u.full_name if u else "?", "answers": len(rs), "csat": round(sum(rs) / len(rs), 2),
                    "satisfied_pct": round(100 * sum(1 for x in rs if x >= 4) / len(rs), 1)})
    per.sort(key=lambda r: r["csat"])
    comments = [{"rating": r.rating, "comment": r.comment, "channel": r.channel, "at": r.answered_at.isoformat(timespec="minutes"),
                 "agent_id": r.agent_id, "case": r.followup_case_id} for r in sorted(ans, key=lambda x: x.answered_at, reverse=True) if r.comment][:50]
    rs = [r.rating for r in ans]
    return {"days": days, "sent": len(asked), "answered": len(ans), "response_rate": round(100 * len(ans) / len(asked), 1) if asked else None,
            "csat": round(sum(rs) / len(rs), 2) if rs else None, "satisfied_pct": round(100 * sum(1 for x in rs if x >= 4) / len(rs), 1) if rs else None,
            "distribution": {str(i): sum(1 for x in rs if x == i) for i in range(1, 6)}, "channels": chans, "agents": per, "comments": comments,
            "low_followups": sum(1 for r in ans if r.followup_case_id)}
