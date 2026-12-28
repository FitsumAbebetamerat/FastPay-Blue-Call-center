"""No customer left without an answer (8.5).

Every caller is answered by a person, served by the AI, or put on the call-back list:
  * hung up while waiting (longer than a few seconds)  -> call-back, with a text message "we'll call you back"
  * pressed 1 in the queue ("keep my place")           -> call-back, the caller can hang up without losing their turn
  * the AI or phone menu booked one                     -> call-back
Waiting callers get a text with their place in line and the expected wait. Supervisors are alerted when a queue's wait
grows too long or call-backs are overdue. Agents work the list from the Workspace; each attempt is counted, a missed
attempt is retried later, and the activity report shows how quickly every customer was called back.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import settings_store
from .models import Callback, Call, LiveCall, Notice, User

_noticed: set[str] = set()
_alerted: dict[str, datetime] = {}


def cfg(db: Session) -> dict:
    return settings_store.get(db, "callbacks")


def _phone(n: str | None) -> str | None:
    d = re.sub(r"\D", "", n or "")
    if len(d) < 9 or len(d) > 15:
        return None
    return "+" + d if (n or "").startswith("+") or len(d) > 10 else d


def _first_name(db: Session, customer_id: str | None) -> str:
    from .models import Customer
    c = db.get(Customer, customer_id) if customer_id else None
    return (c.full_name.split()[0] if c and c.full_name else "")


def create(db: Session, phone: str | None, source: str, queue: str | None = None, language: str | None = None, reason: str | None = None,
           customer_id: str | None = None, call_id: str | None = None, waited: int = 0) -> Callback | None:
    c = cfg(db)
    p = _phone(phone)
    if not c.get("enabled", True) or not p:
        return None
    since = datetime.utcnow() - timedelta(hours=4)
    open_cb = db.scalar(select(Callback).where(Callback.phone == p, Callback.status.in_(("due", "calling")), Callback.created_at >= since))
    if open_cb:                               # one open call-back per customer: keep the earliest place
        open_cb.reason = open_cb.reason or reason
        open_cb.waited_s = max(open_cb.waited_s or 0, waited)
        return open_cb
    cb = Callback(phone=p, source=source, queue=(queue or "")[:40] or None, language=(language or "")[:20] or None, reason=(reason or "")[:60] or None,
                  customer_id=(customer_id or "")[:20] or None, call_external_id=(call_id or "")[:80] or None, waited_s=int(waited or 0),
                  due_at=datetime.utcnow())
    db.add(cb)
    db.flush()
    if (settings_store.get(db, "integrations").get("sms") or {}).get("send", {}).get("callback_notice", True):
        from . import sms
        mins = int(c.get("due_minutes", 15))
        name = _first_name(db, customer_id)
        sms.send(db, p, f"FastPay: {('Dear ' + name + ', s') if name else 'S'}orry we missed your call. We will call you back on this number within "
                        f"{mins} minutes. You don't need to call again.", "callback")
        cb.notified = True
    return cb


def from_hangup(db: Session, facts: dict) -> Callback | None:
    """After a call ends: a caller who gave up waiting goes on the call-back list."""
    uid = (facts.get("uniqueid") or "")[:80]
    call = db.scalar(select(Call).where(Call.external_id == uid).order_by(Call.id.desc()).limit(1)) if uid else None
    if not call or call.direction != "inbound" or call.handled_by != "abandoned":
        return None
    if (call.wait_s or 0) < int(cfg(db).get("abandoned_min_wait_seconds", 10)):
        return None
    phone = facts.get("caller") or getattr(call, "caller", None) or facts.get("from")
    return create(db, phone, "abandoned", call.queue, call.language, call.intent, call.customer_id, uid, call.wait_s or 0)


def keep_place(db: Session, facts: dict) -> Callback | None:
    """The caller pressed 1 in the queue: called back without losing their turn."""
    uid = (facts.get("uniqueid") or "")[:80]
    lc = db.get(LiveCall, uid) if uid else None
    waited = int((datetime.utcnow() - lc.queued_at).total_seconds()) if lc and lc.queued_at else 0
    return create(db, facts.get("caller") or (lc.caller if lc else None), "keep_place", facts.get("queue") or (lc.queue if lc else None),
                  lc.language if lc else None, facts.get("intent") or (lc.intent if lc else None), lc.customer_id if lc else None, uid, waited)


def queue_notice(db: Session, lc: LiveCall) -> bool:
    """A text to a caller who has just joined a queue: place in line, expected wait, and the keep-my-place option."""
    if not lc or lc.uniqueid in _noticed or lc.direction != "inbound":
        return False
    c = cfg(db)
    if not ((settings_store.get(db, "integrations").get("sms") or {}).get("send", {}).get("queue_notice", True)):
        return False
    p = _phone(lc.caller)
    if not p:
        return False
    ahead = db.scalar(select(func.count()).select_from(LiveCall).where(LiveCall.queue == lc.queue, LiveCall.state == "waiting",
                                                                        LiveCall.queued_at <= (lc.queued_at or datetime.utcnow()))) or 1
    since = datetime.utcnow() - timedelta(hours=2)
    waits = [x for (x,) in db.execute(select(Call.wait_s).where(Call.queue == lc.queue, Call.started_at >= since, Call.handled_by.in_(("human", "ai_then_human"))))]
    avg = (sum(w or 0 for w in waits) / len(waits)) if waits else 60
    est = max(1, round(ahead * max(avg, 30) / 60))
    if est * 60 < int(c.get("queue_notice_after_seconds", 0) or 0):
        return False
    _noticed.add(lc.uniqueid)
    if len(_noticed) > 5000:
        _noticed.clear()
    from . import sms
    keep = " Press 1 to be called back without losing your place." if c.get("keep_place", True) else ""
    return sms.send(db, p, f"FastPay: thank you for calling. You are number {ahead} in line, about {est} minute{'s' if est != 1 else ''}.{keep}", "queue")


# ------------------------------------------------------------------ the list
def due(db: Session, user: User | None = None, limit: int = 50) -> list[dict]:
    rows = list(db.scalars(select(Callback).where(Callback.status.in_(("due", "calling"))).order_by(Callback.due_at).limit(limit)))
    now = datetime.utcnow()
    mins = int(cfg(db).get("due_minutes", 15))
    out = []
    for r in rows:
        overdue = int((now - r.created_at).total_seconds() // 60) - mins
        out.append({"id": r.id, "phone": r.phone, "masked": r.phone[:-4].rjust(len(r.phone) - 4, "•")[:4] + "…" + r.phone[-3:], "queue": r.queue,
                    "language": r.language, "reason": r.reason, "source": r.source, "waited": r.waited_s, "status": r.status, "attempts": r.attempts,
                    "since": r.created_at.isoformat(timespec="seconds"), "due": r.due_at.isoformat(timespec="seconds"), "ready": r.due_at <= now,
                    "overdue_minutes": max(0, overdue), "claimed_by": r.claimed_by, "customer": _first_name(db, r.customer_id) or None})
    return out


def claim(db: Session, cb_id: int, user: User) -> Callback:
    cb = db.get(Callback, cb_id)
    if not cb or cb.status not in ("due", "calling"):
        raise LookupError("This call-back is already done")
    if cb.status == "calling" and cb.claimed_by not in (None, user.id) and cb.claimed_at and cb.claimed_at > datetime.utcnow() - timedelta(minutes=10):
        raise LookupError("A colleague is calling this customer now")
    cb.status, cb.claimed_by, cb.claimed_at, cb.attempts = "calling", user.id, datetime.utcnow(), (cb.attempts or 0) + 1
    return cb


def finish(db: Session, cb_id: int, user: User, result: str, note: str = "") -> Callback:
    if result not in ("done", "no_answer", "cancelled"):
        raise ValueError("result: done, no_answer or cancelled")
    cb = db.get(Callback, cb_id)
    if not cb:
        raise LookupError("No such call-back")
    c = cfg(db)
    cb.note = (note or "")[:200] or cb.note
    if result == "no_answer" and (cb.attempts or 0) < int(c.get("max_attempts", 3)):
        cb.status, cb.due_at, cb.claimed_by = "due", datetime.utcnow() + timedelta(minutes=int(c.get("retry_minutes", 10))), None
    else:
        cb.status, cb.done_at = result, datetime.utcnow()
    return cb


def counts(db: Session) -> dict:
    now = datetime.utcnow()
    mins = int(cfg(db).get("due_minutes", 15))
    rows = list(db.scalars(select(Callback).where(Callback.status.in_(("due", "calling")))))
    day0 = datetime.combine(now.date(), datetime.min.time())
    done = list(db.scalars(select(Callback).where(Callback.done_at >= day0, Callback.status == "done")))
    return {"open": len(rows), "overdue": sum(1 for r in rows if (now - r.created_at).total_seconds() > mins * 60),
            "done_today": len(done), "avg_minutes_today": round(sum((r.done_at - r.created_at).total_seconds() for r in done) / 60 / len(done), 1) if done else None}


# ------------------------------------------------------------------ alerts for supervisors (jobs, every 30 s)
def alerts(db: Session) -> dict:
    c = cfg(db)
    now = datetime.utcnow()
    limit = int(c.get("alert_wait_seconds", 120))
    every = timedelta(minutes=int(c.get("alert_every_minutes", 10)))
    sent = 0
    for lc in db.scalars(select(LiveCall).where(LiveCall.state == "waiting", LiveCall.queued_at.is_not(None))):
        wait = (now - lc.queued_at).total_seconds()
        key = f"wait:{lc.queue}"
        if wait >= limit and now - _alerted.get(key, datetime.min) >= every:
            _alerted[key] = now
            db.add(Notice(kind="queue", severity="warning", title=f"Long wait in {lc.queue}", ref=f"wait:{lc.queue}:{now:%Y%m%d%H%M}",
                          body=f"A caller has waited {int(wait // 60)} min {int(wait % 60)} s. Add agents on the Switchboard or offer call-backs."))
            sent += 1
    n = counts(db)
    if n["overdue"] and now - _alerted.get("callbacks", datetime.min) >= every:
        _alerted["callbacks"] = now
        db.add(Notice(kind="callbacks", severity="warning", title=f"{n['overdue']} call-back(s) overdue", ref=f"callbacks:{now:%Y%m%d%H%M}",
                      body="Customers are waiting to be called back. Open the Workspace › Call-backs."))
        sent += 1
    return {"alerts": sent, **n}
