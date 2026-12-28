"""Text messages (8.5): waiting-line notices, call-back notices and one-time codes.

Providers: Africa's Talking, Twilio, Infobip, or any HTTP gateway that takes {"to", "from", "text"} with a bearer key.
Set up on System settings › Integrations › SMS. Numbers are logged masked; a one-time code's text is never logged.
"""
from __future__ import annotations

import re

import httpx
from sqlalchemy.orm import Session

from . import integrations, problems
from .models import SmsMessage

SMS_CODES = ("SMS-AUTH", "SMS-BALANCE", "SMS-FAILED")

E164 = re.compile(r"^\+[1-9][0-9]{7,14}$")


class SmsError(Exception):
    pass


def mask(n: str) -> str:
    d = re.sub(r"\D", "", n or "")
    return ("+" + d[:3] + "…" + d[-3:]) if len(d) > 6 else "…"


def ready(db: Session) -> str | None:
    c = integrations.cfg(db).get("sms") or {}
    p = c.get("provider", "off")
    if p == "off":
        return "SMS is switched off (System settings › Integrations › SMS)"
    if not integrations.secret(db, "sms", "api_key"):
        return "SMS: the API key isn't set"
    if p in ("africastalking", "twilio") and not c.get("account"):
        return "SMS: the account (username or SID) isn't set"
    if p == "http" and not c.get("http_url"):
        return "SMS: the gateway address isn't set"
    if p == "infobip" and not c.get("base_url"):
        return "SMS: the Infobip address isn't set"
    return None


def _send(c: dict, key: str, to: str, text: str) -> str:
    p, sender = c["provider"], c.get("sender") or "FastPay"
    with httpx.Client(timeout=8) as h:
        if p == "africastalking":
            host = "api.sandbox.africastalking.com" if c.get("account") == "sandbox" else "api.africastalking.com"
            r = h.post(f"https://{host}/version1/messaging", headers={"apiKey": key, "Accept": "application/json"},
                       data={"username": c["account"], "to": to, "message": text, **({"from": sender} if sender else {})})
            if r.status_code >= 300:
                raise SmsError(f"Africa's Talking answered {r.status_code}")
            rec = ((r.json().get("SMSMessageData") or {}).get("Recipients") or [{}])[0]
            if rec.get("status") not in ("Success", None):
                raise SmsError(f"Africa's Talking: {rec.get('status')}")
            return rec.get("messageId", "")
        if p == "twilio":
            r = h.post(f"https://api.twilio.com/2010-04-01/Accounts/{c['account']}/Messages.json", auth=(c["account"], key),
                       data={"To": to, "From": sender, "Body": text})
            if r.status_code >= 300:
                raise SmsError(f"Twilio answered {r.status_code}: {(r.json() or {}).get('message', '')[:120]}")
            return r.json().get("sid", "")
        if p == "infobip":
            r = h.post(c["base_url"].rstrip("/") + "/sms/2/text/advanced", headers={"Authorization": f"App {key}"},
                       json={"messages": [{"destinations": [{"to": to.lstrip("+")}], "from": sender, "text": text}]})
            if r.status_code >= 300:
                raise SmsError(f"Infobip answered {r.status_code}")
            return ((r.json().get("messages") or [{}])[0]).get("messageId", "")
        if p == "http":
            r = h.post(c["http_url"], headers={"Authorization": f"Bearer {key}"}, json={"to": to, "from": sender, "text": text})
            if r.status_code >= 300:
                raise SmsError(f"The SMS gateway answered {r.status_code}")
            try:
                return str((r.json() or {}).get("id", ""))[:80]
            except ValueError:
                return ""
    raise SmsError("SMS is switched off")


def send(db: Session, to: str, text: str, purpose: str, secret_text: bool = False) -> bool:
    """Send one message. Never raises: a failed message is logged and False is returned (calls must not wait on SMS)."""
    to = re.sub(r"[^\d+]", "", to or "")
    if not to.startswith("+") and len(to) >= 9:
        to = "+" + to
    c = integrations.cfg(db).get("sms") or {}
    log = SmsMessage(to_masked=mask(to), purpose=purpose, provider=c.get("provider", "off"), status="off")
    db.add(log)
    why = ready(db)
    if why:
        log.error = why[:200]
        return False
    if not E164.match(to):
        log.status, log.error = "failed", "not a valid international number"
        return False
    try:
        log.provider_id = _send(c, integrations.secret(db, "sms", "api_key"), to, text[:459])[:80]
        log.status = "sent"
        problems.resolve_any(db, SMS_CODES)
        return True
    except (SmsError, httpx.HTTPError, ValueError, KeyError) as e:
        raw = str(e) if not secret_text else type(e).__name__
        code = problems.http_code("sms", problems.status_of(e), str(e))
        if code != "SMS-NUMBER":                       # one bad number is not a system problem
            problems.record(db, code, f"{c.get('provider')}: {raw[:300]}")
        log.status, log.error = "failed", f"{problems.C[code][2]}: {raw}"[:200]
        return False
