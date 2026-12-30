"""Phones on FastCC (Asterisk): staff phone accounts, browser phone settings, live calls and the supervisors' live board.

Phone passwords are never stored: both the platform and the PBX derive them from CC_PHONE_SECRET (PHONE_SECRET in
pbx.env) and the extension, so the PBX can sync staff from GET /api/telephony/phones without any password crossing
the network. Changing CC_PHONE_SECRET changes every phone password (re-run the PBX sync and re-enter desk phones).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import time
from datetime import datetime, timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from . import settings_store
from .models import Call, Customer, LiveCall, User
from .security import mask_name, mask_phone
from . import secrets_service as _sv

QUEUE_BY_LANG = {"English": "CS-English", "Amharic": "CS-Amharic", "Afaan Oromo": "CS-Afaan", "Tigrinya": "CS-Tigrinya",
                 "Arabic": "CS-Arabic", "French": "CS-French"}
LANG_BY_CODE = {"en": "English", "am": "Amharic", "om": "Afaan Oromo", "ti": "Tigrinya", "ar": "Arabic", "fr": "French"}
PHONE_ROLES = ("agent", "supervisor", "manager", "compliance", "office")   # admins manage the system, they don't take calls
SUPERVISE = ("supervisor", "manager")                              # may listen, coach and join calls
MONITOR_CODES = {"listen": "*221", "coach": "*222", "join": "*223"}
STALE = timedelta(hours=4)


def secret() -> str:
    return _sv.secret("pbx/phone-secret", "phone")


def configured() -> bool:
    return len(secret()) >= 16


def sip_password(ext: str, version: int = 0) -> str:
    """24 letters and digits. install-asterisk.sh computes the same value:
    printf 'fastpay-phone:%s' EXT | openssl dgst -sha256 -hmac SECRET -binary | base64 | tr -dc 'A-Za-z0-9' | head -c 24
    8.10: after the password is replaced (revoked) the extension's version is added: fastpay-phone:EXT:VERSION."""
    mac = hmac.new(secret().encode(), (f"fastpay-phone:{ext}" if not version else f"fastpay-phone:{ext}:{version}").encode(), hashlib.sha256).digest()
    return "".join(c for c in base64.b64encode(mac).decode() if c.isalnum())[:24]


def extension(db: Session, user: User) -> str:
    """Extension = base + user id. The base is the default tenant's (one shared phone system): user ids are unique across
    tenants, so extensions never collide between tenants."""
    return str(int(settings_store.get(db, "telephony", tenant=settings_store.TENANT)["extension_base"]) + user.id)


def has_phone(user: User) -> bool:
    return user.active and user.role in PHONE_ROLES and (user.phone_type or "browser") != "none"


def queues_for_db(db: Session, user: User) -> list[str]:
    from . import pbx
    c = pbx.cfg(db)
    ext = extension(db, user)
    return [q for q, m in pbx.queue_members(db, c).items() if ext in m]


def queues_for(user: User) -> list[str]:
    if user.role == "agent":
        langs = [x.strip() for x in (user.languages or "English").split(",") if x.strip()]
        return [QUEUE_BY_LANG[x] for x in langs if x in QUEUE_BY_LANG] or ["CS-English"]
    return {"supervisor": ["SUPERVISORS"], "compliance": ["COMPLIANCE"]}.get(user.role, [])


def directory(db: Session) -> list[dict]:
    """What the PBX needs to create each staff phone (install-asterisk.sh --sync). No passwords."""
    rows = []
    for u in db.scalars(select(User).where(User.active.is_(True), User.role.in_(PHONE_ROLES)).order_by(User.id)):
        if not has_phone(u):
            continue
        from . import extmgr
        if not extmgr.active(extmgr.for_user(db, u, create=False)):
            continue
        rows.append({"extension": extension(db, u), "name": "".join(c for c in u.full_name if c.isalnum() or c in " .'-")[:40] or u.username,
                     "role": "supervisor" if u.role in SUPERVISE else "agent", "queues": queues_for_db(db, u), "phone": u.phone_type or "browser"})
    return rows


def browser_config(db: Session, user: User, device: dict | None = None) -> dict:
    """Everything the browser phone needs to sign in. Only for the signed-in user, only for browser phones.
    device (8.10): {"key", "ip", "agent"} of this browser, for device approval, revocation and allowed networks."""
    from . import extmgr
    base = {"extension": extension(db, user), "phone_type": user.phone_type or "browser", "can_supervise": user.role in SUPERVISE,
            "name": user.full_name}
    if not has_phone(user):
        return {**base, "mode": "none", "reason": "Your role has no phone." if user.role not in PHONE_ROLES else "Your phone is switched off in Staff & access."}
    e = extmgr.for_user(db, user)
    s, lim, _ = extmgr.effective(e)
    if not extmgr.active(e):
        return {**base, "mode": "none", "reason": "Your extension is switched off. Ask a telephony administrator."}
    if not s["voice_internal"]:
        return {**base, "mode": "none", "reason": "Calls are switched off for your extension."}
    base["video"] = bool(s["video"])
    if (user.phone_type or "browser") == "browser":
        if not s["browser_phone"]:
            return {**base, "mode": "none", "reason": "The browser phone is switched off for your extension: use your desk phone."}
        if device is not None:
            if not extmgr.ip_allowed(lim, device.get("ip")):
                return {**base, "mode": "none", "reason": "Your extension can only be used from the office network."}
            d = extmgr.browser_device(db, e, base["extension"], device["key"], device.get("ip"), device.get("agent", ""))
            if d.status == "pending":
                return {**base, "mode": "none", "reason": "This browser is new for your extension and waits for an administrator's approval (Phone system › Extensions)."}
            if d.status == "revoked":
                return {**base, "mode": "none", "reason": "This browser was removed from your extension. Ask a telephony administrator."}
    if not configured():
        return {**base, "mode": "practice", "reason": "FastCC isn't connected yet (CC_PHONE_SECRET is not set). Calls are practice only."}
    if (user.phone_type or "browser") != "browser":
        return {**base, "mode": "desk", "reason": "You use a desk phone or softphone. Calls ring there; this page still shows who is calling."}
    ice = [s.strip() for s in os.environ.get("CC_PHONE_STUN", "").split(",") if s.strip()]
    return {**base, "mode": "browser", "ws_url": os.environ.get("CC_PHONE_WS", "/phone/ws"), "sip_domain": os.environ.get("CC_PHONE_DOMAIN", "fastpay-blue"),
            "password": sip_password(base["extension"], (e.cred_version or 0) if e else 0), "ice_servers": [{"urls": s} for s in ice] + _turn(user)}


def _turn(user: User) -> list[dict]:
    """9.0: the relay (TURN) for networks that block direct audio, with credentials that expire within hours."""
    from .meetings import turn_servers
    return turn_servers(user)


# ------------------------------------------------------------------ live calls (dialplan events)
def _now() -> datetime:
    return datetime.utcnow()


def _user_by_ext(db: Session, ext: str | None) -> User | None:
    base = int(settings_store.get(db, "telephony")["extension_base"])
    if ext and ext.isdigit() and int(ext) > base:
        return db.get(User, int(ext) - base)
    return None


def _ext_of(member: str | None) -> str | None:
    if member and member.upper().startswith("PJSIP/"):
        return member.split("/", 1)[1].split("-")[0]
    return None


def call_event(db: Session, f: dict) -> LiveCall | None:
    """f: uniqueid, event (arrived|queued|ai|answered|dialing), caller, queue, lang, intent, priority, customer, ivr_session, member, agent_ext."""
    uid = (f.get("uniqueid") or "").strip()[:80]
    ev = f.get("event", "")
    if not uid or ev not in ("arrived", "queued", "ai", "answered", "dialing", "parked"):
        return None
    c = db.get(LiveCall, uid)
    if c is None:
        c = LiveCall(uniqueid=uid, started_at=_now(), direction="outbound" if ev == "dialing" else "inbound", state="ivr", priority=1)
        db.add(c)
    if f.get("caller"):
        c.caller = f["caller"][:30]
    for k, col in (("queue", "queue"), ("intent", "intent"), ("customer", "customer_id"), ("ivr_session", "ivr_session")):
        if f.get(k):
            setattr(c, col, f[k][: {"queue": 40, "intent": 60, "customer": 20, "ivr_session": 40}[k]])
    if f.get("lang"):
        c.language = LANG_BY_CODE.get(f["lang"], f["lang"])[:20]
    if (f.get("priority") or "").isdigit():
        c.priority = int(f["priority"])
    if ev == "queued":
        c.state = "waiting"
        c.queued_at = c.queued_at or _now()
    elif ev == "ai":
        c.state = "ai"
    elif ev == "parked":
        prev = db.get(User, c.agent_id) if c.agent_id else None
        if prev and prev.status == "on_call":
            prev.status = "available"
        c.state, c.agent_id, c.agent_ext, c.answered_at = "parked", None, None, None
        c.queue = f"Parked {f.get('slot', '')}".strip()
    elif ev in ("answered", "dialing"):
        ext = f.get("agent_ext") or _ext_of(f.get("member"))
        u = _user_by_ext(db, ext)
        if c.agent_id and (not u or u.id != c.agent_id):   # transferred: the first person is free again
            prev = db.get(User, c.agent_id)
            if prev and prev.status == "on_call":
                prev.status = "available"
            c.answered_at = None
        c.state = "talking" if ev == "answered" else "dialing"
        c.agent_ext, c.agent_id = ext, (u.id if u else None)
        c.answered_at = c.answered_at or _now()
        if u and u.status in ("available", "wrap_up", "offline"):
            u.status = "on_call"   # set by the phone system, not the agent
    c.updated_at = _now()
    db.flush()
    return c


def call_ended(db: Session, uniqueid: str):
    c = db.get(LiveCall, (uniqueid or "")[:80])
    if not c:
        return
    u = db.get(User, c.agent_id) if c.agent_id else None
    if u and u.status == "on_call" and not db.scalar(select(func.count()).select_from(LiveCall).where(LiveCall.agent_id == u.id, LiveCall.uniqueid != c.uniqueid)):
        u.status = "available"
    db.delete(c)
    db.execute(delete(LiveCall).where(LiveCall.updated_at < _now() - STALE))   # calls whose hang-up never arrived


def sweep(db: Session) -> dict:
    """Live calls whose channel no longer exists in Asterisk (a hang-up report that never came): remove them, free the agent."""
    import os
    import httpx
    url = os.environ.get("CC_ARI_URL", "").rstrip("/")
    if not url:
        return {"removed": 0}
    try:
        r = httpx.get(f"{url}/ari/channels", auth=(os.environ.get("CC_ARI_USER", ""), _sv.secret("pbx/ari-password", "phone")), timeout=5)
        alive = {c["id"] for c in r.json()} | {c.get("linkedid") for c in r.json()}
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return {"removed": 0, "error": "phone system not answering"}
    n = 0
    for c in db.scalars(select(LiveCall).where(LiveCall.updated_at < _now() - timedelta(minutes=2))):
        if c.uniqueid not in alive:
            call_ended(db, c.uniqueid)
            n += 1
    db.flush()
    return {"removed": n}


def _secs(t: datetime | None) -> int | None:
    return int((_now() - t).total_seconds()) if t else None


def _row(db: Session, c: LiveCall, full: bool) -> dict:
    u = db.get(User, c.agent_id) if c.agent_id else None
    cust = db.get(Customer, c.customer_id) if c.customer_id else None
    return {"id": c.uniqueid, "direction": c.direction, "state": c.state, "queue": c.queue, "language": c.language, "intent": c.intent,
            "priority": c.priority, "caller": (c.caller if full else mask_phone(c.caller)) if c.caller else None,
            "customer": ({"id": cust.id, "name": cust.full_name if full else mask_name(cust.full_name), "risk": cust.risk_level,
                          "kyc": cust.kyc_status} if cust else None),
            "agent": ({"id": u.id, "name": u.full_name, "ext": c.agent_ext} if u else ({"ext": c.agent_ext} if c.agent_ext else None)),
            "seconds": _secs(c.started_at), "waiting_seconds": _secs(c.queued_at) if c.state == "waiting" else None,
            "talk_seconds": _secs(c.answered_at) if c.state == "talking" else None}


def screen_pop(db: Session, user: User, uniqueid: str) -> dict | None:
    """Who is calling: for the agent whose phone rings or who took the call. Masked like everywhere else for agents."""
    c = db.get(LiveCall, (uniqueid or "")[:80])
    if not c:
        return None
    mine = c.agent_ext == extension(db, user)
    if not (mine or c.state in ("waiting", "ivr", "ai") or user.role in SUPERVISE):
        return None
    r = _row(db, c, full=False)
    s = v = None
    if c.ivr_session:
        from .models import IvrSession, VoiceSession
        s = db.get(IvrSession, c.ivr_session)
        if s:
            r["verified"] = bool((s.data or {}).get("verified"))
            r["ivr_path"] = [p.get("node") for p in (s.path or [])][-8:]
            v = db.scalar(select(VoiceSession).where(VoiceSession.ivr_session_id == s.id).order_by(VoiceSession.started_at.desc()).limit(1))
    if c.direction == "inbound":
        from . import caller_check
        try:
            r["check"] = caller_check.for_session(db, c.caller, s, v)      # 8.5: green / amber / red before answering
        except Exception:  # noqa: BLE001 - the screen pop must still show
            r["check"] = None
    return r


def board(db: Session) -> dict:
    """The supervisors' live board."""
    calls = list(db.scalars(select(LiveCall).where(LiveCall.updated_at >= _now() - STALE).order_by(LiveCall.priority.desc(), LiveCall.started_at)))
    rows = [_row(db, c, full=False) for c in calls]
    waiting = [r for r in rows if r["state"] == "waiting"]
    by_queue: dict[str, dict] = {}
    for r in waiting:
        q = by_queue.setdefault(r["queue"] or "?", {"queue": r["queue"], "waiting": 0, "longest_seconds": 0})
        q["waiting"] += 1
        q["longest_seconds"] = max(q["longest_seconds"], r["waiting_seconds"] or 0)
    staff = []
    talking = {c.agent_id: c for c in calls if c.agent_id}
    for u in db.scalars(select(User).where(User.active.is_(True), User.role.in_(PHONE_ROLES)).order_by(User.full_name)):
        c = talking.get(u.id)
        staff.append({"id": u.id, "name": u.full_name, "role": u.role, "ext": extension(db, u), "status": u.status, "languages": u.languages or "",
                      "phone": u.phone_type or "browser", "on_call": c.uniqueid if c else None, "talk_seconds": _secs(c.answered_at) if c else None})
    since = datetime.combine(_now().date(), datetime.min.time())
    q = select(Call).where(Call.started_at >= since, Call.direction == "inbound")
    today = list(db.scalars(q))
    answered = [c for c in today if c.handled_by in ("human", "ai_then_human")]
    sl = settings_store.get(db, "telephony").get("service_level_seconds", 30)
    return {"calls": rows, "queues": sorted(by_queue.values(), key=lambda x: -x["longest_seconds"]), "staff": staff,
            "today": {"inbound": len(today), "answered_by_people": len(answered), "by_ai": sum(1 for c in today if c.handled_by == "ai"),
                      "abandoned": sum(1 for c in today if c.handled_by == "abandoned"),
                      "avg_wait_seconds": round(sum(c.wait_s or 0 for c in answered) / len(answered)) if answered else 0,
                      "service_level_pct": round(100 * sum(1 for c in answered if (c.wait_s or 0) <= sl) / len(answered)) if answered else None,
                      "service_level_seconds": sl},
            "counts": {"talking": sum(1 for r in rows if r["state"] == "talking"), "waiting": len(waiting), "in_ivr": sum(1 for r in rows if r["state"] == "ivr"),
                       "with_ai": sum(1 for r in rows if r["state"] == "ai"),
                       "available": sum(1 for s in staff if s["status"] == "available" and s["role"] == "agent"),
                       "on_call": sum(1 for s in staff if s["on_call"])},
            "connected": configured(), "at": int(time.time())}
