"""Updates (8.6.1): everyone hears, in plain words, about what affects their work, in Updates (side menu, every page).

  system    a connected system stopped or started working again (from app/problems.py), with what to do
  customer  a customer's KYC, account or consent changed while someone is helping them, or many changed at once
  change    someone changed something that affects you: your shift, your queues, a campaign, the AI, settings
  alert     8.4.7 alerts (emergency calls, budgets, long waits, overdue call-backs) also appear here

Each update says what happened, what it means and what to do, and links to where to act. People see the updates
for their role and their own; screening news goes to compliance only (no tipping-off).
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy import event, inspect, or_, select
from sqlalchemy.orm import Session

log = logging.getLogger("cc_updates")
LEADS = ("supervisor", "manager", "admin")
EVERYONE = ("agent", "supervisor", "manager", "admin", "compliance")


def post(db: Session, category: str, title: str, body: str, roles: tuple | list | None = None, user_id: int | None = None, severity: str = "info",
         link: str | None = None, details: dict | None = None, ref: str | None = None, tenant: str | None = None):
    from .models import Notice
    from . import db as dbm
    tenant = tenant or dbm.tenant_of(db)
    n = Notice(**({"tenant_id": tenant} if tenant else {}), kind=category, category=category, severity=severity, title=title[:200], body=(body or "")[:2000], audience=",".join(roles)[:80] if roles else None,
               user_id=user_id, link=(link or None) and link[:200], details=details, ref=(ref or None) and ref[:120], created_at=datetime.utcnow())
    db.add(n)
    return n


def _visible(user):
    from .models import Notice
    role = user.role
    conds = [Notice.user_id == user.id, Notice.audience.like(f"%{role}%")]
    if role in LEADS:
        conds.append(Notice.audience.is_(None) & Notice.user_id.is_(None))
    return or_(*conds)


def for_user(db: Session, user, days: int = 7, limit: int = 80) -> dict:
    from .models import Notice, NoticeRead
    since = datetime.utcnow() - timedelta(days=days)
    rows = list(db.scalars(select(Notice).where(Notice.created_at >= since, _visible(user)).order_by(Notice.id.desc()).limit(limit)))
    read = {r for (r,) in db.execute(select(NoticeRead.notice_id).where(NoticeRead.user_id == user.id, NoticeRead.notice_id.in_([n.id for n in rows])))} if rows else set()
    out = [{"id": n.id, "category": n.category or "alert", "severity": n.severity, "title": n.title, "body": n.body, "link": n.link, "details": n.details or {},
            "at": n.created_at.isoformat(timespec="seconds") + "Z", "read": n.id in read, "personal": n.user_id == user.id} for n in rows]
    return {"items": out, "unread": sum(1 for x in out if not x["read"])}


def mark_read(db: Session, user, ids: list[int] | None) -> int:
    from .models import Notice, NoticeRead
    if ids is None:
        ids = [n for (n,) in db.execute(select(Notice.id).where(Notice.created_at >= datetime.utcnow() - timedelta(days=7), _visible(user)))]
    have = {r for (r,) in db.execute(select(NoticeRead.notice_id).where(NoticeRead.user_id == user.id, NoticeRead.notice_id.in_(ids)))} if ids else set()
    n = 0
    for i in ids:
        if i not in have:
            db.add(NoticeRead(user_id=user.id, notice_id=int(i)))
            n += 1
    return n


# ------------------------------------------------------------------ changes made by people (from the audit log)
SETTING_NAMES = {"wfm": "staff planning targets", "telephony": "telephony settings", "sla": "service levels and the working calendar", "routing": "call routing",
                 "ai": "AI settings", "workspace": "Workspace settings (wrap-up codes, response targets)", "campaigns": "campaign calling rules", "ivr": "phone menu settings",
                 "speech": "speech settings", "kyc": "KYC rules", "aml": "AML rules", "fraud": "fraud rules", "screening": "screening rules", "risk": "risk rules",
                 "caller_check": "caller check rules", "callbacks": "call-back rules", "reports": "report settings"}


def on_audit(db: Session, user, action: str, target: str | None, detail: str | None) -> None:
    """Called for every audited action: turn the ones that affect other people into updates."""
    if user is None:
        return
    who = getattr(user, "full_name", None) or getattr(user, "username", "someone")
    t, d = target or "", detail or ""
    try:
        if action == "setting_changed":
            name = SETTING_NAMES.get(t, t.replace("_", " "))
            post(db, "change", f"{who} changed the {name}", f"New values: {d[:400]}" if d else "", roles=LEADS, link=None)
        elif action == "integration_changed":
            post(db, "change", f"{who} changed the {t.replace('_', ' ')} connection", d[:400], roles=("admin", "manager"), link=f"/settings#integrations-{t}")
        elif action == "ai_safety_changed":
            if "KILL SWITCH ON" in d:
                post(db, "change", "AI replies to customers are stopped", f"{who} pressed the emergency stop. Every conversation and AI call now comes to people: expect more work in the Inbox and queues.",
                     roles=EVERYONE, severity="warning", link="/ai")
            else:
                post(db, "change", f"{who} changed the AI safety settings", f"Changed: {t}", roles=("admin", "manager", "compliance"), link="/ai#limits")
        elif action in ("campaign_running", "campaign_paused", "campaign_finished"):
            st = action.split("_")[1]
            msg = {"running": ("Campaign started", "Its customers appear in Workspace › Campaigns. Press Next customer to call."),
                   "paused": ("Campaign paused", "No new customers are offered until it is started again."),
                   "finished": ("Campaign finished", "It no longer appears in the Workspace.")}[st]
            post(db, "change", f"{msg[0]}: {t}", f"{msg[1]} ({who})", roles=("agent",) + LEADS, link="/workspace")
        elif action in ("shift_saved", "shift_removed"):
            u = _user(db, t)
            if u and u.id != user.id:
                day = d.split(" ")[0] if d else ""
                post(db, "change", "Your schedule changed" + (f" for {day}" if day else ""),
                     ("Your shift was removed: that day is now a day off." if action == "shift_removed" else f"{who} set your shift ({d}). See My schedule in the Workspace."),
                     user_id=u.id, link="/workspace")
        elif action in ("week_filled", "week_copied", "breaks_planned"):
            post(db, "change", "The schedule was updated", f"{who} updated shifts or breaks ({t}). Check your shift and next break in the Workspace.",
                 roles=("agent",), link="/workspace")
        elif action in ("queue_add", "queue_remove"):
            q, _, ext = t.partition("/")
            u = _by_ext(db, ext)
            if u and u.id != user.id:
                add = action == "queue_add"
                post(db, "change", f"You were {'added to' if add else 'removed from'} the {q} queue",
                     f"{who} {'added you to' if add else 'removed you from'} the {q} queue. Calls from it {'now ring' if add else 'no longer ring'} your phone.", user_id=u.id, link="/workspace")
        elif action == "agent_pause":
            u = _user(db, t)
            if u and u.id != user.id:
                post(db, "change", "A supervisor paused your calls", f"{who} paused you ({d}). Queue calls won't ring until you set Available.", user_id=u.id, severity="warning", link="/workspace")
        elif action == "kb_approved":
            post(db, "change", "New approved procedure", f"\"{t}\" is now approved knowledge: suggested answers and the AI use it.", roles=("agent", "supervisor"), link="/knowledge")
        elif action == "ivr_published":
            post(db, "change", "The phone menu changed", f"{who} published a new phone menu. Callers hear it from now on.", roles=LEADS, link="/ivr")
        elif action in ("dialing_changed", "calling_policy_changed", "rates_changed", "emergency_changed", "pause_reasons"):
            name = {"dialing_changed": "the countries agents may call", "calling_policy_changed": "the calling policy and budgets", "rates_changed": "call rates",
                    "emergency_changed": "emergency calling", "pause_reasons": "the pause reasons"}[action]
            post(db, "change", f"{who} changed {name}", d[:300], roles=LEADS)
        elif action in ("role_changed", "user_created", "user_enabled", "security_settings_changed"):
            post(db, "change", f"{who}: {action.replace('_', ' ')}", f"{t} {d}".strip()[:300], roles=("admin", "manager"), link="/staff")
        elif action == "conversation_assigned":
            u = _user(db, d.strip()) if d else None
            if u and u.id != user.id:
                post(db, "change", "A conversation was given to you", f"{who} assigned you a conversation. Open it in the Inbox.", user_id=u.id, link="/inbox")
    except Exception:  # noqa: BLE001 - updates must never break the action itself
        log.exception("update for %s", action)


def _by_ext(db: Session, ext: str):
    from .models import User
    from . import phone
    if not ext:
        return None
    return next((x for x in db.scalars(select(User).where(User.active.is_(True))) if phone.has_phone(x) and phone.extension(db, x) == ext), None)


def _user(db: Session, username: str):
    from .models import User
    return db.scalar(select(User).where(User.username == username)) if username else None


# ------------------------------------------------------------------ customer changes
WATCH = ("kyc_status", "kyc_expiry", "account_status", "risk_level", "sanctions_status", "pep_status")
COMPLIANCE_ONLY = ("sanctions_status", "pep_status")
MEANING = {
    ("kyc_status", "expired"): ("KYC expired", "The customer can't send money until they renew their documents.", "Ask them to update their documents in the app or at an agent."),
    ("kyc_status", "rejected"): ("KYC rejected", "Their documents were refused: no transfers or changes.", "Follow the KYC script and offer a call-back from the KYC team."),
    ("kyc_status", "review_due"): ("KYC review due", "Their documents must be checked again soon.", "Remind them to update their documents; help is in the app."),
    ("kyc_status", "verified"): ("KYC verified", "Their documents are valid again: they can send money.", "No action needed."),
    ("kyc_status", "pending"): ("KYC submitted", "New documents are waiting for review.", "Tell them the review usually takes up to a day; don't promise a time."),
    ("account_status", "disabled"): ("Account disabled", "No transfers or changes are possible.", "Follow the restricted-account script; don't mention any internal review."),
    ("account_status", "restricted"): ("Account restricted", "Some services are blocked on this account.", "Follow the restricted-account script; offer a case if they need help."),
    ("account_status", "closed"): ("Account closed", "The account can't be used.", "Offer a case if the customer disagrees."),
    ("account_status", "active"): ("Account active again", "The customer can use their account again.", "No action needed."),
    ("risk_level", "Critical"): ("Needs extra care", "Full identity check and a supervisor before any change.", "Don't mention risk to the customer."),
    ("risk_level", "High"): ("Needs extra care", "Check identity fully before any change.", "Don't mention risk to the customer."),
}


def meaning(field: str, new: str | None) -> tuple[str, str, str]:
    if (field, new) in MEANING:
        return MEANING[(field, new)]
    if field == "kyc_expiry":
        return ("KYC documents' expiry date changed", f"Documents now expire on {new}.", "No action needed.")
    if field in COMPLIANCE_ONLY:
        return ("Screening result changed", f"{field.replace('_', ' ')}: {new}.", "Compliance: review in Compliance & KYC. Never tell the customer.")
    if field == "risk_level":
        return ("Risk level changed", f"Now {new}.", "No action needed unless the screen pop says otherwise.")
    if field in ("consent", "do_not_call"):
        return ("Contact preferences changed", str(new), "Respect it in calls and messages.")
    return (f"{field.replace('_', ' ').capitalize()} changed", f"Now {new}.", "")


def customer_change(session: Session, customer_id: str, field: str, old, new, by: str = "system", tenant: str | None = None) -> None:
    """Keep the change on the customer's timeline and tell the people helping this customer right now."""
    from .models import CustomerEvent
    o, n = (None if old is None else str(old)[:60]), (None if new is None else str(new)[:60])
    if o == n:
        return
    aud = "compliance" if field in COMPLIANCE_ONLY else "staff"
    from . import db as dbm
    tenant = tenant or dbm.tenant_of(session)
    session.add(CustomerEvent(**({"tenant_id": tenant} if tenant else {}), customer_id=customer_id, field=field, old=o, new=n, by=(by or "system")[:80], audience=aud, at=datetime.utcnow()))
    title, what, todo = meaning(field, n)
    if aud == "compliance":
        post(session, "customer", f"Screening changed for customer {customer_id}", f"{what} {todo}", roles=("compliance",), severity="warning", link="/compliance", tenant=tenant)
        return
    if (field, n) not in MEANING or field == "kyc_expiry":
        return
    for uid in _helping(session, customer_id):
        post(session, "customer", f"{title}: the customer you're helping ({customer_id})", f"{what} {todo}", user_id=uid,
             severity="warning" if field in ("account_status", "kyc_status") and n not in ("active", "verified") else "info", link="/workspace",
             details={"customer_id": customer_id, "field": field, "before": o, "after": n}, tenant=tenant)


def _helping(session: Session, customer_id: str) -> set[int]:
    """Who is with this customer now: on a call, in an assigned conversation, or calling them back."""
    from .models import Callback, Conversation, LiveCall, User
    ids = set()
    with session.no_autoflush:
        for (a,) in session.execute(select(LiveCall.agent_id).where(LiveCall.customer_id == customer_id, LiveCall.agent_id.is_not(None))):
            ids.add(a)
        names = [x for (x,) in session.execute(select(Conversation.assigned_to).where(Conversation.customer_id == customer_id, Conversation.status != "closed",
                                                                                     Conversation.assigned_to.is_not(None)))]
        if names:
            ids |= {u for (u,) in session.execute(select(User.id).where(User.username.in_(names)))}
        for (a,) in session.execute(select(Callback.claimed_by).where(Callback.customer_id == customer_id, Callback.status == "calling", Callback.claimed_by.is_not(None))):
            ids.add(a)
    return ids


def _before_flush(session: Session, ctx, instances) -> None:
    from .models import Customer
    for obj in list(session.dirty):
        if not isinstance(obj, Customer) or session.info.get("no_customer_events"):
            continue
        st = inspect(obj)
        for f in WATCH:
            h = st.attrs[f].history
            if h.has_changes() and h.deleted:
                customer_change(session, obj.id, f, h.deleted[0], h.added[0] if h.added else None, session.info.get("user") or "system", tenant=obj.tenant_id)


event.listen(Session, "before_flush", _before_flush)


def summary(db: Session, title: str, body: str, roles=LEADS, link: str | None = None) -> None:
    """One update for many customer changes at once (e.g. the nightly KYC expiry run)."""
    post(db, "customer", title, body, roles=roles, link=link)
