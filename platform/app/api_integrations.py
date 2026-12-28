"""System settings › Integrations (8.5): every outside connection on one page, each with a Test button.

Also the caller-check and call-back settings, and the call-back list agents work from the Workspace.
"""
from __future__ import annotations

import re
import time

import httpx
from fastapi import APIRouter, Body, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from . import callbacks, integrations, mailer, settings_store, trunks
from .config import get_settings
from .db import get_db
from .models import User
from .security import audit, require

router = APIRouter(prefix="/api")

LINKED = [  # connections that keep their own page
    ("sip", "Phone carriers (SIP)", "/pbx#trunks"),
    ("email", "Email (SMTP)", "/settings#email"),
    ("channels", "WhatsApp and Telegram", "/settings#channels"),
]


def _ip(r: Request) -> str:
    return (r.client.host if r.client else "")[:45]


def _linked(db: Session) -> list[dict]:
    tl = trunks.stored(db)
    em = mailer.cfg(db)
    ch = settings_store.get(db, "channels")
    on = [k for k in ("whatsapp", "telegram") if (ch.get(k) or {}).get("enabled")]
    state = {"sip": ("good" if tl else "bad", f"{len(tl)} carrier(s)" if tl else "No carrier yet"),
             "email": ("good" if em["enabled"] and em["host"] else "warn", f"On via {em['host']}" if em["enabled"] and em["host"] else "Not set up"),
             "channels": ("good" if on else "off", ", ".join(x.title() for x in on) + " on" if on else "Off")}
    return [{"key": k, "name": n, "href": h, "state": state[k][0], "text": state[k][1]} for k, n, h in LINKED]


def status(db: Session) -> dict:
    """One line per integration: off / not set up / ready, for the page and the admin control centre."""
    from . import sms
    c = integrations.public(db)
    fp, cu, s, a, sp = (c.get(k, {}) for k in ("fastpay_connect", "customer_api", "sms", "ai", "speech"))
    out = {
        "fastpay_connect": ("good", "Set up") if fp.get("base_url") and fp["secrets"].get("client_secret") else ("warn", "Address or secret missing"),
        "customer_api": (("good", "On") if cu.get("base_url") else ("bad", "On but no address")) if cu.get("enabled")
                        else ("warn", "Off: using this system's records"),
        "sms": ("off", "Off") if s.get("provider") == "off" else (("bad", sms.ready(db)) if sms.ready(db) else ("good", integrations.SMS_PROVIDERS[s["provider"]])),
        "ai": ("warn", "Test stand-in (not AI)") if a.get("provider") != "anthropic" else (("good", a.get("model")) if a["secrets"].get("api_key") else ("bad", "AI key missing")),
        "speech": ("good", "Azure Speech") if sp["secrets"].get("azure_key") and sp.get("azure_region") else
                  (("good", "Speech bridge") if sp.get("http_url") else ("warn", "Recorded prompts only")),
    }
    return {k: {"state": v[0], "text": v[1]} for k, v in out.items()}


@router.get("/integrations")
def get_all(user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    return {"sections": integrations.public(db), "status": status(db), "linked": _linked(db),
            "sms_providers": integrations.SMS_PROVIDERS, "auth_types": integrations.AUTH_TYPES, "fields": integrations.DEFAULTS_FIELDS,
            "caller_check": settings_store.get(db, "caller_check"), "callbacks": settings_store.get(db, "callbacks"),
            "adapter_file": str(integrations.adapter_file())}


@router.post("/integrations/{section}")
def save(section: str, request: Request, value: dict = Body(..., embed=True), user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    if section in ("caller_check", "callbacks"):
        new = _check_policy(section, value, settings_store.get(db, section))
        settings_store.put(db, section, new, user.username)
        audit(db, user, "setting_changed", section, "; ".join(f"{k}={v!r}" for k, v in new.items())[:900], _ip(request))
        db.commit()
        return {"value": settings_store.get(db, section)}
    old = integrations.public(db).get(section) or {}
    try:
        out = integrations.save(db, section, value, user.username)
    except integrations.Invalid as e:
        raise HTTPException(422, str(e))
    changed = [k for k, v in out.items() if k != "secrets" and old.get(k) != v]
    secrets = [k for k in integrations.SECRET_FIELDS[section] if (value.get("secrets") or {}).get(k) or k in (value.get("clear") or [])]
    audit(db, user, "integration_changed", section, (f"changed: {', '.join(changed) or 'nothing'}" + (f"; secrets replaced or cleared: {', '.join(secrets)}" if secrets else ""))[:900], _ip(request))
    if section == "customer_api":
        from . import customer_api
        customer_api.clear_cache()
    db.commit()
    return {"value": out, "status": status(db)[section]}


def _check_policy(section: str, v: dict, old: dict) -> dict:
    base = settings_store.DEFAULTS[section]
    new = {}
    for k, x in v.items():
        if k not in base:
            raise HTTPException(422, f"Unknown field {k}")
        if isinstance(base[k], bool):
            new[k] = bool(x)
        elif isinstance(base[k], int):
            try:
                n = int(x)
            except (TypeError, ValueError):
                raise HTTPException(422, f"{k}: a whole number")
            if not 0 <= n <= 100000:
                raise HTTPException(422, f"{k}: 0-100000")
            new[k] = n
        elif isinstance(base[k], list):
            if not isinstance(x, list):
                raise HTTPException(422, f"{k}: a list")
            new[k] = [str(i)[:40] for i in x][:20]
        else:
            new[k] = str(x)[:40]
    if section == "caller_check":
        if new.get("verify_before_agent", old.get("verify_before_agent")) not in ("off", "dob", "otp", "otp_or_dob"):
            raise HTTPException(422, "Check before the agent: off, dob, otp or otp_or_dob")
        if not 4 <= new.get("otp_digits", 6) <= 8:
            raise HTTPException(422, "Code length: 4-8 digits")
        if not 1 <= new.get("otp_minutes", 5) <= 15:
            raise HTTPException(422, "Code valid for: 1-15 minutes")
        from .caller_check import ALERT
        bad = [x for x in new.get("red_on", []) if x not in ALERT]
        if bad:
            raise HTTPException(422, "Unknown red reason: " + ", ".join(bad))
    if section == "callbacks":
        if not 1 <= new.get("max_attempts", 3) <= 10:
            raise HTTPException(422, "Attempts: 1-10")
        if not 1 <= new.get("due_minutes", 15) <= 1440:
            raise HTTPException(422, "Call back within: 1-1440 minutes")
    return new


@router.post("/integrations/{section}/test")
def test(section: str, request: Request, body: dict = Body(default={}), user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    """Try the saved settings for real and say plainly what happened. Nothing personal is shown or logged."""
    t0 = time.monotonic()
    ok, text, pre = False, "", None
    try:
        if section == "fastpay_connect":
            r = httpx.get(get_settings().adapter_url.rstrip("/") + "/v1/health", timeout=6)
            j = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
            ok = r.status_code == 200
            text = f"Adapter answered {r.status_code}" + (f": {j.get('status') or j.get('mode') or ''}" if j else "")
        elif section == "customer_api":
            from . import customer_api
            phone = re.sub(r"[^\d+]", "", str(body.get("phone") or ""))[:16]
            if len(re.sub(r"\D", "", phone)) < 9:
                raise HTTPException(422, "Enter a test phone number (a test customer, not a real one)")
            customer_api.clear_cache()
            res = customer_api.lookup(db, phone, use_cache=False)
            if res is None:
                ok, text = True, "Connected: no customer with this number"
            elif res.get("_error"):
                text = "Not connected: " + str(res["_error"])[:200]
                pre = res.get("problem")
            elif res.get("note"):
                text = "Not connected: " + res["note"][:240]
            elif res.get("_multiple"):
                ok, text = True, f"Connected: {res['_multiple']} customers share this number"
            else:
                got = [k for k in ("title", "first_name", "kyc_status", "account_status", "risk_level", "sanctions_status") if res.get(k)]
                ok = True
                text = f"Connected ({res.get('source', '')}): found a customer. Fields received: {', '.join(got) or 'none'}" + \
                       ("" if "kyc_status" in got else ". KYC status missing: check the field mapping")
        elif section == "sms":
            from . import sms
            to = re.sub(r"[^\d+]", "", str(body.get("to") or ""))[:16]
            err = sms.ready(db)
            if err:
                text = err
            elif len(re.sub(r"\D", "", to)) < 9:
                raise HTTPException(422, "Enter the phone number to send the test to")
            else:
                ok = sms.send(db, to, "Fast Blue CC: test message. Text messages are working.", "test")
                text = f"Sent to {sms.mask(to)}" if ok else "Not sent: see the message log below"
                if not ok:
                    from sqlalchemy import select
                    from .models import SmsMessage
                    last = db.scalar(select(SmsMessage).order_by(SmsMessage.id.desc()).limit(1))
                    text = "Not sent: " + ((last.error or "") if last else "")[:200]
        elif section == "ai":
            from .ai import AiError, provider
            p, cfg = provider(db)
            if p.name != "anthropic":
                text = "The AI is set to the test stand-in, which is not AI. Choose Claude and add a key."
            else:
                try:
                    out, i, o = p.complete("Reply with the single word: ready", "{}", 10)
                    ok, text = True, f"{cfg['model']} answered ({i + o} tokens)"
                except AiError as e:
                    text = str(e)[:200]
        elif section == "speech":
            from . import speech
            c = settings_store.get(db, "speech")
            key = speech._key(db, "azure_key")
            if key and c.get("azure_region"):
                r = httpx.post(f"https://{c['azure_region']}.api.cognitive.microsoft.com/sts/v1.0/issueToken",
                               headers={"Ocp-Apim-Subscription-Key": key}, timeout=8)
                ok = r.status_code == 200
                text = "Azure Speech accepted the key" if ok else f"Azure Speech answered {r.status_code}: check the key and region"
            elif c.get("http_url"):
                r = httpx.get(c["http_url"].rstrip("/") + "/health", headers=speech._bearer(db), timeout=6)
                ok, text = r.status_code == 200, f"Speech bridge answered {r.status_code}"
            else:
                text = "No speech service set up: callers hear recorded prompts only"
        else:
            raise HTTPException(404, "No such integration")
    except HTTPException:
        raise
    except httpx.HTTPError as e:
        text = f"Could not connect: {type(e).__name__}"
        neterr = e
    else:
        neterr = None
    # 8.6.1: a failed test says what it means, the likely causes and what to do next
    from . import problems
    prob = None
    if not ok and text:
        sysname = {"fastpay_connect": "fastpay_connect", "customer_api": "customer_api", "sms": "sms", "ai": "ai", "speech": "speech"}[section]
        if section == "sms" and "switched off" in text.lower() or "isn't set up" in text.lower() or "no speech service" in text.lower() or "test stand-in" in text.lower():
            prob = None
        else:
            code = problems.http_code(sysname, problems.status_of(Exception(text)), text, neterr)
            prob = pre or problems.explain(code, text)
    elif ok:
        problems.resolve_any(db, [c for c, v in problems.C.items() if v[0] == section], by=user.full_name or user.username)
    audit(db, user, "integration_tested", section, ("ok" if ok else "failed") + ": " + text[:300], _ip(request))
    db.commit()
    return {"ok": ok, "text": text, "ms": int((time.monotonic() - t0) * 1000), "problem": prob}


@router.get("/integrations/sms/log")
def sms_log(user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    from sqlalchemy import select
    from .models import SmsMessage
    return [{"at": m.created_at.isoformat(timespec="seconds"), "to": m.to_masked, "purpose": m.purpose, "provider": m.provider,
             "status": m.status, "error": (m.error or "")[:160]} for m in db.scalars(select(SmsMessage).order_by(SmsMessage.id.desc()).limit(30))]


# ------------------------------------------------------------------ call-backs (Workspace)
@router.get("/callbacks")
def cb_list(user: User = Depends(require("agent", "supervisor", "manager", "admin")), db: Session = Depends(get_db)):
    return {"items": callbacks.due(db, user), "counts": callbacks.counts(db)}


@router.post("/callbacks/{cb_id}/claim")
def cb_claim(cb_id: int, request: Request, user: User = Depends(require("agent", "supervisor", "manager", "admin")), db: Session = Depends(get_db)):
    try:
        cb = callbacks.claim(db, cb_id, user)
    except LookupError as e:
        raise HTTPException(409, str(e))
    audit(db, user, "callback_claimed", str(cb_id), None, _ip(request))
    db.commit()
    return {"id": cb.id, "phone": cb.phone, "attempts": cb.attempts}


@router.post("/callbacks/{cb_id}/finish")
def cb_finish(cb_id: int, request: Request, result: str = Body(..., embed=True), note: str = Body("", embed=True),
              user: User = Depends(require("agent", "supervisor", "manager", "admin")), db: Session = Depends(get_db)):
    try:
        cb = callbacks.finish(db, cb_id, user, result, note)
    except (LookupError, ValueError) as e:
        raise HTTPException(422, str(e))
    audit(db, user, "callback_" + result, str(cb_id), None, _ip(request))
    db.commit()
    return {"id": cb.id, "status": cb.status}
