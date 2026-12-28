"""Outbound campaigns (8.6): collections, KYC renewals and service calls, made by agents from their browser phone.

Before a number is offered to an agent it must pass every check, in this order (the reason is kept on the contact):
  1. do-not-call   the number is on the do-not-call list for everything, or for this kind of campaign
  2. consent       marketing needs consent given; any other campaign stops when the customer withdrew it
  3. calling hours inside the campaign's hours and days in the customer's own time zone, never on a holiday
  4. frequency     no more than N campaign calls a week to one number, and a minimum gap between calls
  5. attempts      no more than the campaign's attempts per contact
Dialling modes:
  preview      the agent sees the customer, the reason and the script, then presses Call
  progressive  the next call starts by itself a few seconds after wrap-up (the agent can stop it); one call per
               free agent, so no customer ever answers to silence (no abandoned calls, unlike predictive dialling)
Outcomes decide what happens next: no answer / busy / voicemail are tried again later; a promise to pay is recorded
with amount and date; "do not call me" puts the number on the do-not-call list at once.
"""
from __future__ import annotations

import csv
import io
import re
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from . import regional, settings_store
from .models import Campaign, CampaignContact, Consent, Customer, DoNotCall, User

PURPOSES = {"collections": "Collections", "kyc_renewal": "KYC renewals", "service": "Service follow-up", "marketing": "Marketing"}
MODES = {"preview": "Preview", "progressive": "Progressive"}
OUTCOMES = {
    "reached": ("Reached: resolved", "final"), "promise_to_pay": ("Promise to pay", "final"), "paid": ("Already paid", "final"),
    "kyc_booked": ("KYC update booked or done", "final"), "callback": ("Call back later", "callback"), "no_answer": ("No answer", "retry"),
    "busy": ("Busy", "retry"), "voicemail": ("Voicemail / message left", "retry"), "wrong_number": ("Wrong number", "final"),
    "refused": ("Refused to talk", "final"), "do_not_call": ("Asked not to be called", "dnc"), "dispute": ("Disputes the amount", "final"),
}
FOR = {"collections": ["promise_to_pay", "paid", "dispute", "reached", "callback", "no_answer", "busy", "voicemail", "wrong_number", "refused", "do_not_call"],
       "kyc_renewal": ["kyc_booked", "reached", "callback", "no_answer", "busy", "voicemail", "wrong_number", "refused", "do_not_call"],
       "service": ["reached", "callback", "no_answer", "busy", "voicemail", "wrong_number", "refused", "do_not_call"],
       "marketing": ["reached", "callback", "no_answer", "busy", "voicemail", "wrong_number", "refused", "do_not_call"]}
COUNTRY_TZ = {"ET": "Africa/Addis_Ababa", "KE": "Africa/Nairobi", "SO": "Africa/Mogadishu", "ER": "Africa/Asmara", "DJ": "Africa/Djibouti",
              "US": "America/New_York", "CA": "America/Toronto", "GB": "Europe/London", "DE": "Europe/Berlin", "SE": "Europe/Stockholm",
              "NO": "Europe/Oslo", "NL": "Europe/Amsterdam", "FR": "Europe/Paris", "IT": "Europe/Rome", "SA": "Asia/Riyadh", "AE": "Asia/Dubai",
              "IL": "Asia/Jerusalem", "ZA": "Africa/Johannesburg", "AU": "Australia/Sydney", "UG": "Africa/Kampala", "SD": "Africa/Khartoum"}
DEFAULT_SCRIPTS = {
    "collections": "Hello {first_name}, this is {agent} from FastPay. I'm calling about the balance of {amount_due} {currency} on your account, due on {due_date}. "
                   "Is now a good time? … Can we agree a date for the payment?",
    "kyc_renewal": "Hello {first_name}, this is {agent} from FastPay. Your identity documents on file expire on {kyc_expiry}. "
                   "To keep sending money without interruption, please update them in the app or at an agent. Can I help you do that now?",
    "service": "Hello {first_name}, this is {agent} from FastPay, following up on your recent request.",
    "marketing": "Hello {first_name}, this is {agent} from FastPay.",
}


class Invalid(ValueError):
    pass


def cfg(db: Session) -> dict:
    return settings_store.get(db, "campaigns")


def digits(n: str | None) -> str:
    return re.sub(r"\D", "", n or "")


def _same(a: str, b: str) -> bool:
    return bool(a) and bool(b) and (a == b or (len(a) >= 9 and len(b) >= 9 and a[-9:] == b[-9:]))


# ------------------------------------------------------------------ do-not-call and consent
def dnc_entry(db: Session, number: str | None, purpose: str | None = None) -> DoNotCall | None:
    d = digits(number)
    if len(d) < 7:
        return None
    now = datetime.utcnow()
    scopes = ["all"] + ([purpose] if purpose in ("marketing", "collections") else [])
    for e in db.scalars(select(DoNotCall).where(DoNotCall.digits.like(f"%{d[-9:]}"), DoNotCall.scope.in_(scopes))):
        if (e.expires_at is None or e.expires_at > now) and _same(e.digits, d):
            return e
    return None


def add_dnc(db: Session, number: str, scope: str, reason: str, source: str, by: str, days: int | None = None) -> DoNotCall:
    d = digits(number)
    if len(d) < 7 or len(d) > 15:
        raise Invalid("A phone number in international format, e.g. +251911234567")
    if scope not in ("all", "marketing", "collections"):
        raise Invalid("Scope: all, marketing or collections")
    e = dnc_entry(db, d)
    if e and e.scope == scope:
        return e
    e = DoNotCall(digits=d, scope=scope, reason=(reason or "")[:120] or None, source=source, added_by=by,
                  expires_at=datetime.utcnow() + timedelta(days=days) if days else None)
    db.add(e)
    db.flush()
    _cust_event(db, None, d, "do_not_call", f"don't call ({scope})", by)
    return e


def consent_state(db: Session, customer_id: str | None, number: str | None, purpose: str) -> str | None:
    """'granted', 'withdrawn' or None (nothing recorded), the latest record for this purpose or for any purpose."""
    d = digits(number)
    conds = []
    if customer_id:
        conds.append(Consent.customer_id == customer_id)
    if len(d) >= 9:
        conds.append(Consent.digits.like(f"%{d[-9:]}"))
    if not conds:
        return None
    row = db.scalar(select(Consent).where(or_(*conds), Consent.purpose.in_((purpose, "any")), Consent.channel.in_(("voice", "any")))
                    .order_by(Consent.at.desc()).limit(1))
    return row.status if row else None


def set_consent(db: Session, customer_id: str | None, number: str | None, purpose: str, status: str, source: str, by: str, channel: str = "voice") -> Consent:
    if purpose not in (*PURPOSES, "any"):
        raise Invalid("Purpose: " + ", ".join(PURPOSES) + " or any")
    if status not in ("granted", "withdrawn"):
        raise Invalid("granted or withdrawn")
    c = Consent(customer_id=customer_id or None, digits=digits(number) or None, purpose=purpose, channel=channel, status=status,
                source=(source or "")[:40] or None, by=by)
    db.add(c)
    db.flush()
    _cust_event(db, customer_id, digits(number), "consent", f"{purpose} {status}", by)
    return c


def _cust_event(db: Session, customer_id: str | None, d: str, field: str, new: str, by: str) -> None:
    """8.6.1: contact preferences on the customer's timeline (so the next agent respects them)."""
    from . import updates
    if not customer_id and d and len(d) >= 9:
        cu = db.scalar(select(Customer).where(Customer.phone.like(f"%{d[-9:]}")).limit(1))
        customer_id = cu.id if cu else None
    if customer_id:
        updates.customer_change(db, customer_id, field, None, new, by)


# ------------------------------------------------------------------ campaign settings
def defaults(purpose: str, db: Session) -> dict:
    c = cfg(db)
    return {"hours": list(c["default_hours"]), "days": list(c["default_days"]), "max_attempts": 4, "retry_minutes": 180, "wrap_seconds": 20,
            "require_consent": purpose == "marketing", "script": DEFAULT_SCRIPTS.get(purpose, ""), "agents": [], "queue": "",
            "sms_text": "", "starts_on": None, "ends_on": None, "priority": "oldest"}


def check(db: Session, v: dict, old: Campaign | None = None) -> dict:
    name = str(v.get("name") or (old.name if old else "")).strip()[:80]
    purpose = v.get("purpose") or (old.purpose if old else "")
    mode = v.get("mode") or (old.mode if old else "preview")
    if not name:
        raise Invalid("Give the campaign a name")
    if purpose not in PURPOSES:
        raise Invalid("Kind: " + ", ".join(PURPOSES.values()))
    if mode not in MODES:
        raise Invalid("Dialling: preview or progressive")
    s = {**defaults(purpose, db), **(old.settings if old else {}), **(v.get("settings") or {})}
    h = s.get("hours") or ["08:00", "20:00"]
    if not (isinstance(h, list) and len(h) == 2 and all(re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", x or "") for x in h) and h[0] < h[1]):
        raise Invalid("Calling hours: from and to, e.g. 08:00 to 20:00")
    if h[0] < "07:00" or h[1] > "21:00":
        raise Invalid("Calling hours must stay between 07:00 and 21:00 in the customer's time zone")
    s["days"] = sorted({int(x) for x in s.get("days") or [] if str(x).isdigit() and 0 <= int(x) <= 6}) or [0, 1, 2, 3, 4]
    for k, lo, hi in (("max_attempts", 1, 10), ("retry_minutes", 15, 4320), ("wrap_seconds", 5, 120)):
        try:
            s[k] = int(s[k])
        except (TypeError, ValueError):
            raise Invalid(f"{k}: a whole number")
        if not lo <= s[k] <= hi:
            raise Invalid(f"{k}: {lo}-{hi}")
    if purpose == "marketing":
        s["require_consent"] = True                     # never without consent
    s["require_consent"] = bool(s.get("require_consent"))
    s["script"] = str(s.get("script") or "")[:2000]
    s["sms_text"] = str(s.get("sms_text") or "")[:300]
    s["agents"] = [int(a) for a in s.get("agents") or [] if str(a).isdigit()][:500]
    for k in ("starts_on", "ends_on"):
        if s.get(k):
            try:
                date.fromisoformat(s[k])
            except ValueError:
                raise Invalid(f"{k}: a date like 2027-01-04")
    return {"name": name, "purpose": purpose, "mode": mode, "settings": s}


# ------------------------------------------------------------------ the checks before a number is offered
def _zone_for(db: Session, contact: CampaignContact) -> ZoneInfo:
    cu = db.get(Customer, contact.customer_id) if contact.customer_id else None
    tzname = COUNTRY_TZ.get((cu.country if cu else "") or "")
    if not tzname:
        from . import dialing
        cty = dialing.country_of("+" + digits(contact.phone)) if digits(contact.phone) else None
        tzname = COUNTRY_TZ.get(cty[0] if cty else "")
    return ZoneInfo(tzname) if tzname else regional.tz(db)


def next_window(db: Session, camp: Campaign, contact: CampaignContact, now: datetime) -> datetime | None:
    """None when calling now is allowed, else the next allowed moment (UTC)."""
    s = camp.settings or {}
    zone = _zone_for(db, contact)
    hols = set(settings_store.get(db, "sla").get("calendar", {}).get("holidays") or []) if cfg(db).get("quiet_holidays", True) else set()
    loc = now.replace(tzinfo=ZoneInfo("UTC")).astimezone(zone)
    a, b = s["hours"]
    for i in range(0, 15):
        d = (loc + timedelta(days=i)).date()
        if d.weekday() not in s["days"] or d.isoformat() in hols:
            continue
        start = datetime.combine(d, time(int(a[:2]), int(a[3:])), tzinfo=zone)
        end = datetime.combine(d, time(int(b[:2]), int(b[3:])), tzinfo=zone)
        if i == 0 and start <= loc < end:
            return None
        if loc < start:
            return start.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)
    return now + timedelta(days=1)


def _recent_tries(db: Session, d: str, since: datetime) -> list[datetime]:
    out = []
    for c in db.scalars(select(CampaignContact).where(CampaignContact.phone.like(f"%{d[-9:]}"), CampaignContact.last_at >= since)):
        out += [datetime.fromisoformat(t) for t in (c.data or {}).get("_tries", []) if datetime.fromisoformat(t) >= since]
    return out


def eligible(db: Session, camp: Campaign, c: CampaignContact, now: datetime | None = None) -> tuple[str, str, datetime | None]:
    """('ok'|'later'|'never', reason, retry-at)."""
    now = now or datetime.utcnow()
    s = camp.settings or {}
    e = dnc_entry(db, c.phone, camp.purpose)
    if e:
        return "never", "On the do-not-call list" + (f" ({e.scope})" if e.scope != "all" else ""), None
    st = consent_state(db, c.customer_id, c.phone, camp.purpose)
    if st == "withdrawn":
        return "never", "Consent withdrawn", None
    if s.get("require_consent") and st != "granted":
        return "never", "No consent recorded for this kind of call", None
    if c.customer_id:
        cu = db.get(Customer, c.customer_id)
        if cu and camp.purpose != "collections" and (cu.account_status or "active") in ("closed",):
            return "never", "Account closed", None
    if (c.attempts or 0) >= s.get("max_attempts", 4):
        return "never", "All attempts used", None
    w = next_window(db, camp, c, now)
    if w:
        return "later", "Outside calling hours in the customer's time zone", w
    d = digits(c.phone)
    cap, gap = int(cfg(db).get("frequency_cap_per_week", 3)), int(cfg(db).get("min_gap_hours", 4))
    tries = _recent_tries(db, d, now - timedelta(days=7))
    if len(tries) >= cap:
        return "later", f"Already called {len(tries)} times this week", min(tries) + timedelta(days=7)
    last = max(tries) if tries else None
    if last and now - last < timedelta(hours=gap):
        return "later", f"Called less than {gap} h ago", last + timedelta(hours=gap)
    if s.get("ends_on") and now.date() > date.fromisoformat(s["ends_on"]):
        return "never", "Campaign end date passed", None
    return "ok", "", None


# ------------------------------------------------------------------ agents: the next customer to call
def _render(script: str, c: CampaignContact, agent: User) -> str:
    vals = {"first_name": (c.name or "").split(" ")[0] or "there", "name": c.name or "", "agent": (agent.full_name or "").split(" ")[0], **{k: v for k, v in (c.data or {}).items() if not k.startswith("_")}}
    return re.sub(r"\{(\w+)\}", lambda m: str(vals.get(m.group(1), "…")), script or "")


def contact_json(db: Session, camp: Campaign, c: CampaignContact, agent: User | None = None) -> dict:
    cu = db.get(Customer, c.customer_id) if c.customer_id else None
    return {"id": c.id, "campaign": {"id": camp.id, "name": camp.name, "purpose": camp.purpose, "purpose_label": PURPOSES[camp.purpose], "mode": camp.mode,
                                     "wrap_seconds": (camp.settings or {}).get("wrap_seconds", 20)},
            "phone": c.phone, "name": c.name, "customer_id": c.customer_id, "status": c.status, "attempts": c.attempts, "outcome": c.outcome,
            "data": {k: v for k, v in (c.data or {}).items() if not k.startswith("_")}, "note": c.note, "promise": c.promise,
            "customer": {"title": cu.title, "kyc_status": cu.kyc_status, "kyc_expiry": cu.kyc_expiry.isoformat() if cu.kyc_expiry else None,
                         "account_status": cu.account_status, "language": cu.language, "country": cu.country} if cu else None,
            "script": _render((camp.settings or {}).get("script", ""), c, agent) if agent else None,
            "outcomes": [{"code": o, "label": OUTCOMES[o][0]} for o in FOR[camp.purpose]],
            "local_time": _local_time(_zone_for(db, c))}


def _local_time(zone: ZoneInfo) -> str:
    return datetime.now(zone).strftime("%H:%M") + " · " + zone.key.split("/")[-1].replace("_", " ")


def my_campaigns(db: Session, u: User) -> list[Campaign]:
    return [k for k in db.scalars(select(Campaign).where(Campaign.status == "running").order_by(Campaign.id))
            if not (k.settings or {}).get("agents") or u.id in k.settings["agents"]]


def next_contact(db: Session, u: User, campaign_id: int | None = None) -> dict | None:
    now = datetime.utcnow()
    mine = db.scalar(select(CampaignContact).where(CampaignContact.agent_id == u.id, CampaignContact.status == "calling"))
    if mine:
        camp = db.get(Campaign, mine.campaign_id)
        return contact_json(db, camp, mine, u)
    camps = [k for k in my_campaigns(db, u) if not campaign_id or k.id == campaign_id]
    for camp in camps:
        order = {"oldest": CampaignContact.id, "amount": CampaignContact.id}.get((camp.settings or {}).get("priority"), CampaignContact.id)
        q = (select(CampaignContact).where(CampaignContact.campaign_id == camp.id, CampaignContact.status == "pending",
                                           or_(CampaignContact.next_at.is_(None), CampaignContact.next_at <= now)).order_by(CampaignContact.next_at.is_not(None), order).limit(60))
        for c in db.scalars(q):
            ok, why, when = eligible(db, camp, c, now)
            if ok == "never":
                c.status, c.skip_reason = "skipped", why[:60]
                continue
            if ok == "later":
                c.next_at, c.skip_reason = when, why[:60]
                continue
            c.status, c.agent_id, c.claimed_at, c.skip_reason = "calling", u.id, now, None
            c.attempts = (c.attempts or 0) + 1
            c.last_at = now
            c.data = {**(c.data or {}), "_tries": [*(c.data or {}).get("_tries", [])[-20:], now.isoformat(timespec="seconds")]}
            db.flush()
            return contact_json(db, camp, c, u)
    db.flush()
    return None


def record(db: Session, cid: int, u: User, outcome: str, note: str = "", promise: dict | None = None, callback_at: str | None = None) -> CampaignContact:
    c = db.get(CampaignContact, cid)
    if not c:
        raise LookupError("No such contact")
    camp = db.get(Campaign, c.campaign_id)
    if outcome not in FOR[camp.purpose]:
        raise Invalid("Choose an outcome from the list")
    if c.agent_id not in (None, u.id) and c.status == "calling" and u.role == "agent":
        raise Invalid("A colleague has this contact")
    s = camp.settings or {}
    now = datetime.utcnow()
    c.outcome, c.note, c.agent_id = outcome, (note or "")[:300] or c.note, u.id
    kind = OUTCOMES[outcome][1]
    if outcome == "promise_to_pay":
        try:
            amt, d = float((promise or {}).get("amount")), date.fromisoformat((promise or {}).get("date"))
        except (TypeError, ValueError):
            raise Invalid("Promise to pay: the amount and the date")
        if amt <= 0 or d < now.date() or d > now.date() + timedelta(days=120):
            raise Invalid("Promise: an amount above 0 and a date within 120 days")
        c.promise = {"amount": round(amt, 2), "date": d.isoformat(), "by": u.username}
    if kind == "final":
        c.status, c.next_at = "done", None
    elif kind == "dnc":
        add_dnc(db, c.phone, "all", "Customer asked during a campaign call", "customer_request", u.username)
        if c.customer_id:
            set_consent(db, c.customer_id, c.phone, "any", "withdrawn", f"campaign {camp.id} call", u.username)
        c.status, c.next_at = "done", None
    elif kind == "callback":
        try:
            when = datetime.fromisoformat(callback_at) if callback_at else now + timedelta(hours=2)
        except ValueError:
            raise Invalid("Call back at: a date and time")
        if when.tzinfo:
            when = when.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)
        c.status, c.next_at = "pending", max(when, now + timedelta(minutes=15))
    else:  # retry
        if (c.attempts or 0) >= s.get("max_attempts", 4):
            c.status, c.next_at = "done", None
        else:
            c.status, c.next_at = "pending", now + timedelta(minutes=s.get("retry_minutes", 180))
    c.claimed_at = None
    db.flush()
    return c


def release_stale(db: Session, minutes: int = 30) -> int:
    n = 0
    for c in db.scalars(select(CampaignContact).where(CampaignContact.status == "calling", CampaignContact.claimed_at < datetime.utcnow() - timedelta(minutes=minutes))):
        c.status, c.claimed_at, c.next_at = "pending", None, datetime.utcnow() + timedelta(minutes=30)
        n += 1
    return n


# ------------------------------------------------------------------ building the list
def add_contacts(db: Session, camp: Campaign, rows: list[dict]) -> dict:
    have = {digits(p) for (p,) in db.execute(select(CampaignContact.phone).where(CampaignContact.campaign_id == camp.id))}
    added, dup, bad = 0, 0, 0
    for r in rows:
        phone = str(r.get("phone") or "").strip()
        d = digits(phone)
        cid = str(r.get("customer_id") or "").strip() or None
        cu = db.get(Customer, cid) if cid else None
        if not d and cu:
            phone, d = cu.phone, digits(cu.phone)
        if len(d) < 9 or len(d) > 15:
            bad += 1
            continue
        if d in have:
            dup += 1
            continue
        have.add(d)
        data = {k: str(v)[:80] for k, v in r.items() if k not in ("phone", "customer_id", "name") and v not in (None, "")}
        db.add(CampaignContact(campaign_id=camp.id, customer_id=cid if cu else None, phone="+" + d, name=(r.get("name") or (cu.full_name if cu else None) or "")[:120] or None, data=data))
        added += 1
    db.flush()
    return {"added": added, "duplicates": dup, "invalid": bad}


def import_csv(db: Session, camp: Campaign, text: str) -> dict:
    rd = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    if not rd.fieldnames or not ({"phone", "customer_id"} & {f.strip().lower() for f in rd.fieldnames}):
        raise Invalid("The file needs a header row with a phone or customer_id column")
    rows = []
    for i, r in enumerate(rd):
        if i >= 20000:
            break
        rows.append({(k or "").strip().lower(): (v or "").strip() for k, v in r.items()})
    return add_contacts(db, camp, rows)


def kyc_renewal_list(db: Session, camp: Campaign, days: int = 30) -> dict:
    """Customers whose KYC documents expire within `days` (or have expired) and whose account is not closed."""
    lim = date.today() + timedelta(days=days)
    rows = [{"customer_id": c.id, "phone": c.phone, "name": c.full_name, "kyc_expiry": c.kyc_expiry.isoformat(), "kyc_status": c.kyc_status}
            for c in db.scalars(select(Customer).where(Customer.kyc_expiry.is_not(None), Customer.kyc_expiry <= lim,
                                                       Customer.kyc_status.in_(("verified", "expired", "review_due")), Customer.account_status != "closed")
                                .order_by(Customer.kyc_expiry).limit(5000))]
    return add_contacts(db, camp, rows)


def send_texts(db: Session, camp: Campaign, by: str) -> dict:
    """The campaign's text message to every pending contact that may be contacted (once each)."""
    from . import sms
    text = (camp.settings or {}).get("sms_text") or ""
    if not text:
        raise Invalid("Write the text message first (campaign settings)")
    why = sms.ready(db)
    if why:
        raise Invalid(why)
    sent = skipped = 0
    for c in db.scalars(select(CampaignContact).where(CampaignContact.campaign_id == camp.id, CampaignContact.status == "pending")):
        if (c.data or {}).get("_sms"):
            continue
        if dnc_entry(db, c.phone, camp.purpose) or consent_state(db, c.customer_id, c.phone, camp.purpose) == "withdrawn" or \
                ((camp.settings or {}).get("require_consent") and consent_state(db, c.customer_id, c.phone, camp.purpose) != "granted"):
            skipped += 1
            continue
        if sms.send(db, c.phone, _render(text, c, User(full_name="FastPay")), "campaign"):
            c.data = {**(c.data or {}), "_sms": datetime.utcnow().isoformat(timespec="seconds")}
            sent += 1
    db.flush()
    return {"sent": sent, "skipped": skipped}


def stats(db: Session, camp: Campaign) -> dict:
    rows = list(db.execute(select(CampaignContact.status, CampaignContact.outcome, func.count()).where(CampaignContact.campaign_id == camp.id)
                           .group_by(CampaignContact.status, CampaignContact.outcome)))
    total = sum(n for *_, n in rows)
    by_status, by_outcome = {}, {}
    for st, oc, n in rows:
        by_status[st] = by_status.get(st, 0) + n
        if oc:
            by_outcome[oc] = by_outcome.get(oc, 0) + n
    reached = sum(n for o, n in by_outcome.items() if o not in ("no_answer", "busy", "voicemail", "wrong_number"))
    tried = sum(n for o, n in by_outcome.items())
    promises = list(db.scalars(select(CampaignContact.promise).where(CampaignContact.campaign_id == camp.id, CampaignContact.outcome == "promise_to_pay")))
    skipped = dict(db.execute(select(CampaignContact.skip_reason, func.count()).where(CampaignContact.campaign_id == camp.id, CampaignContact.status == "skipped")
                              .group_by(CampaignContact.skip_reason)).all())
    return {"total": total, "status": by_status, "outcomes": {OUTCOMES[k][0]: v for k, v in by_outcome.items()}, "contact_rate": round(100 * reached / tried) if tried else None,
            "done_pct": round(100 * (by_status.get("done", 0) + by_status.get("skipped", 0)) / total) if total else 0,
            "promised": round(sum(float(p.get("amount", 0)) for p in promises if p), 2), "promises": len(promises), "skipped": skipped}


def campaign_json(db: Session, k: Campaign, with_stats: bool = True) -> dict:
    out = {"id": k.id, "name": k.name, "purpose": k.purpose, "purpose_label": PURPOSES[k.purpose], "mode": k.mode, "status": k.status,
           "settings": k.settings, "created_by": k.created_by, "created_at": k.created_at.isoformat(timespec="minutes") if k.created_at else None}
    if with_stats:
        out["stats"] = stats(db, k)
    return out
