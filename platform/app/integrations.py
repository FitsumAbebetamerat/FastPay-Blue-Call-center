"""Integrations (8.5): every outside connection of FastCC, set up from System settings › Integrations.

  fastpay_connect  Fastpay Connect payout API (transfer status, rates, payout channels), through the adapter service
  customer_api     FastPay customer & KYC system: who is calling, KYC status, account status, screening (caller check)
  sms              Text messages: waiting-line notices, call-back notices, one-time codes (Africa's Talking, Twilio,
                   Infobip, or any HTTP gateway)
  ai               The AI model (Claude) for the voice agent, agent assist, summaries and knowledge answers
  speech           Speech-to-text and text-to-speech (Azure Speech, or a bridge to a local provider)

Phone carriers (SIP), email (SMTP), WhatsApp and Telegram keep their own pages; the Integrations page links to them and
shows whether each is working.

Secrets (client secrets, API keys, tokens, signing keys, client certificates) are sealed with the installation's phone
secret before they are stored, are never sent back to a browser (only "set" or "not set"), and every change is in the
audit log. A secret left empty on save keeps the stored one. Values from app.env (the 8.4 way) still work as a fallback.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

from sqlalchemy.orm import Session

from . import settings_store

SECRET_FIELDS = {
    "fastpay_connect": ("client_secret",),
    "customer_api": ("client_secret", "api_key", "hmac_secret", "mtls_cert", "mtls_key"),
    "sms": ("api_key",),
    "ai": ("api_key",),
    "speech": ("azure_key", "http_token"),
}
ENV_FALLBACK = {("fastpay_connect", "client_secret"): "FASTPAY_CLIENT_SECRET", ("ai", "api_key"): "CC_ANTHROPIC_API_KEY",
                ("speech", "azure_key"): "CC_AZURE_SPEECH_KEY", ("speech", "http_token"): "CC_SPEECH_HTTP_TOKEN",
                ("customer_api", "api_key"): "CC_CUSTOMER_API_KEY", ("sms", "api_key"): "CC_SMS_API_KEY"}
FALLBACK_NAME = {("fastpay_connect", "client_secret"): "fastpay-connect/client-secret", ("ai", "api_key"): "ai/anthropic-api-key",
                 ("speech", "azure_key"): "speech/azure-key", ("speech", "http_token"): "speech/http-token",
                 ("customer_api", "api_key"): "customer-api/api-key", ("sms", "api_key"): "sms/api-key"}   # catalog names of ENV_FALLBACK
SMS_PROVIDERS = {"off": "Off", "africastalking": "Africa's Talking", "twilio": "Twilio", "infobip": "Infobip", "http": "Other gateway (HTTP JSON)"}
AUTH_TYPES = {"oauth2": "OAuth 2.0 client credentials", "api_key": "API key in a header", "none": "None (private network and mutual TLS only)"}
URL_RE = re.compile(r"^https://[A-Za-z0-9.-]+(:\d{2,5})?(/[^\s]*)?$")
LOCAL_RE = re.compile(r"^http://(127\.0\.0\.1|localhost)(:\d{2,5})?(/[^\s]*)?$")


class Invalid(ValueError):
    pass


def _seal(v: str) -> str:
    from .trunks import seal
    return "sealed:" + seal(v)


def _unseal(v: str) -> str:
    from .trunks import unseal
    return unseal(v[7:]) if isinstance(v, str) and v.startswith("sealed:") else (v or "")


def cfg(db: Session) -> dict:
    c = settings_store.get(db, "integrations")
    fp = c.get("fastpay_connect") or {}
    # Until Fastpay Connect is saved on the Integrations page, the 8.4 values in app.env are what the adapter uses
    fp["base_url"] = fp.get("base_url") or os.environ.get("FASTPAY_BASE_URL") or "https://gateway.fastpayet.com/b2b-test"
    fp["environment"] = fp.get("environment") or os.environ.get("FASTPAY_ENVIRONMENT") or "sandbox"
    fp["client_id"] = fp.get("client_id") or os.environ.get("FASTPAY_CLIENT_ID", "")
    c["fastpay_connect"] = fp
    return c


def secret(db: Session, section: str, field: str) -> str:
    """The plain value of a secret, for the code that calls the outside system (never for a page)."""
    from . import secrets_service as _sv          # 9.3: saved value first, then the app.env fallback, both through the service
    v = (cfg(db).get(section) or {}).get(field) or ""
    try:
        v = _sv.unseal(f"integrations/{section.replace('_', '-')}/{field.replace('_', '-')}", v, _unseal, f"integration {section}")
    except ValueError:
        v = ""
    fb = FALLBACK_NAME.get((section, field))
    return v or (_sv.secret(fb, f"integration {section}") if fb else "")


def public(db: Session) -> dict:
    """What the Integrations page sees: every setting, secrets only as set / not set."""
    c = cfg(db)
    out = {}
    for sec, vals in c.items():
        if not isinstance(vals, dict):
            continue
        v = {k: x for k, x in vals.items() if k not in SECRET_FIELDS.get(sec, ())}
        v["secrets"] = {f: bool(secret(db, sec, f)) for f in SECRET_FIELDS.get(sec, ())}
        out[sec] = v
    return out


def _url(v: str, what: str, local_ok: bool = False) -> str:
    v = (v or "").strip().rstrip("/")
    if v and not (URL_RE.match(v) or (local_ok and LOCAL_RE.match(v))):
        raise Invalid(f"{what}: an https:// address" + (" (or http://127.0.0.1 for a service on this server)" if local_ok else ""))
    return v


def check(section: str, v: dict, old: dict) -> dict:
    """Validate one section; returns the new stored value (secrets sealed, unchanged secrets kept)."""
    new = {**old}
    secrets_in = v.pop("secrets", None) or {}
    clear = set(v.pop("clear", None) or [])
    for k, x in v.items():
        if k in SECRET_FIELDS.get(section, ()):
            continue
        new[k] = x
    for f in SECRET_FIELDS.get(section, ()):
        val = (secrets_in.get(f) if isinstance(secrets_in, dict) else None) or v.get(f) or ""
        if f in clear:
            new[f] = ""
        elif isinstance(val, str) and val.strip():
            val = val.strip()
            if f in ("mtls_cert",) and "BEGIN CERTIFICATE" not in val:
                raise Invalid("Client certificate: paste the PEM text (-----BEGIN CERTIFICATE-----)")
            if f in ("mtls_key",) and "PRIVATE KEY" not in val:
                raise Invalid("Client certificate key: paste the PEM text (-----BEGIN … PRIVATE KEY-----)")
            if len(val) > 20000:
                raise Invalid(f"{f}: too long")
            new[f] = _seal(val)
    if section == "fastpay_connect":
        new["base_url"] = _url(new.get("base_url", ""), "Fastpay Connect address", local_ok=True)
        if new.get("environment") not in ("sandbox", "production"):
            raise Invalid("Fastpay Connect environment: sandbox or production")
        new["timeout_seconds"] = _num(new.get("timeout_seconds", 8), 1, 30, "Timeout")
    elif section == "customer_api":
        new["enabled"] = bool(new.get("enabled"))
        new["base_url"] = _url(new.get("base_url", ""), "Customer & KYC API address", local_ok=True)
        new["token_url"] = _url(new.get("token_url", ""), "Token address", local_ok=True)
        if new.get("auth") not in AUTH_TYPES:
            raise Invalid("Sign-in: " + ", ".join(AUTH_TYPES))
        if new["enabled"] and not new["base_url"]:
            raise Invalid("Customer & KYC API: the address is needed to switch it on")
        for p in ("lookup_path", "customer_path", "wallet_path", "transactions_path", "reference_path"):
            if new.get(p) and not re.fullmatch(r"/[A-Za-z0-9_./{}?=&-]{0,200}", new[p]):
                raise Invalid(f"{p}: a path such as /v1/customers?phone={{phone}}")
        for p, ph in (("wallet_path", "{id}"), ("transactions_path", "{id}"), ("reference_path", "{ref}")):   # 8.9
            if new.get(p) and ph not in new[p]:
                raise Invalid(f"{p} must contain {ph}")
        if "{phone}" not in (new.get("lookup_path") or "{phone}"):
            raise Invalid("Lookup path must contain {phone}")
        if not re.fullmatch(r"[A-Za-z0-9-]{1,40}", new.get("api_key_header") or "X-API-Key"):
            raise Invalid("API key header: letters, digits and dashes")
        new["timeout_seconds"] = _num(new.get("timeout_seconds", 4), 1, 15, "Timeout")
        new["cache_seconds"] = _num(new.get("cache_seconds", 60), 0, 900, "Cache")
        if not isinstance(new.get("fields"), dict):
            raise Invalid("Field mapping must be a list of name: path")
        new["fields"] = {k: str(x)[:80] for k, x in new["fields"].items() if k in DEFAULTS_FIELDS}
        if new.get("ca_pem") and "BEGIN CERTIFICATE" not in new["ca_pem"]:
            raise Invalid("Trusted CA: paste the PEM text, or leave it empty to use the public CAs")
        new["fallback_local"] = bool(new.get("fallback_local", True))
    elif section == "sms":
        if new.get("provider") not in SMS_PROVIDERS:
            raise Invalid("SMS provider: " + ", ".join(SMS_PROVIDERS))
        if not re.fullmatch(r"[A-Za-z0-9 +]{0,16}", new.get("sender") or ""):
            raise Invalid("Sender: up to 11 letters or a phone number")
        if new["provider"] == "http":
            new["http_url"] = _url(new.get("http_url", ""), "Gateway address", local_ok=True)
        if new["provider"] == "infobip":
            new["base_url"] = _url(new.get("base_url", ""), "Infobip address (e.g. https://xxxx.api.infobip.com)")
        new["account"] = re.sub(r"[^\w.@-]", "", str(new.get("account") or ""))[:80]
        for k in ("queue_notice", "callback_notice", "otp"):
            new.setdefault("send", {})
        new["send"] = {k: bool((new.get("send") or {}).get(k, True)) for k in ("queue_notice", "callback_notice", "otp")}
    elif section == "speech":
        if new.get("azure_region") and not re.fullmatch(r"[a-z0-9]{2,30}", new["azure_region"]):
            raise Invalid("Azure region, e.g. westeurope or southafricanorth")
        new["http_url"] = _url(new.get("http_url", ""), "Speech bridge address", local_ok=True)
    elif section == "ai":
        if new.get("provider") not in ("test", "anthropic"):
            raise Invalid("AI provider: test (not AI) or anthropic")
        if not re.fullmatch(r"[a-z0-9.-]{3,60}", new.get("model") or ""):
            raise Invalid("Model name, e.g. claude-sonnet-5-5")
        new["send_personal_data"] = bool(new.get("send_personal_data"))
    return new


def _num(v, lo, hi, what):
    try:
        n = float(v)
    except (TypeError, ValueError):
        raise Invalid(f"{what}: a number")
    if not lo <= n <= hi:
        raise Invalid(f"{what}: {lo}-{hi}")
    return int(n) if n == int(n) else n


DEFAULTS_FIELDS = {"id": "id", "title": "title", "first_name": "firstName", "last_name": "lastName", "full_name": "fullName",
                   "date_of_birth": "dateOfBirth", "phone": "phone", "language": "preferredLanguage", "kyc_status": "kyc.status",
                   "kyc_expiry": "kyc.expiryDate", "account_status": "accountStatus", "risk_level": "risk.level",
                   "sanctions_status": "screening.sanctions", "pep_status": "screening.pep", "segment": "segment"}


def save(db: Session, section: str, value: dict, user: str) -> dict:
    """Store one section (and the parts other modules read: AI and speech settings, the adapter's file)."""
    if section not in SECRET_FIELDS:
        raise Invalid("No such integration")
    c = cfg(db)
    new = check(section, dict(value), dict(c.get(section) or {}))
    settings_store.put(db, "integrations", {section: new}, user)
    if section == "ai":
        settings_store.put(db, "ai", {k: new[k] for k in ("provider", "model", "send_personal_data") if k in new}, user)
    if section == "speech":
        settings_store.put(db, "speech", {k: new.get(k, "") for k in ("azure_region", "http_url")}, user)
    if section == "fastpay_connect":
        write_adapter_file(db)
    return public(db)[section]


def adapter_file() -> Path:
    return Path(os.environ.get("CC_INTEGRATIONS_DIR", "/var/lib/fastpay-blue/integrations")) / "fastpay-connect.json"


def write_adapter_file(db: Session) -> bool:
    """The adapter service reads Fastpay Connect's address and keys from this file (readable by the service user only)
    and picks up changes within seconds, so no restart and no app.env editing is needed."""
    f = cfg(db).get("fastpay_connect") or {}
    data = {"base_url": f.get("base_url"), "environment": f.get("environment"), "client_id": f.get("client_id"),
            "client_secret": secret(db, "fastpay_connect", "client_secret"), "scope": f.get("scope"), "timeout_seconds": f.get("timeout_seconds")}
    p = adapter_file()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(p.parent, 0o700)
        tmp = p.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump({k: v for k, v in data.items() if v not in (None, "")}, fh)
        os.replace(tmp, p)
        return True
    except OSError:
        return False
