"""9.2: the customer's mood and reason in messages, angry-customer alerts, repeated complaints and complaint trends.

Mood and reason come from the customer's own words with simple, explainable rules (no data leaves the server); the AI
assistant can still be asked for a fuller reading. An angry customer raises an alert for supervisors once per conversation.
A customer who complained several times in a short period (cases, low survey scores, angry conversations) is flagged as a
repeat complainant: supervisors are told and, if the rule is on, their open complaint cases move up to priority P2.
"""
from __future__ import annotations

import re
from collections import Counter
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import settings_store
from .models import Case, Conversation, SurveyInvite

ANGRY = re.compile(r"\b(scam|fraud(ster)?s?|thie(f|ves)|steal|stole|stolen|robbed|disgust\w*|ridiculous|unacceptable|useless|worst|furious|angry|"
                   r"sue|lawyer|court|regulator|national bank|report you|cheat\w*|liars?|lying|incompetent|terrible|horrible|never again|"
                   r"shame on you|wtf|damn)\b", re.I)
UPSET = re.compile(r"\b(still|again|waiting|waited|days|weeks|nobody|no one|not received|hasn'?t arrived|didn'?t arrive|missing|delay\w*|"
                   r"disappoint\w*|frustrat\w*|upset|worried|urgent|please help|complain\w*|problem|why)\b", re.I)
INTENTS = [("refund", r"refund|money back|reverse|reversal|charged twice|double charge"),
           ("transfer_status", r"transfer|remittance|sent money|not received|hasn'?t arrived|recipient|beneficiary|reference|\bFP\d"),
           ("wallet_topup", r"top ?up|load (my )?wallet|deposit|cash in"),
           ("balance", r"balance|how much (money|do i have)"),
           ("kyc", r"\bkyc\b|verify|verification|id card|passport|document|selfie"),
           ("login", r"log ?in|password|pin|locked|otp|code (didn'?t|not)"),
           ("fees", r"\bfees?\b|charges?|rate|exchange"),
           ("complaint", r"complain\w*|unacceptable|scam|fraud")]


def cfg(db: Session) -> dict:
    return settings_store.get(db, "complaints")


def mood(text: str) -> str:
    t = text or ""
    caps = sum(1 for w in re.findall(r"[A-Za-z]{4,}", t) if w.isupper())
    a = len(ANGRY.findall(t)) * 2 + (1 if t.count("!") >= 3 else 0) + (1 if caps >= 3 else 0)
    u = len(UPSET.findall(t))
    return "angry" if a >= 2 else "upset" if a or u >= 2 else "calm"


def intent(text: str) -> str | None:
    for name, rx in INTENTS:
        if re.search(rx, text or "", re.I):
            return name
    return None


RANK = {"calm": 0, "upset": 1, "angry": 2}


def on_inbound(db: Session, conv: Conversation, body: str) -> None:
    """Called for each customer message: keep the conversation's worst mood and first clear reason; alert on anger once."""
    m = mood(body)
    before = conv.mood
    if RANK.get(m, 0) >= RANK.get(conv.mood or "calm", 0):
        conv.mood = m
    if not conv.intent:
        conv.intent = intent(body)
    if m == "angry" and before != "angry" and cfg(db).get("alert_angry", True):
        from . import updates
        updates.post(db, "mood", "An angry customer is waiting", f"{conv.contact_name or conv.contact_handle or 'A customer'} on {conv.channel}: "
                     f"“{(body or '')[:140]}”", roles=("supervisor",), severity="warning", link=f"/inbox#c={conv.id}", ref=f"angry-{conv.id}")


def repeat_complainants(db: Session, now: datetime | None = None) -> list[dict]:
    c = cfg(db)
    now = now or datetime.utcnow()
    since = now - timedelta(days=int(c["repeat_days"]))
    low = int(settings_store.get(db, "surveys")["low_score"])
    hits: Counter = Counter()
    why: dict[str, list[str]] = {}
    for x in db.scalars(select(Case).where(Case.opened_at >= since, Case.customer_id.is_not(None), Case.category.in_(("Customer complaints", "Refund requests",
                                                                                                                       "Beneficiary disputes", "Delayed remittances", "Failed transactions")))):
        hits[x.customer_id] += 1
        why.setdefault(x.customer_id, []).append(f"case {x.id} ({x.category})")
    for s in db.scalars(select(SurveyInvite).where(SurveyInvite.answered_at >= since, SurveyInvite.rating <= low, SurveyInvite.customer_id.is_not(None))):
        if s.followup_case_id:
            continue                         # already counted as its case
        hits[s.customer_id] += 1
        why.setdefault(s.customer_id, []).append(f"survey {s.rating}/5")
    for cv in db.scalars(select(Conversation).where(Conversation.created_at >= since, Conversation.mood == "angry", Conversation.customer_id.is_not(None))):
        hits[cv.customer_id] += 1
        why.setdefault(cv.customer_id, []).append(f"angry {cv.channel} conversation")
    return [{"customer_id": k, "count": n, "why": why[k][:8]} for k, n in hits.most_common() if n >= int(c["repeat_count"])]


def run(db: Session) -> dict:
    """Jobs (hourly): tell supervisors about new repeat complainants; move their open complaint cases up."""
    from . import updates
    from .models import CaseNote, Customer
    c = cfg(db)
    raised = 0
    rows = repeat_complainants(db)
    from .models import Notice
    for r in rows:
        cust = db.get(Customer, r["customer_id"])
        ref = f"repeat-{r['customer_id']}-{datetime.utcnow():%Y%m}"
        if db.scalar(select(Notice.id).where(Notice.ref == ref).limit(1)):
            continue                                     # already told this month
        updates.post(db, "complaints", f"Repeat complaints: {cust.full_name if cust else r['customer_id']}",
                     f"{r['count']} in {c['repeat_days']} days: " + "; ".join(r["why"]), roles=("supervisor", "manager"), severity="warning",
                     link=f"/customers#c={r['customer_id']}", ref=ref)
        if c.get("raise_priority"):
            for case in db.scalars(select(Case).where(Case.customer_id == r["customer_id"], Case.resolved_at.is_(None), Case.priority.in_(("P3", "P4")))):
                case.priority = "P2"
                db.add(CaseNote(case_id=case.id, author="system", kind="status", text=f"Priority raised to P2: repeat complaints ({r['count']} in {c['repeat_days']} days)."))
                raised += 1
    return {"repeat_complainants": len(rows), "cases_raised": raised}


def trends(db: Session, weeks: int = 8) -> dict:
    """Cases per category per week, and which categories are rising (last 7 days against the 4 weeks before)."""
    now = datetime.utcnow()
    start = now - timedelta(weeks=weeks)
    per: dict[str, Counter] = {}
    for x in db.scalars(select(Case).where(Case.opened_at >= start)):
        wk = (now - x.opened_at).days // 7
        per.setdefault(x.category, Counter())[weeks - 1 - wk] += 1
    rising = []
    for cat, cnt in per.items():
        last, before = cnt[weeks - 1], sum(cnt[i] for i in range(weeks - 5, weeks - 1)) / 4
        if last >= 3 and last >= 1.5 * max(before, 1):
            rising.append({"category": cat, "last_week": last, "weekly_before": round(before, 1)})
    moods = Counter(m for (m,) in db.execute(select(Conversation.mood).where(Conversation.created_at >= now - timedelta(days=7))) if m)
    intents = Counter(i for (i,) in db.execute(select(Conversation.intent).where(Conversation.created_at >= now - timedelta(days=7))) if i)
    return {"weeks": weeks, "categories": {k: [v[i] for i in range(weeks)] for k, v in per.items()}, "rising": sorted(rising, key=lambda r: -r["last_week"]),
            "mood_7d": dict(moods), "reasons_7d": dict(intents.most_common(10))}
