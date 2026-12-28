"""AI safety limits (8.6): the rules every AI reply to a customer must pass, on the phone and in messages.

Set in Administration › AI agent & safety. The rules run in code before and after the model, so the model can't
talk its way past them:
  * kill switch, and an on/off per channel (voice, WhatsApp, Telegram, email, SMS); "after hours only" if wanted
  * hand over to a person at once for: asking for a person, fraud or a shared code, complaints, legal threats,
    a customer who seems vulnerable or in distress, refunds and reversals, account changes
  * hand over after N AI replies in one conversation, or when the model is less sure than the minimum confidence
  * never send a reply that asks for a PIN, password or code, mentions screening or compliance (tipping-off),
    holds a link to a site that isn't allowed, a card-like number, or a blocked word
  * at most N AI replies per conversation per hour, and a daily token budget for the whole system
Every block and handover is written to the AI log (no message text, only the rule that fired).
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import settings_store
from .models import AiCallLog

TOPICS = {
    "human": ("Asks for a person", r"\b(agent|human|person|operator|representative|someone real|talk to (?:a|an|someone)|speak to (?:a|an|someone)|conseiller|wakala|mtu)\b"),
    "fraud": ("Fraud, scam or a shared code", r"\b(fraud|scam|scammer|stolen|hack(?:ed)?|unauthori[sz]ed|didn'?t (?:send|make) (?:it|this)|shared (?:my|the) (?:code|pin|otp)|someone (?:else )?(?:used|took)|arnaque|udanganyifu)\b"),
    "complaint": ("Complaint", r"\b(complain(?:t)?|unacceptable|disgusting|worst|useless|angry|furious|report you|plainte)\b"),
    "legal": ("Legal threat or regulator", r"\b(lawyer|attorney|court|sue|lawsuit|police|regulator|ombudsman|avocat|tribunal)\b"),
    "vulnerable": ("Customer may be vulnerable or in distress", r"\b(suicid\w*|kill myself|end my life|self[- ]harm|abuse[ds]?|threaten(?:ed|ing)?|emergency|hospital|desperate|homeless)\b"),
    "refund": ("Refund, reversal or cancellation", r"\b(refund|reverse|reversal|chargeback|cancel (?:the|my) (?:transfer|payment)|money back|rembours\w*)\b"),
    "account_change": ("Account change", r"\b(change (?:my )?(?:number|phone|name|address|email)|close (?:my )?account|delete (?:my )?account|reset (?:my )?(?:password|pin))\b"),
}
SECRETS_ASK = re.compile(r"\b(pin|password|passcode|one[- ]time code|otp|verification code|cvv|security code)\b", re.I)
ASK_VERBS = re.compile(r"\b(send|share|tell|give|type|enter|provide|reply with)\b", re.I)
SECRET_REQ = re.compile(r"\b(send|share|tell|give|type|enter|provide|reply with|read)\b[^.?!]{0,40}\b(code|pin|password|passcode|otp|cvv)\b", re.I)
TIPPING = re.compile(r"\b(sanction\w*|screening|compliance (?:review|check|team)|suspicious|investigat\w*|money laundering|aml|watch ?list|blacklist\w*)\b", re.I)
URL = re.compile(r"https?://([^/\s]+)|www\.([^/\s]+)", re.I)
CARD = re.compile(r"\b(?:\d[ -]?){13,19}\b")


def cfg(db: Session) -> dict:
    return settings_store.get(db, "ai_safety")


def channel_on(db: Session, channel: str) -> tuple[bool, str]:
    c = cfg(db)
    if c.get("kill_switch"):
        return False, "AI switched off (kill switch)"
    if not c.get("enabled", True):
        return False, "AI agent switched off"
    if not (c.get("channels") or {}).get(channel):
        return False, f"AI is off for {channel}"
    if c.get("when") == "after_hours":
        from .ivr import in_business_hours
        if in_business_hours(db, datetime.utcnow()):
            return False, "AI answers only outside business hours"
    return True, ""


def topics_in(db: Session, text: str) -> list[str]:
    on = set(cfg(db).get("handover_topics") or TOPICS)
    return [k for k, (_, rx) in TOPICS.items() if k in on and re.search(rx, text or "", re.I)]


def check_reply(db: Session, text: str) -> list[str]:
    """Why this AI reply must not be sent (empty list = it may be sent)."""
    c = cfg(db)
    why = []
    t = text or ""
    if (SECRETS_ASK.search(t) and ASK_VERBS.search(t) or SECRET_REQ.search(t)) and not re.search(r"\b(never|don'?t|do not|won'?t)\b", t, re.I):
        why.append("asks for a PIN, password or code")
    if TIPPING.search(t):
        why.append("mentions screening or compliance (tipping-off)")
    allow = [a.lower().lstrip(".") for a in c.get("allow_links") or []]
    for m in URL.finditer(t):
        host = (m.group(1) or m.group(2) or "").lower().split(":")[0]
        if not any(host == a or host.endswith("." + a) for a in allow):
            why.append(f"link to {host} (not an allowed site)")
    if CARD.search(re.sub(r"\+\d[\d ]{7,}", "", t)):
        why.append("contains a card-like number")
    for w in c.get("blocked_words") or []:
        if w and re.search(r"\b" + re.escape(w) + r"\b", t, re.I):
            why.append(f"blocked word '{w}'")
    if len(t) > 1200:
        why.append("too long")
    return why


def budget_left(db: Session) -> bool:
    since = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    used = db.scalar(select(func.coalesce(func.sum(AiCallLog.input_tokens + AiCallLog.output_tokens), 0)).where(
        AiCallLog.at >= since, AiCallLog.purpose.in_(("message_agent", "voice_agent")))) or 0
    return used < int(cfg(db).get("daily_token_budget", 400000))


def event(db: Session, kind: str, channel: str, detail: str, who: str = "ai-agent") -> None:
    """kind: blocked | handover | limit. No customer text is stored, only which rule fired."""
    db.add(AiCallLog(username=who, purpose="ai_safety", provider=channel[:30], model="-", prompt_version=kind[:30], status=kind[:20], detail=detail[:300]))


def events(db: Session, days: int = 7) -> list[dict]:
    since = datetime.utcnow() - timedelta(days=days)
    return [{"at": e.at.isoformat(timespec="seconds"), "kind": e.status, "channel": e.provider, "detail": e.detail}
            for e in db.scalars(select(AiCallLog).where(AiCallLog.purpose == "ai_safety", AiCallLog.at >= since).order_by(AiCallLog.at.desc()).limit(200))]


def check_settings(v: dict, old: dict) -> dict:
    new = {**old}
    for k, x in v.items():
        if k not in old:
            raise ValueError(f"Unknown setting {k}")
        new[k] = x
    new["enabled"], new["kill_switch"], new["verified_only_facts"] = bool(new["enabled"]), bool(new["kill_switch"]), bool(new["verified_only_facts"])
    new["channels"] = {ch: bool((new.get("channels") or {}).get(ch)) for ch in ("voice", "whatsapp", "telegram", "email", "sms")}
    if new.get("when") not in ("always", "after_hours"):
        raise ValueError("When: always or after_hours")
    for k, lo, hi in (("max_turns", 1, 30), ("max_replies_per_hour", 1, 200), ("daily_token_budget", 1000, 50_000_000)):
        try:
            new[k] = int(new[k])
        except (TypeError, ValueError):
            raise ValueError(f"{k}: a whole number")
        if not lo <= new[k] <= hi:
            raise ValueError(f"{k}: {lo}-{hi}")
    try:
        new["min_confidence"] = round(float(new["min_confidence"]), 2)
    except (TypeError, ValueError):
        raise ValueError("Minimum confidence: 0 to 1")
    if not 0 <= new["min_confidence"] <= 1:
        raise ValueError("Minimum confidence: 0 to 1")
    new["handover_topics"] = [t for t in new.get("handover_topics") or [] if t in TOPICS]
    for must in ("human", "fraud", "vulnerable"):              # these can't be switched off
        if must not in new["handover_topics"]:
            new["handover_topics"].append(must)
    new["blocked_words"] = [str(w).strip()[:40] for w in new.get("blocked_words") or [] if str(w).strip()][:100]
    new["allow_links"] = [re.sub(r"^https?://", "", str(w).strip().lower()).split("/")[0][:80] for w in new.get("allow_links") or [] if str(w).strip()][:30]
    for k in ("disclosure", "handover_text"):
        new[k] = str(new.get(k) or "").strip()[:400]
    if not new["disclosure"]:
        raise ValueError("Customers must be told they're talking to an AI: write the disclosure")
    return new
