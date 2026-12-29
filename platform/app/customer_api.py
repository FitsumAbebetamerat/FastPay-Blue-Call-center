"""FastPay customer & KYC system connector (8.5): who is calling, from the caller's number.

Security, highest first:
  * HTTPS only, certificate checked (TLS 1.2 or newer); an optional trusted CA for a private PKI;
  * optional mutual TLS: FastCC presents its own client certificate (sealed at rest, written to a 0600 file only
    while a request is made and deleted after);
  * OAuth 2.0 client credentials (short-lived token, cached in memory only) or an API key header;
  * optional request signing: X-FB-Timestamp + X-FB-Signature = HMAC-SHA256(secret, timestamp \\n method \\n path \\n body),
    so FastPay can refuse replayed or altered requests;
  * data minimisation: FastCC asks only by phone number and reads only the mapped fields; answers are cached in
    memory for a minute (never on disk); every lookup is in the audit log without the number or the name.
If the API isn't set up or doesn't answer in time, the platform's own customer records are used (when allowed), so a
caller is never kept waiting by a lookup.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import ssl
import tempfile
import time
from datetime import date

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import integrations, problems, settings_store
from .models import Customer

KYC_CODES = ("KYC-API-UNREACHABLE", "KYC-API-AUTH", "KYC-API-TIMEOUT", "KYC-API-BAD-ANSWER")

_cache: dict[str, tuple[float, dict | None]] = {}
_token: dict[str, tuple[float, str]] = {}


def _digits(n: str | None) -> str:
    return re.sub(r"\D", "", n or "")


def _get(d: dict, path: str):
    cur = d
    for part in (path or "").split("."):
        if not part:
            continue
        if isinstance(cur, list):
            cur = cur[0] if cur else None
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


def _ssl(c: dict, cert: str, key: str):
    ctx = ssl.create_default_context(cadata=c.get("ca_pem") or None) if c.get("ca_pem") else ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    if cert and key:
        with tempfile.TemporaryDirectory() as d:
            os.chmod(d, 0o700)
            cp, kp = os.path.join(d, "c.pem"), os.path.join(d, "k.pem")
            for p, v in ((cp, cert), (kp, key)):
                fd = os.open(p, os.O_WRONLY | os.O_CREAT, 0o600)
                with os.fdopen(fd, "w") as f:
                    f.write(v)
            ctx.load_cert_chain(cp, kp)       # read into memory; the files go when the folder does
    return ctx


def _sign(secret: str, method: str, path: str, body: bytes) -> dict:
    ts = str(int(time.time()))
    mac = hmac.new(secret.encode(), b"\n".join([ts.encode(), method.encode(), path.encode(), body]), hashlib.sha256).hexdigest()
    return {"X-FB-Timestamp": ts, "X-FB-Signature": mac}


def _headers(db: Session, c: dict, client: httpx.Client) -> dict:
    if c.get("auth") == "api_key":
        return {c.get("api_key_header") or "X-API-Key": integrations.secret(db, "customer_api", "api_key")}
    if c.get("auth") == "oauth2":
        k = c.get("token_url") or ""
        t = _token.get(k)
        if t and t[0] > time.time() + 20:
            return {"Authorization": f"Bearer {t[1]}"}
        r = client.post(c["token_url"], data={"grant_type": "client_credentials", "client_id": c.get("client_id", ""),
                                               "client_secret": integrations.secret(db, "customer_api", "client_secret"),
                                               **({"scope": c["scope"]} if c.get("scope") else {})})
        if r.status_code != 200:
            raise httpx.HTTPError(f"token endpoint answered {r.status_code}")
        j = r.json()
        _token[k] = (time.time() + int(j.get("expires_in", 300)), j["access_token"])
        return {"Authorization": f"Bearer {j['access_token']}"}
    return {}


def _remote(db: Session, c: dict, phone: str) -> dict | None:
    cert, key = integrations.secret(db, "customer_api", "mtls_cert"), integrations.secret(db, "customer_api", "mtls_key")
    path = c["lookup_path"].replace("{phone}", "%2B" + _digits(phone))
    with httpx.Client(base_url=c["base_url"], timeout=float(c.get("timeout_seconds", 4)), verify=_ssl(c, cert, key)) as h:
        hdr = {"Accept": "application/json", "User-Agent": "FastCC/8.6", **_headers(db, c, h)}
        hs = integrations.secret(db, "customer_api", "hmac_secret")
        if hs:
            hdr.update(_sign(hs, "GET", path, b""))
        r = h.get(path, headers=hdr)
    if r.status_code == 404:
        return None
    if r.status_code != 200:
        raise httpx.HTTPError(f"Customer API answered {r.status_code}")
    j = r.json()
    if isinstance(j, dict) and isinstance(j.get("data"), (list, dict)):
        j = j["data"]
    if isinstance(j, list):
        if not j:
            return None
        if len(j) > 1:
            return {"_multiple": len(j)}
        j = j[0]
    f = c.get("fields") or {}
    out = {k: _get(j, p) for k, p in f.items()}
    if not out.get("full_name"):
        out["full_name"] = " ".join(x for x in (out.get("first_name"), out.get("last_name")) if x)
    out["source"] = "fastpay"
    return out


def _local(db: Session, phone: str) -> dict | None:
    d = _digits(phone)
    if len(d) < 9:
        return None
    rows = list(db.scalars(select(Customer).where(Customer.phone.like(f"%{d[-9:]}")).limit(3)))
    if not rows:
        return None
    if len(rows) > 1:
        return {"_multiple": len(rows)}
    c = rows[0]
    return {"id": c.id, "title": c.title, "full_name": c.full_name, "first_name": c.full_name.split()[0] if c.full_name else "",
            "date_of_birth": c.date_of_birth.isoformat() if c.date_of_birth else None, "phone": c.phone, "language": c.language,
            "kyc_status": c.kyc_status, "kyc_expiry": c.kyc_expiry.isoformat() if c.kyc_expiry else None, "account_status": c.account_status,
            "risk_level": c.risk_level, "sanctions_status": c.sanctions_status, "pep_status": c.pep_status, "segment": c.segment, "source": "platform"}


def lookup(db: Session, phone: str | None, use_cache: bool = True) -> dict | None:
    """The customer behind this number: {"id", "title", "first_name", "full_name", "kyc_status", …, "source"}, {"_multiple": n}
    when several customers share the number, {"_error": …} only when nothing could be asked, or None (not a customer)."""
    d = _digits(phone)
    if len(d) < 7:
        return None
    c = integrations.cfg(db).get("customer_api") or {}
    key = hashlib.sha256(d.encode()).hexdigest()
    hit = _cache.get(key)
    if use_cache and hit and hit[0] > time.time():
        return hit[1]
    out, err = None, None
    if c.get("enabled") and c.get("base_url"):
        try:
            out = _remote(db, c, d)
            problems.resolve_any(db, KYC_CODES)
        except (httpx.HTTPError, ValueError, KeyError, ssl.SSLError, OSError) as e:
            err = str(e)[:160]
            st = problems.status_of(e)
            neterr = isinstance(e, (httpx.TransportError, ssl.SSLError, OSError))
            code = problems.http_code("customer_api", st, str(e), e if neterr else None) if not isinstance(e, (ValueError, KeyError)) else "KYC-API-BAD-ANSWER"
            if "token endpoint" in str(e):
                code = "KYC-API-AUTH"
            prob = problems.record(db, code, f"{type(e).__name__}: {err} (address {c.get('base_url')}, sign-in {c.get('auth') or 'none'})")
    if (out is None and err is not None) or not (c.get("enabled") and c.get("base_url")):
        if c.get("fallback_local", True) or not c.get("enabled"):
            out = _local(db, d)
            if out is not None and err:
                out["note"] = f"{prob['title']}: this caller's details come from FastCC's own records and may be out of date. Check identity fully. (ref {prob['ref']})"
        elif err:
            out = {"_error": prob["message"], "problem": prob}
    if out and not out.get("first_name") and out.get("full_name"):
        out["first_name"] = str(out["full_name"]).split()[0]
    if out and out.get("date_of_birth") and isinstance(out["date_of_birth"], date):
        out["date_of_birth"] = out["date_of_birth"].isoformat()
    _cache[key] = (time.time() + int(c.get("cache_seconds", 60) or 0), out)
    return out


def clear_cache():
    _cache.clear()
    _token.clear()


# ------------------------------------------------------------------ 8.9: wallet and transaction enquiry (read only)
def enquire(db: Session, kind: str, **ids) -> dict:
    """GET one of the read-only enquiry paths (wallet_path, transactions_path, reference_path) from the FastPay customer system.
    → {"available": bool, "data": ..., "why": ...}. FastCC never sends anything that moves money."""
    from urllib.parse import quote
    c = {**settings_store.DEFAULTS["integrations"]["customer_api"], **(integrations.cfg(db).get("customer_api") or {})}
    path = (c.get(f"{kind}_path") or "").strip()
    if not (c.get("enabled") and c.get("base_url") and path):
        return {"available": False, "why": "Not set up: System settings › Integrations › Customer & KYC system (wallet, transactions and reference paths)."}
    for k, v in ids.items():
        path = path.replace("{" + k + "}", quote(str(v), safe=""))
    try:
        cert, key = integrations.secret(db, "customer_api", "mtls_cert"), integrations.secret(db, "customer_api", "mtls_key")
        with httpx.Client(base_url=c["base_url"], timeout=float(c.get("timeout_seconds", 4)), verify=_ssl(c, cert, key)) as h:
            hdr = {"Accept": "application/json", "User-Agent": "FastCC/8.9", **_headers(db, c, h)}
            hs = integrations.secret(db, "customer_api", "hmac_secret")
            if hs:
                hdr.update(_sign(hs, "GET", path, b""))
            r = h.get(path, headers=hdr)
    except (httpx.HTTPError, OSError, ValueError) as e:
        problems.record(db, "KYC-API-UNREACHABLE", f"{kind} enquiry: {type(e).__name__}")
        return {"available": False, "why": "FastPay's customer system didn't answer. Try again in a minute."}
    if r.status_code == 404:
        return {"available": True, "data": None}
    if r.status_code in (401, 403):
        problems.record(db, "KYC-API-AUTH", f"{kind} enquiry answered {r.status_code}")
        return {"available": False, "why": "FastPay's customer system refused FastCC's sign-in."}
    if r.status_code != 200:
        problems.record(db, "KYC-API-BAD-ANSWER", f"{kind} enquiry answered {r.status_code}")
        return {"available": False, "why": f"FastPay's customer system answered {r.status_code}."}
    try:
        j = r.json()
    except ValueError:
        return {"available": False, "why": "FastPay's customer system sent something that isn't JSON."}
    if isinstance(j, dict) and "data" in j and isinstance(j["data"], (list, dict)):
        j = j["data"]
    return {"available": True, "data": j}
