"""Phase 1 telephony integration: routing decisions and call-event intake.

The PBX (Asterisk or FreeSWITCH) asks the platform where to send each call, then reports call events.
Both endpoints authenticate with a shared token (CC_TELEPHONY_TOKEN) and are only reachable from the
telephony network. Templates for Asterisk are in infra/asterisk/.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import settings_store
from .models import Call, Customer, User
from .sla import _cal, _is_workday, _at
from . import secrets_service as _sv


def in_business_hours(db: Session, now_utc: datetime) -> bool:
    from .sla import is_open
    tz, cal = _cal(db)
    return is_open(now_utc, cal, tz)


def decide_route(db: Session, language: str, intent: str, agents_free: int, queue_length: int = 0, now: datetime | None = None) -> dict:
    cfg = settings_store.get(db, "routing")
    now = now or datetime.utcnow()
    mode = cfg["languages"].get(language, "ai")
    open_ = in_business_hours(db, now)
    base = {"queue": f"CS-{language.split()[0]}", "language": language, "ring_seconds": cfg["ring_seconds"], "queue_wait_seconds": cfg["queue_wait_seconds"]}
    if intent in cfg["always_human_intents"]:
        if agents_free > 0:
            return {**base, "route": "human", "fallback": "callback_p1", "reason": f"'{intent}' must be handled by a person"}
        return {**base, "route": "ai_then_callback", "fallback": "callback_p1", "reason": f"'{intent}' needs a person and none is free: AI takes details and books a priority callback"}
    if queue_length >= cfg["max_queue"]:
        return {**base, "route": "ai", "reason": "Queue full"}
    if not open_:
        return {**base, "route": "ai" if cfg["after_hours_ai"] else "voicemail", "reason": "Outside working hours"}
    if mode == "human_only":
        return {**base, "route": "human", "fallback": "queue", "reason": f"{language} is set to people only"}
    if agents_free > 0:
        return {**base, "route": "human", "fallback": "ai", "reason": "Agent free: ring first, AI answers if not picked up"}
    return {**base, "route": "queue_then_ai", "reason": "All agents busy: wait in queue, then AI answers",
            **({"ai_review": True} if mode == "pilot" else {})}


def ingest_call_event(db: Session, ev: dict) -> Call:
    ext = str(ev["external_id"])[:80]
    c = db.scalar(select(Call).where(Call.external_id == ext))
    started = datetime.fromisoformat(ev["started_at"].replace("Z", "+00:00")).astimezone(timezone.utc).replace(tzinfo=None) if ev.get("started_at") else datetime.utcnow()
    if not c:
        c = Call(external_id=ext, started_at=started, language=ev.get("language", "English"), queue=ev.get("queue", "CS-English"), intent=ev.get("intent", "Unknown"),
                 handled_by=ev.get("handled_by", "abandoned"), wait_s=0, handle_s=0)
        db.add(c)
    for k in ("language", "queue", "intent", "handled_by", "disposition", "transcript", "summary", "service_line", "recording"):
        if ev.get(k) is not None:
            setattr(c, k, ev[k])
    for k in ("wait_s", "handle_s", "csat"):
        if ev.get(k) is not None:
            setattr(c, k, int(ev[k]))
    if ev.get("first_contact_resolved") is not None:
        c.first_contact_resolved = bool(ev["first_contact_resolved"])
    if ev.get("agent_username"):
        u = db.scalar(select(User).where(User.username == ev["agent_username"]))
        c.agent_id = u.id if u else None
    if ev.get("caller_phone") and not c.caller:
        c.caller = str(ev["caller_phone"])[:32]
    if ev.get("caller_phone") and not c.customer_id:
        cu = db.scalar(select(Customer).where(Customer.phone == ev["caller_phone"]))
        c.customer_id = cu.id if cu else None
    db.flush()
    return c


# ------------------------------------------------------------------ outbound and internal calls (dial pad)
ROLE_LABEL = {"agent": "Agent", "supervisor": "Supervisor", "manager": "Manager", "compliance": "Compliance officer", "admin": "Administrator", "office": "Office"}


def extension_of(db: Session, user: User) -> str:
    return str(int(settings_store.get(db, "telephony")["extension_base"]) + user.id)


def directory(db: Session) -> dict:
    """Staff extensions and department lines. Extension = extension_base + user id, so it never changes."""
    cfg = settings_store.get(db, "telephony")
    staff = [{"name": u.full_name, "role": ROLE_LABEL.get(u.role, u.role), "ext": str(int(cfg["extension_base"]) + u.id), "status": u.status,
              "languages": u.languages or ""}
             for u in db.scalars(select(User).where(User.active.is_(True), User.role.in_(["agent", "supervisor", "manager", "compliance", "office"])).order_by(User.full_name))]
    from .pbx import departments
    return {"staff": staff, "departments": departments(db)}


def normalise_number(raw: str, cfg: dict) -> str:
    """Return the number in E.164 or raise ValueError with a reason the agent can read: allowed destinations only
    (Phone system > Outbound dialing), blocked prefixes never."""
    from .dialing import normalise
    return normalise(raw, cfg)


def _old_normalise_number(raw: str, cfg: dict) -> str:   # before 8.4.6: +1 only (kept for reference in tests)
    digits = "".join(c for c in str(raw) if c.isdigit())
    if len(digits) == 10:
        digits = "1" + digits
    if len(digits) != 11 or not digits.startswith("1"):
        raise ValueError("Enter a US or Canadian number: 10 digits, or +1 and 10 digits.")
    if not {"US", "CA"} & set(cfg.get("outbound_countries") or []):
        raise ValueError("Outbound calls to North America are switched off in Platform settings.")
    area, exch = digits[1:4], digits[4:7]
    if area[0] in "01" or exch[0] in "01":
        raise ValueError("That isn't a valid North American number.")
    if area in set(cfg.get("blocked_area_codes") or []):
        raise ValueError(f"Calls to area code {area} are blocked (outside the US and Canada, or premium rate).")
    return "+" + digits


def resolve_target(db: Session, target_type: str, value: str) -> dict:
    """What to dial and what the agent may see. A customer's full number never leaves the server."""
    cfg = settings_store.get(db, "telephony")
    if target_type == "customer":
        c = db.get(Customer, value)
        if not c:
            raise LookupError("No such customer")
        if not c.phone:
            raise ValueError("This customer has no phone number on file.")
        try:
            number = normalise_number(c.phone, cfg)
        except ValueError as e:
            raise ValueError(f"Can't call this customer: {e}")
        from .security import mask_phone
        return {"dial": number, "label": f"Customer {c.id}", "shown": mask_phone(c.phone), "kind": "customer", "customer_id": c.id}
    if target_type == "extension":
        ext = str(value).strip()
        from .pbx import departments
        dep = next((d for d in departments(db) if d["ext"] == ext), None)
        if dep:
            return {"dial": ext, "label": dep["name"], "shown": f"ext. {ext}", "kind": "department"}
        base = int(cfg["extension_base"])
        u = db.get(User, int(ext) - base) if ext.isdigit() and int(ext) > base else None
        if not u or not u.active:
            raise ValueError(f"Extension {ext} doesn't exist.")
        return {"dial": ext, "label": u.full_name, "shown": f"ext. {ext}", "kind": "colleague", "status": u.status}
    if target_type == "number":
        number = normalise_number(value, cfg)
        return {"dial": number, "label": "Outside number", "shown": number, "kind": "number"}
    raise ValueError("target_type must be customer, extension or number")


async def originate(agent_ext: str, dial: str, call_id: str, caller_id: str = "") -> dict:
    """Ask Asterisk (ARI) to ring the agent's own phone first, then connect it to `dial` through the from-agents dialplan.
    Returns mode 'practice' when no phone system is configured: nothing is dialled."""
    import os

    import httpx
    url = os.environ.get("CC_ARI_URL", "").rstrip("/")
    if not url:
        return {"mode": "practice", "state": "not_connected"}
    params = {"endpoint": f"PJSIP/{agent_ext}", "extension": dial, "context": "from-agents", "priority": 1, "timeout": 30,
              "callerId": caller_id or f"FastPay <{agent_ext}>", "channelId": call_id}
    auth = (os.environ.get("CC_ARI_USER", ""), _sv.secret("pbx/ari-password", "telephony"))
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            r = await client.post(f"{url}/ari/channels", params=params, auth=auth,
                                  json={"variables": {"CC_CALL_ID": call_id, "PJSIP_HEADER(add,X-CC-Auto)": "1"}})  # browser phone answers by itself
    except httpx.HTTPError as e:
        raise RuntimeError(f"The phone system isn't answering ({type(e).__name__}).")
    if r.status_code >= 400:
        raise RuntimeError(f"The phone system refused the call (HTTP {r.status_code}).")
    return {"mode": "live", "state": "ringing_agent", "channel": r.json().get("id", call_id)}


# ------------------------------------------------------------------ FastCC (Asterisk) call-end report
LANG_BY_CODE = {"en": "English", "am": "Amharic", "om": "Afaan Oromo", "ti": "Tigrinya", "ar": "Arabic", "fr": "French"}


def _int(v, default=0) -> int:
    try:
        return max(0, int(float(v)))
    except (TypeError, ValueError):
        return default


def is_test_caller(cfg: dict, caller: str | None) -> bool:
    digits = re.sub(r"\D", "", caller or "")
    if not digits:
        return False
    tests = {re.sub(r"\D", "", x) for x in (cfg.get("test_numbers") or [])}
    return len(digits) <= 6 or digits in tests or any(t and digits.endswith(t[-9:]) for t in tests if len(t) >= 9)


REC_RE = re.compile(r"^\d{4}/\d{2}/\d{2}/[A-Za-z0-9._-]{1,100}\.(wav|WAV|mp3|ogg|raw)$")


def ingest_pbx_hangup(db: Session, d: dict) -> Call | None:
    """Turn the facts Asterisk knows at hang-up (sent by the [cc-report] hangup handler through FastAGI) into a call record.
    Keys: uniqueid, direction (in|out), caller, queue, member (e.g. PJSIP/1001), agent_ext, t0, qstart, holdtime, end,
    answered (outbound: seconds talked), ai_used, ivr_session, lang, intent.
    Uses the same external_id as the IVR and the AI voice agent (Asterisk's UNIQUEID), so one call is one record."""
    uid = (d.get("uniqueid") or "").strip()
    if not uid:
        return None
    cfg = settings_store.get(db, "telephony")
    base = int(cfg["extension_base"])
    end, t0 = _int(d.get("end")), _int(d.get("t0"))
    ext = (d.get("agent_ext") or "").strip()
    if not ext and (d.get("member") or "").upper().startswith("PJSIP/"):
        ext = d["member"].split("/", 1)[1].split("-")[0]
    if not ext and d.get("direction") != "out" and _int(d.get("talk")) > 0 and (d.get("peer") or "").upper().startswith("PJSIP/"):
        ext = d["peer"].split("/", 1)[1].split("-")[0]          # a number sent straight to a person (no queue): Dial() answered
    agent = db.get(User, int(ext) - base) if ext.isdigit() and int(ext) > base else None
    ev = {"external_id": uid, "started_at": datetime.fromtimestamp(t0 or end or 0, timezone.utc).isoformat() if (t0 or end) else None}
    if d.get("direction") == "out":
        talk = _int(d.get("answered"))
        ev.update(handled_by="human", queue="Outbound", intent=d.get("intent") or "Outbound call", wait_s=0, handle_s=talk,
                  disposition="answered" if talk else "no_answer")
        if d.get("caller"):
            ev["caller_phone"] = d["caller"]
    else:
        ai_used = str(d.get("ai_used") or "") == "1"
        hold = _int(d.get("holdtime"))
        qstart = _int(d.get("qstart"))
        if agent:
            ev.update(handled_by="ai_then_human" if ai_used else "human", wait_s=hold,
                      handle_s=max(0, end - (qstart + hold)) if qstart and end else (_int(d.get("talk")) or None))
        elif not ai_used:  # the AI voice agent records its own calls; only fill in calls nobody else recorded
            ivr_done = None
            if d.get("ivr_session"):
                from .models import IvrSession
                s = db.get(IvrSession, d["ivr_session"])
                ivr_done = s.outcome if s else None
            ev.update(handled_by="ai" if ivr_done == "self_served" else "abandoned",
                      disposition="resolved" if ivr_done == "self_served" else "abandoned",
                      wait_s=max(0, end - qstart) if qstart and end else 0, handle_s=0)
        else:
            ev = {"external_id": uid}  # AI call with no person: keep the AI's own record, just make sure it exists
        if d.get("queue"):
            ev["queue"] = d["queue"][:40]
        if d.get("lang"):
            ev["language"] = LANG_BY_CODE.get(d["lang"], d["lang"])[:20]
        if d.get("intent"):
            ev["intent"] = d["intent"][:40]
        if d.get("caller"):
            ev["caller_phone"] = d["caller"]
    if d.get("service"):
        ev["service_line"] = re.sub(r"[^A-Za-z0-9 &/().,'-]", "", d["service"])[:40]
    rec = (d.get("recording") or "").strip()
    if REC_RE.match(rec):                                # 8.6.3: the recording, so it can be played from the platform
        ev["recording"] = rec
    if agent:
        ev["agent_username"] = agent.username
    existing = db.scalar(select(Call).where(Call.external_id == uid[:80]))
    if existing is None and not ev.get("handled_by"):
        ev["handled_by"] = "ai"
    c = ingest_call_event(db, {k: v for k, v in ev.items() if v is not None})
    c.direction = "outbound" if d.get("direction") == "out" else "inbound"
    if c.direction == "inbound" and is_test_caller(cfg, d.get("caller")):
        c.is_test = True       # 8.5: a colleague calling from an extension, or a listed test number: kept out of the figures
    return c


# ------------------------------------------------------------------ agent status -> Asterisk queues
async def set_queue_state(agent_ext: str, available: bool) -> dict:
    """Pause or unpause the agent's phone in every Asterisk queue, so calls only ring agents who are Available.
    Runs the [cc-queue-control] dialplan through ARI (a Local channel), so the AMI port can stay closed."""
    import os

    import httpx
    url = os.environ.get("CC_ARI_URL", "").rstrip("/")
    if not url:
        return {"mode": "practice"}
    params = {"endpoint": f"Local/{'resume' if available else 'pause'}-{agent_ext}@cc-queue-control", "extension": "s",
              "context": "cc-null", "priority": 1, "timeout": 5}
    auth = (os.environ.get("CC_ARI_USER", ""), _sv.secret("pbx/ari-password", "telephony"))
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            r = await client.post(f"{url}/ari/channels", params=params, auth=auth)
    except httpx.HTTPError as e:
        return {"mode": "live", "ok": False, "error": type(e).__name__}
    return {"mode": "live", "ok": r.status_code < 400}
