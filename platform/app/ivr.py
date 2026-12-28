"""IVR engine.

A flow is a set of nodes. The phone system (Asterisk, through app.fastagi) starts a session when a call
arrives, plays what the engine returns, collects key presses, and sends them back. The engine moves through
the flow, runs self-service actions (transfer status, exchange rates) against Fastpay Connect through the
adapter, and finally returns a transfer instruction (queue, intent, priority) or a hang-up.

Node types
  language   choose the language                       (input)
  menu       options by key                            (input)
  collect    read several digits into a variable       (input)
  verify_dob caller types date of birth DDMMYYYY        (input)
  say        play a prompt
  condition  business_hours | caller_known | verified  -> true / false
  action     latest_transfer_status | transfer_status_by_reference | exchange_rates
  route      hand the call to people or the AI agent   (end)
  hangup     play a prompt and end                     (end)
Prompts are text per language plus a recording file name (fastpay/<lang>/<key>). A missing translation
falls back to English and is flagged, so the prompt list shows exactly what still needs translating and recording.
"""
from __future__ import annotations

import copy
import hashlib
import hmac
import json
import re
import secrets
from datetime import datetime, timedelta

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import settings_store
from .config import get_settings
from .models import Customer, IvrFlow, IvrSession, TransferSnapshot
from .telephony import decide_route, in_business_hours

LANGS = {"English": "en", "Amharic": "am", "Afaan Oromo": "om", "Tigrinya": "ti", "Arabic": "ar", "French": "fr"}
INPUT_TYPES = {"language", "menu", "collect", "verify_dob", "verify"}
END_TYPES = {"route", "hangup"}
TYPES = INPUT_TYPES | END_TYPES | {"say", "condition", "action"}
ACTIONS = {"latest_transfer_status", "transfer_status_by_reference", "exchange_rates"}
CONDITIONS = {"business_hours", "caller_known", "verified", "needs_check"}
FACE_PROMPT = {"in_progress": "status_in_progress", "under_review": "status_under_review", "paid": "status_paid", "unsuccessful": "status_unsuccessful",
               "reversed": "status_reversed", "cancelled": "status_cancelled", "refunded": "status_reversed", "ready_for_collection": "status_paid"}
FACE_OF = {"AUTHORIZED": "in_progress", "COMPLETED": "paid", "REVERSED": "reversed", "FAILED": "unsuccessful", "CANCELLED": "cancelled", "SUSPENDED": "under_review",
           "TIMEOUT": "in_progress", "UNKNOWN": "in_progress"}

EN = {
    "choose_language": "Welcome to FastPay. For English, press 1. For Amharic, press 2. For Afaan Oromo, press 3. For Tigrinya, press 4. For Arabic, press 5. For French, press 6.",
    "welcome": "Thank you for calling FastPay. This call may be recorded to help us serve you.",
    "after_hours": "Our team is available from 8 in the morning to 5 in the evening, Monday to Friday. Our assistant can still help you now.",
    "main_menu": "To check a transfer, press 1. For today's exchange rates, press 2. For help sending money, press 3. To report fraud or a shared code, press 4. For identity documents, press 5. To speak to someone, press 0. To hear this again, press star.",
    "invalid_option": "Sorry, that isn't one of the options.",
    "enter_dob": "To protect your account, please enter your date of birth as eight digits: day, month and year. For example, 1 4 0 3 1 9 9 0.",
    "verify_failed": "Sorry, we couldn't confirm your details.",
    "verify_before_agent": "Before I connect you, we need to confirm it's you.",
    "enter_code": "We have sent a six-digit code by text message to your registered phone number. Please enter it now.",
    "enter_reference": "Please enter the numbers in your transfer reference, then press hash.",
    "reference_invalid": "That reference doesn't look right.",
    "your_latest_transfer": "Here is the status of your most recent transfer.",
    "no_recent_transfer": "We couldn't find a recent transfer on your account.",
    "status_in_progress": "Your transfer is on its way and is being credited to the recipient.",
    "status_under_review": "Your transfer is going through a standard check. You will receive a message when it is complete.",
    "status_paid": "Your transfer has been paid to the recipient.",
    "status_unsuccessful": "Your transfer could not be completed. Please press 0 to speak to someone about the next steps.",
    "status_reversed": "Your transfer was returned. Please press 0 to speak to someone about the next steps.",
    "status_cancelled": "Your transfer was cancelled.",
    "status_not_found": "We couldn't find a transfer with that reference.",
    "status_unavailable": "We can't check transfers right now.",
    "after_status_menu": "To return to the main menu, press 1. To speak to someone, press 0. To end the call, press 9.",
    "rates_intro": "Today's indicative rates from US dollars to Ethiopian birr. The final rate is fixed when you send.",
    "rate_bank": "To a bank account:",
    "rate_telebirr": "To a Telebirr wallet:",
    "rate_cbe_birr": "To a CBE Birr wallet:",
    "birr_per_dollar": "birr per dollar.",
    "rates_unavailable": "Rates are not available right now.",
    "how_to_send": "You can send money in the FastPay app to a bank account or a mobile wallet in Ethiopia. The app shows the fee and the rate before you confirm.",
    "kyc_info": "If we asked you for an identity document, you can upload it in the FastPay app under Profile, Documents. We will check it and message you.",
    "after_info_menu": "To return to the main menu, press 1. To speak to someone, press 0. To end the call, press 9.",
    "fraud_intro": "FastPay will never ask you for a code, PIN or password. We are connecting you to our fraud team now.",
    "connecting": "Please hold while we connect you.",
    "goodbye": "Thank you for calling FastPay. Goodbye.",
}

from .ivr_i18n import TR as _TR  # noqa: E402  (8.4.7: French, Arabic, Amharic drafts)

# 8.5: before a known caller reaches a person, confirm it's them (date of birth or a one-time code by SMS), so the agent
# sees a green light (or a warning) before answering. Fraud reports are never delayed by this.
AGENT_CHECK_NODES = {
    "agent_check": {"type": "condition", "test": "needs_check", "true": "agent_verify_intro", "false": "agent"},
    "agent_verify_intro": {"type": "say", "prompt": "verify_before_agent", "next": "agent_verify"},
    "agent_verify": {"type": "verify", "prompt": "enter_dob", "attempts": 2, "next": "agent", "fail_next": "agent", "fail_prompt": "verify_failed"},
}

DEFAULT_FLOW = {
    "start": "lang",
    "languages": list(LANGS),
    "prompts": {k: {"English": v, **{lang: _TR[lang][k] for lang in _TR if k in _TR[lang]}} for k, v in EN.items()},
    "nodes": {
        "lang": {"type": "language", "prompt": "choose_language", "options": {"1": "English", "2": "Amharic", "3": "Afaan Oromo", "4": "Tigrinya", "5": "Arabic", "6": "French"},
                 "default": "English", "next": "welcome"},
        "welcome": {"type": "say", "prompt": "welcome", "next": "hours"},
        "hours": {"type": "condition", "test": "business_hours", "true": "main", "false": "closed"},
        "closed": {"type": "say", "prompt": "after_hours", "next": "main"},
        "main": {"type": "menu", "prompt": "main_menu", "options": {"1": {"next": "status_start", "intent": "Transaction status"}, "2": {"next": "rates", "intent": "Fees & exchange rate"},
                 "3": {"next": "how_to_send", "intent": "How to send"}, "4": {"next": "fraud", "intent": "Report fraud"}, "5": {"next": "kyc_info", "intent": "KYC / documents"},
                 "0": {"next": "agent_check", "intent": "Agent request"}, "*": {"next": "main"}}, "retries": 2, "fail_next": "agent_check"},
        "status_start": {"type": "condition", "test": "caller_known", "true": "verify", "false": "ref_entry"},
        "verify": {"type": "verify_dob", "prompt": "enter_dob", "attempts": 2, "next": "last_transfer", "fail_next": "ref_entry", "fail_prompt": "verify_failed"},
        "last_transfer": {"type": "action", "action": "latest_transfer_status", "next": "after_status", "error_next": "agent"},
        "ref_entry": {"type": "collect", "prompt": "enter_reference", "var": "ref_digits", "min": 6, "max": 15, "attempts": 2, "invalid_prompt": "reference_invalid",
                      "next": "ref_status", "fail_next": "agent"},
        "ref_status": {"type": "action", "action": "transfer_status_by_reference", "next": "after_status", "error_next": "agent"},
        "after_status": {"type": "menu", "prompt": "after_status_menu", "options": {"1": {"next": "main"}, "0": {"next": "agent_check", "intent": "Transaction status"}, "9": {"next": "goodbye"}},
                         "retries": 1, "fail_next": "goodbye"},
        "rates": {"type": "action", "action": "exchange_rates", "next": "after_info", "error_next": "agent"},
        "how_to_send": {"type": "say", "prompt": "how_to_send", "next": "after_info"},
        "kyc_info": {"type": "say", "prompt": "kyc_info", "next": "after_info"},
        "after_info": {"type": "menu", "prompt": "after_info_menu", "options": {"1": {"next": "main"}, "0": {"next": "agent_check"}, "9": {"next": "goodbye"}}, "retries": 1, "fail_next": "goodbye"},
        "fraud": {"type": "say", "prompt": "fraud_intro", "next": "fraud_route"},
        "fraud_route": {"type": "route", "intent": "Report fraud", "priority": 10},
        **AGENT_CHECK_NODES,
        "agent": {"type": "route", "prompt": "connecting", "intent": "Agent request", "priority": 1},
        "goodbye": {"type": "hangup", "prompt": "goodbye"},
    },
}


class FlowError(Exception):
    pass


# ------------------------------------------------------------------ validation
def validate(flow: dict) -> dict:
    errors, warnings = [], []
    nodes, prompts = flow.get("nodes") or {}, flow.get("prompts") or {}
    if flow.get("start") not in nodes:
        errors.append("The start node doesn't exist")
    for nid, n in nodes.items():
        if not re.fullmatch(r"[a-z0-9_]{1,60}", nid):
            errors.append(f"{nid}: node names use lowercase letters, digits and _ only")
        t = n.get("type")
        if t not in TYPES:
            errors.append(f"{nid}: unknown type {t}")
            continue
        targets = []
        if t in ("say", "collect", "verify_dob", "verify", "action", "language"):
            targets.append(("next", n.get("next")))
        if t in ("menu",):
            for k, o in (n.get("options") or {}).items():
                if not re.fullmatch(r"[0-9*#]", k):
                    errors.append(f"{nid}: option key {k!r} must be one key (0-9, * or #)")
                targets.append((f"option {k}", o["next"] if isinstance(o, dict) else o))
            if not n.get("options"):
                errors.append(f"{nid}: a menu needs at least one option")
            targets.append(("fail_next", n.get("fail_next")))
        if t in ("collect", "verify_dob", "verify"):
            targets.append(("fail_next", n.get("fail_next")))
        if t == "action":
            targets.append(("error_next", n.get("error_next")))
            if n.get("action") not in ACTIONS:
                errors.append(f"{nid}: unknown action {n.get('action')}")
        if t == "condition":
            targets += [("true", n.get("true")), ("false", n.get("false"))]
            if n.get("test") not in CONDITIONS:
                errors.append(f"{nid}: unknown condition {n.get('test')}")
        if t == "language":
            bad = [v for v in (n.get("options") or {}).values() if v not in LANGS]
            if bad:
                errors.append(f"{nid}: unknown language(s) {', '.join(bad)}")
        for label, tgt in targets:
            if not tgt:
                errors.append(f"{nid}: {label} is missing")
            elif tgt not in nodes:
                errors.append(f"{nid}: {label} points to {tgt}, which doesn't exist")
        for pk in ("prompt", "fail_prompt", "invalid_prompt"):
            if n.get(pk) and n[pk] not in prompts:
                errors.append(f"{nid}: prompt {n[pk]} doesn't exist")
        if t in INPUT_TYPES and not n.get("prompt"):
            errors.append(f"{nid}: needs a prompt")
    # loops that never wait for the caller would spin forever
    def auto_next(nid):
        n = nodes.get(nid, {})
        t = n.get("type")
        if t in ("say", "action"):
            return [n.get("next"), n.get("error_next")]
        if t == "condition":
            return [n.get("true"), n.get("false")]
        return []
    for nid in nodes:
        seen, stack = set(), [(nid, 0)]
        while stack:
            cur, depth = stack.pop()
            for nx in auto_next(cur):
                if nx == nid:
                    errors.append(f"{nid}: loops back to itself without waiting for the caller")
                    stack = []
                    break
                if nx and nx not in seen and nx in nodes:
                    seen.add(nx)
                    stack.append((nx, depth + 1))
    # reachability and translations
    reach, stack = set(), [flow.get("start")]
    while stack:
        cur = stack.pop()
        if cur in reach or cur not in nodes:
            continue
        reach.add(cur)
        n = nodes[cur]
        for k in ("next", "fail_next", "error_next", "true", "false"):
            if n.get(k):
                stack.append(n[k])
        for o in (n.get("options") or {}).values() if n.get("type") == "menu" else []:
            stack.append(o["next"] if isinstance(o, dict) else o)
    for nid in nodes:
        if nid not in reach:
            warnings.append(f"{nid}: can't be reached from the start")
    if not any(nodes[n].get("type") == "route" for n in reach if n in nodes):
        warnings.append("No way to reach a person: add a route node")
    langs = flow.get("languages") or list(LANGS)
    missing = sorted({lg for p in prompts.values() for lg in langs if not (p.get(lg) or "").strip()})
    if missing:
        n_missing = sum(1 for p in prompts.values() for lg in langs if not (p.get(lg) or "").strip())
        warnings.append(f"{n_missing} prompt translation(s) missing ({', '.join(missing)}): callers will hear English until they are added")
    return {"ok": not errors, "errors": errors, "warnings": warnings}


# ------------------------------------------------------------------ flows
def published(db: Session) -> IvrFlow:
    f = db.scalar(select(IvrFlow).where(IvrFlow.status == "published").order_by(IvrFlow.version.desc()).limit(1))
    if not f:
        f = IvrFlow(version=1, status="published", definition=copy.deepcopy(DEFAULT_FLOW), edited_by="system", published_by="system",
                    published_at=datetime.utcnow(), change_note="Default flow")
        db.add(f)
        db.flush()
    return f


def save_draft(db: Session, definition: dict, user: str, note: str = "") -> tuple[IvrFlow, dict]:
    v = validate(definition)
    draft = db.scalar(select(IvrFlow).where(IvrFlow.status == "draft").order_by(IvrFlow.version.desc()).limit(1))
    if draft:
        draft.definition, draft.edited_by, draft.edited_at, draft.change_note = definition, user, datetime.utcnow(), note[:300]
    else:
        top = db.scalar(select(IvrFlow).order_by(IvrFlow.version.desc()).limit(1))
        draft = IvrFlow(version=(top.version if top else 0) + 1, status="draft", definition=definition, edited_by=user, change_note=note[:300])
        db.add(draft)
    db.flush()
    return draft, v


def publish(db: Session, flow: IvrFlow, user: str) -> IvrFlow:
    if flow.status != "draft":
        raise FlowError("Only a draft can be published")
    if flow.edited_by == user:
        raise PermissionError("Someone other than the last editor must publish")
    v = validate(flow.definition)
    if not v["ok"]:
        raise FlowError("Fix the errors first: " + "; ".join(v["errors"][:5]))
    for f in db.scalars(select(IvrFlow).where(IvrFlow.status == "published")):
        f.status = "retired"
    flow.status, flow.published_by, flow.published_at = "published", user, datetime.utcnow()
    return flow


# ------------------------------------------------------------------ runtime helpers
def seg(flow: dict, key: str, lang: str, cfg: dict) -> dict:
    p = flow["prompts"].get(key, {})
    text = (p.get(lang) or "").strip()
    missing = not text
    if missing:
        text = p.get("English", key)
    code = LANGS.get(lang if not missing else "English", "en")
    return {"prompt": key, "text": text, "audio": f"{cfg['audio_root']}/{code}/{key}", "missing_translation": missing and lang != "English"}


def _adapter(path: str, timeout: float) -> tuple[int, dict]:
    url = get_settings().adapter_url.rstrip("/") + path
    try:
        r = httpx.get(url, timeout=timeout, headers={"X-User-Scopes": "transactions:read rates:read", "X-Call-Id": "IVR"})
        return r.status_code, (r.json() if r.content else {})
    except (httpx.HTTPError, ValueError):
        return 0, {}


def run_action(db: Session, s: IvrSession, flow: dict, node: dict, cfg: dict) -> tuple[list, bool]:
    """Returns (segments, ok). Callers only ever hear the customer-facing status, never amounts or names."""
    a, L = node["action"], s.language
    if a == "latest_transfer_status":
        if not s.customer_id or (cfg["verify_with_date_of_birth"] and not s.data.get("verified")):
            return [], False
        t = db.scalar(select(TransferSnapshot).where(TransferSnapshot.customer_id == s.customer_id).order_by(TransferSnapshot.created_at.desc()).limit(1))
        if not t:
            return [seg(flow, "no_recent_transfer", L, cfg)], True
        face = FACE_OF.get(t.status, "in_progress")
        if cfg["live_lookup"]:
            code, d = _adapter(f"/v1/transactions/{t.ref}", cfg["lookup_timeout_seconds"])
            if code == 200 and d.get("customerFacingStatus"):
                face = d["customerFacingStatus"]
        s.data["last_ref"] = t.ref
        return [seg(flow, "your_latest_transfer", L, cfg), seg(flow, FACE_PROMPT.get(face, "status_in_progress"), L, cfg)], True
    if a == "transfer_status_by_reference":
        ref = (cfg["reference_prefix"] or "") + s.data.get("ref_digits", "")
        if not re.fullmatch(r"[A-Za-z0-9]{4,30}", ref):
            return [seg(flow, "status_not_found", L, cfg)], True
        code, d = _adapter(f"/v1/transactions/{ref}", cfg["lookup_timeout_seconds"])
        if code == 200 and d.get("customerFacingStatus"):
            s.data["last_ref"] = ref
            return [seg(flow, FACE_PROMPT.get(d["customerFacingStatus"], "status_in_progress"), L, cfg)], True
        if code == 404:
            return [seg(flow, "status_not_found", L, cfg)], True
        return [seg(flow, "status_unavailable", L, cfg)], False
    if a == "exchange_rates":
        code, d = _adapter("/v1/quotes?sendCurrency=USD&receiveCurrency=ETB", cfg["lookup_timeout_seconds"])
        rows = d.get("rates") or []
        if code != 200 or not rows:
            return [seg(flow, "rates_unavailable", L, cfg)], False
        out = [seg(flow, "rates_intro", L, cfg)]
        for r in rows:
            key = {"BANK": "rate_bank", "TELEBIRR": "rate_telebirr", "CBE_BIRR": "rate_cbe_birr"}.get(r.get("providerCode") or r.get("payoutChannel"))
            if key and r.get("exchangeRate") is not None:
                rate = float(r["exchangeRate"])
                out += [seg(flow, key, L, cfg), {"number": round(rate, 2), "text": f"{rate:.2f}"}, seg(flow, "birr_per_dollar", L, cfg)]
        return out, True
    return [], False


def _dob_ok(db: Session, s: IvrSession, d: str) -> bool:
    if len(d) != 8:
        return False
    c = db.get(Customer, s.customer_id) if s.customer_id else None
    if c and c.date_of_birth:
        return hmac.compare_digest(d, c.date_of_birth.strftime("%d%m%Y"))
    if (s.data or {}).get("customer_ref") and s.caller:
        from . import customer_api
        found = customer_api.lookup(db, s.caller) or {}
        dob = str(found.get("date_of_birth") or "")[:10]
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", dob):
            return hmac.compare_digest(d, dob[8:10] + dob[5:7] + dob[0:4])
    return False


def _otp_ok(s: IvrSession, d: str) -> bool:
    o = (s.data or {}).get("otp") or {}
    if not o or datetime.utcnow().timestamp() > o.get("exp", 0) or not d.isdigit():
        return False
    return hmac.compare_digest(o.get("h", ""), hashlib.sha256((s.id + d).encode()).hexdigest())


def _start_verify(db: Session, s: IvrSession) -> None:
    """Choose how to confirm the caller: a one-time code by SMS to the customer's registered number (proves the caller has
    the phone, so a faked caller number fails) when set and possible, else the date of birth."""
    from . import settings_store as _ss
    from . import sms
    cc = _ss.get(db, "caller_check")
    method = "dob"
    if cc.get("verify_before_agent") in ("otp", "otp_or_dob") and not sms.ready(db):
        c = db.get(Customer, s.customer_id) if s.customer_id else None
        to = c.phone if c else None
        if not to and (s.data or {}).get("customer_ref") and s.caller:
            from . import customer_api
            to = (customer_api.lookup(db, s.caller) or {}).get("phone")
        if to:
            n = int(cc.get("otp_digits", 6))
            code = "".join(secrets.choice("0123456789") for _ in range(n))
            text = f"FastPay: your code for the call is {code}. Never share it with anyone. FastPay staff never ask for it outside this call."
            if sms.send(db, to, text, "otp", secret_text=True):
                method = "otp"
                s.data = {**(s.data or {}), "otp": {"h": hashlib.sha256((s.id + code).encode()).hexdigest(),
                                                    "exp": datetime.utcnow().timestamp() + 60 * int(cc.get("otp_minutes", 5))}, "otp_digits": n}
    if method == "dob" and cc.get("verify_before_agent") == "otp":
        method = "dob"          # no SMS possible: the date of birth is the fallback, so the caller still gets through
    s.data = {**(s.data or {}), "verify_method": method}
    _log(s, s.node, None, None, f"verify by {method}")


def upgrade_flow(db: Session) -> bool:
    """8.5: add the check before a person to a published flow that still sends 0 straight to "agent"."""
    f = published(db)
    if not f:
        return False
    d = json.loads(json.dumps(f.definition))
    nodes = d.get("nodes") or {}
    if "agent_check" in nodes or "agent" not in nodes:
        return False
    nodes.update(json.loads(json.dumps(AGENT_CHECK_NODES)))
    for nid in ("main", "after_status", "after_info"):
        n = nodes.get(nid) or {}
        for k, o in (n.get("options") or {}).items():
            if isinstance(o, dict) and o.get("next") == "agent":
                o["next"] = "agent_check"
        if n.get("fail_next") == "agent":
            n["fail_next"] = "agent_check"
    pr = d.setdefault("prompts", {})
    for k in ("verify_before_agent", "enter_code"):
        pr.setdefault(k, {"English": EN[k]})
    f.definition = d
    return True


def _test(db: Session, s: IvrSession, test: str) -> bool:
    if test == "business_hours":
        return in_business_hours(db, datetime.utcnow()) if "force_hours" not in s.data else bool(s.data["force_hours"])
    if test == "caller_known":
        return bool(s.customer_id or (s.data or {}).get("customer_ref"))
    if test == "needs_check":
        from . import settings_store as _ss
        m = _ss.get(db, "caller_check").get("verify_before_agent", "dob")
        return m != "off" and bool(s.customer_id or (s.data or {}).get("customer_ref")) and not (s.data or {}).get("verified")
    if test == "verified":
        return bool(s.data.get("verified"))
    return False


def _log(s: IvrSession, node: str, inp=None, nxt=None, note=None):
    s.path = list(s.path or []) + [{"t": datetime.utcnow().isoformat(timespec="seconds"), "node": node, "input": inp, "next": nxt, **({"note": note} if note else {})}]


# ------------------------------------------------------------------ runtime
def start(db: Session, call_id: str | None, caller: str | None, test: bool = False, force_hours: bool | None = None, flow_id: int | None = None) -> tuple[IvrSession, dict]:
    f = db.get(IvrFlow, flow_id) if flow_id else published(db)
    if not f:
        raise FlowError("No such flow")
    s = IvrSession(id="IVR-" + secrets.token_hex(6), flow_id=f.id, call_external_id=(call_id or "")[:80] or None, caller=(caller or "")[:30] or None,
                   node=f.definition["start"], data={}, path=[], test=test)
    if force_hours is not None:
        s.data = {"force_hours": force_hours}
    if caller:
        digits = re.sub(r"\D", "", caller)
        c = db.scalar(select(Customer).where(Customer.phone.like(f"%{digits[-9:]}"))) if len(digits) >= 9 else None
        s.customer_id = c.id if c else None
        if not c and not test:           # 8.5: FastPay's customer & KYC system (System settings › Integrations)
            from . import customer_api
            try:
                found = customer_api.lookup(db, caller)
            except Exception:  # noqa: BLE001 - a lookup must never stop a call
                found = None
            if found and found.get("id") and not found.get("_multiple"):
                s.data = {**(s.data or {}), "customer_ref": str(found["id"])[:40]}
    db.add(s)
    db.flush()
    return s, advance(db, s, f.definition, [])


def step(db: Session, s: IvrSession, digits: str | None = None, timeout: bool = False, agents_free: int | None = None, queue_length: int | None = None) -> dict:
    if s.status != "active":
        raise FlowError("This IVR session has ended")
    flow = db.get(IvrFlow, s.flow_id).definition
    cfg = settings_store.get(db, "ivr")
    data = dict(s.data or {})
    if agents_free is not None:
        data["agents_free"] = agents_free
    if queue_length is not None:
        data["queue_length"] = queue_length
    s.data = data
    nid = s.node
    n = flow["nodes"][nid]
    t = n["type"]
    L = s.language
    pre: list = []
    d = (digits or "").strip()
    retries = dict(s.data.get("retries", {}))

    def fail(next_on_fail: str, prompt_key: str | None, limit: int):
        retries[nid] = retries.get(nid, 0) + 1
        s.data = {**s.data, "retries": retries}
        if retries[nid] > limit:
            _log(s, nid, d or "timeout", next_on_fail, "too many tries")
            return next_on_fail, ([seg(flow, prompt_key, L, cfg)] if prompt_key else [])
        _log(s, nid, d or "timeout", nid, "retry")
        return nid, ([seg(flow, prompt_key, L, cfg)] if prompt_key else [])

    if t == "language":
        lang = n["options"].get(d[:1]) if d else None
        if not lang:
            lang = n.get("default", "English")
        s.language = lang
        _log(s, nid, d or "timeout", n["next"], f"language {lang}")
        nxt = n["next"]
    elif t == "menu":
        o = (n.get("options") or {}).get(d[:1]) if d else None
        if o is None:
            nxt, pre = fail(n.get("fail_next"), "invalid_option" if d else None, n.get("retries", 2))
        else:
            nxt = o["next"] if isinstance(o, dict) else o
            if isinstance(o, dict) and o.get("intent"):
                s.intent = o["intent"]
            _log(s, nid, d[:1], nxt)
    elif t == "collect":
        ok = d and d.isdigit() and n.get("min", 1) <= len(d) <= n.get("max", 20)
        if ok:
            s.data = {**s.data, n["var"]: d}
            nxt = n["next"]
            _log(s, nid, "*" * len(d), nxt)
        else:
            nxt, pre = fail(n.get("fail_next"), n.get("invalid_prompt"), n.get("attempts", 2) - 1)
    elif t in ("verify_dob", "verify"):
        method = (s.data.get("verify_method") or "dob") if t == "verify" else "dob"
        good = _otp_ok(s, d) if method == "otp" else _dob_ok(db, s, d)
        if good:
            s.data = {**s.data, "verified": True, "verified_by": method, "otp": None}
            nxt = n["next"]
            _log(s, nid, "*" * len(d), nxt, f"verified ({method})")
        else:
            nxt, pre = fail(n.get("fail_next"), n.get("fail_prompt"), n.get("attempts", 2) - 1)
            if nxt != nid:
                s.data = {**s.data, "verify_failed": True, "otp": None}
    else:
        raise FlowError(f"Node {nid} doesn't take input")
    if nxt == nid:
        return _instruction_for_input(s, flow, n, pre, cfg)
    return advance(db, s, flow, pre, nxt)


def advance(db: Session, s: IvrSession, flow: dict, segments: list, nid: str | None = None) -> dict:
    cfg = settings_store.get(db, "ivr")
    nid = nid or s.node
    for _ in range(cfg["max_steps"]):
        n = flow["nodes"][nid]
        t = n["type"]
        if t in INPUT_TYPES:
            s.node = nid
            if t == "verify" and not s.data.get("verify_method"):
                _start_verify(db, s)
            return _instruction_for_input(s, flow, n, segments, cfg)
        if t == "say":
            segments = segments + [seg(flow, n["prompt"], s.language, cfg)]
            _log(s, nid, None, n["next"])
            nid = n["next"]
        elif t == "condition":
            r = _test(db, s, n["test"])
            nxt = n["true"] if r else n["false"]
            _log(s, nid, None, nxt, f"{n['test']}={r}")
            nid = nxt
        elif t == "action":
            out, ok = run_action(db, s, flow, n, cfg)
            segments = segments + out
            nxt = n["next"] if ok else n["error_next"]
            _log(s, nid, None, nxt, f"{n['action']} {'ok' if ok else 'failed'}")
            if not ok:
                s.intent = s.intent or "Transaction status"
            if ok and n["action"] in ("latest_transfer_status", "transfer_status_by_reference", "exchange_rates"):
                s.data = {**s.data, "self_served": True}
            nid = nxt
        elif t == "route":
            if n.get("prompt"):
                segments = segments + [seg(flow, n["prompt"], s.language, cfg)]
            intent = n.get("intent") if n.get("intent") == "Report fraud" else (s.intent or n.get("intent") or "Agent request")
            if n.get("intent") == "Agent request" and s.intent and s.intent != "Agent request":
                intent = s.intent  # keep why they called; asking for a person is the default
            r = decide_route(db, s.language, intent, int(s.data.get("agents_free", 0)), int(s.data.get("queue_length", 0)))
            s.node, s.status, s.ended_at, s.intent = nid, "transferred", datetime.utcnow(), intent
            s.outcome = "to_agent" if r["route"] in ("human", "queue_then_ai") else "callback" if "callback" in r["route"] else "to_ai"
            _log(s, nid, None, None, f"route {r['route']}")
            return {"session": s.id, "action": "transfer", "say": segments, "language": s.language, "language_code": LANGS[s.language], "node": nid,
                    "transfer": {**r, "intent": intent, "priority": n.get("priority", 1), "customer_id": s.customer_id, "verified": bool(s.data.get("verified")),
                                 "last_ref": s.data.get("last_ref")}}
        elif t == "hangup":
            segments = segments + [seg(flow, n["prompt"], s.language, cfg)]
            s.node, s.status, s.ended_at = nid, "ended", datetime.utcnow()
            s.outcome = "self_served" if s.data.get("self_served") or s.intent in ("How to send", "KYC / documents") else "hung_up"
            _log(s, nid, None, None, "hang up")
            return {"session": s.id, "action": "hangup", "say": segments, "language": s.language, "language_code": LANGS[s.language], "node": nid}
    s.status, s.outcome = "transferred", "to_agent"
    return {"session": s.id, "action": "transfer", "say": segments, "language": s.language, "node": nid,
            "transfer": {"route": "human", "queue": f"CS-{s.language.split()[0]}", "intent": "Agent request", "priority": 1, "reason": "IVR step limit reached"}}


def _instruction_for_input(s: IvrSession, flow: dict, n: dict, segments: list, cfg: dict) -> dict:
    t = n["type"]
    collect = {"min": 1, "max": 1, "timeout_seconds": cfg["collect_timeout_seconds"], "terminator": "#", "barge_in": True}
    if t == "collect":
        collect.update(min=n.get("min", 1), max=n.get("max", 20))
    if t == "verify_dob":
        collect.update(min=8, max=8, barge_in=False, mask=True)
    prompt = n["prompt"]
    if t == "verify":
        if s.data.get("verify_method") == "otp":
            prompt = "enter_code"
            collect.update(min=s.data.get("otp_digits", 6), max=s.data.get("otp_digits", 6), barge_in=False, mask=True, timeout_seconds=max(cfg["collect_timeout_seconds"], 20))
        else:
            collect.update(min=8, max=8, barge_in=False, mask=True)
    return {"session": s.id, "action": "collect", "say": segments + [seg(flow, prompt, s.language, cfg)], "collect": collect, "language": s.language,
            "language_code": LANGS.get(s.language, "en"), "node": s.node}


def end_abandoned(db: Session, s: IvrSession):
    if s.status == "active":
        s.status, s.outcome, s.ended_at = "ended", "abandoned", datetime.utcnow()
        _log(s, s.node, None, None, "caller hung up")


def prompt_sheet(flow: dict) -> list[dict]:
    """One row per prompt and language, for translators and the recording studio."""
    used = {n.get(k) for n in flow["nodes"].values() for k in ("prompt", "fail_prompt", "invalid_prompt") if n.get(k)}
    used |= set(FACE_PROMPT.values()) | {"your_latest_transfer", "no_recent_transfer", "status_not_found", "status_unavailable", "rates_intro", "rate_bank",
                                         "rate_telebirr", "rate_cbe_birr", "birr_per_dollar", "rates_unavailable", "invalid_option"}
    rows = []
    for key, texts in sorted(flow["prompts"].items()):
        for lang, code in LANGS.items():
            if lang not in (flow.get("languages") or LANGS):
                continue
            txt = texts.get(lang) or (_TR.get(lang) or {}).get(key, "")
            rows.append({"key": key, "language": lang, "file": f"fastpay/{code}/{key}.wav", "text": txt, "english": texts.get("English", ""),
                         "status": "ok" if txt.strip() else "needs translation", "used": key in used})
    return rows


def voice_texts(flow: dict) -> dict[str, dict[str, str]]:
    """8.4.7: text of every prompt, per language code, for the phone server to make voice files (espeak-ng) where a voice
    exists. Studio recordings placed in the same files are never overwritten (make-prompts.sh keeps files it didn't make)."""
    out: dict[str, dict[str, str]] = {}
    for key, texts in flow["prompts"].items():
        for lang, code in LANGS.items():
            t = (texts.get(lang) or (_TR.get(lang) or {}).get(key) or "").strip()
            if t:
                out.setdefault(code, {})[key] = t
    return out
