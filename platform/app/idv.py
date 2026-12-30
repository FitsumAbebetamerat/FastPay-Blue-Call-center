"""Identity-verification vendor connector: face match, liveness, document forensics, registry checks.

Vendor-neutral, in two steps (most vendors work this way; a few lines in a bridge map a vendor's own format):
  1. Start: POST <api_url>/sessions   Authorization: Bearer $CC_IDV_API_KEY
       {"reference", "customer": {"name", "date_of_birth", "nationality", "country"}, "document": {"type", "number", "issuing_country"},
        "checks": [...], "callback_url": "<public_base_url>/api/idv/callback"}
     -> {"session_id", "link"}   The link is the vendor's page where the customer takes a selfie and shows the document.
  2. Result: the vendor POSTs to /api/idv/callback, signed:
       X-IDV-Timestamp: <unix seconds>   X-IDV-Signature: hex HMAC-SHA256(CC_IDV_WEBHOOK_SECRET, "<timestamp>.<raw body>")
       {"reference", "status": "completed"|"failed", "vendor_ref", "results": {"face_match": {"result": "pass|fail|review", "score": 0.93, "detail"}, ...}}
Results replace the "not connected" checks on the customer's document. Nothing is approved automatically: an officer still decides,
and any failed check opens an "Identity mismatches" case.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import time
from datetime import datetime

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import settings_store
from .models import Customer, IdvSession, KycDocument
from . import secrets_service as _sv

LABELS = {"face_match": "Face match with selfie", "liveness": "Liveness", "document_authenticity": "Document authenticity (forensic)",
          "government_registry": "Government registry check"}
MAX_SKEW = 300  # seconds


def cfg(db: Session) -> dict:
    return settings_store.get(db, "id_verification")


def connected(db: Session) -> bool:
    c = cfg(db)
    return c["provider"] != "none" and bool(c["api_url"]) and bool(_sv.secret("idv/webhook-secret", "idv"))


def start(db: Session, c: Customer, doc: KycDocument | None, user: str, client: httpx.Client | None = None) -> IdvSession:
    conf = cfg(db)
    if not connected(db):
        raise RuntimeError("No identity-verification vendor is connected (provider, api_url and CC_IDV_WEBHOOK_SECRET are needed).")
    ref = "IDV-" + secrets.token_hex(8).upper()
    body = {"reference": ref, "customer": {"name": c.full_name, "date_of_birth": c.date_of_birth.isoformat() if c.date_of_birth else None,
                                           "nationality": c.nationality, "country": c.country},
            "document": {"type": doc.doc_type, "number": doc.doc_number, "issuing_country": doc.issuing_country} if doc else None,
            "checks": conf["checks"], "callback_url": conf["public_base_url"].rstrip("/") + "/api/idv/callback"}
    key = _sv.secret("idv/api-key", "idv")
    own = client is None
    client = client or httpx.Client(timeout=15)
    try:
        r = client.post(conf["api_url"].rstrip("/") + "/sessions", json=body, headers={"Authorization": f"Bearer {key}"} if key else {})
        r.raise_for_status()
        j = r.json()
    except (httpx.HTTPError, ValueError) as e:
        raise RuntimeError(f"The identity-verification vendor didn't accept the request ({type(e).__name__}).")
    finally:
        if own:
            client.close()
    s = IdvSession(id=ref, customer_id=c.id, document_id=doc.id if doc else None, provider=conf["provider"], vendor_ref=str(j.get("session_id", ""))[:120],
                   link=str(j.get("link", ""))[:500] or None, status="link_ready", created_by=user)
    db.add(s)
    db.flush()
    return s


def verify_signature(raw: bytes, timestamp: str, signature: str, now: float | None = None) -> bool:
    secret = _sv.secret("idv/webhook-secret", "idv")
    if not secret or not timestamp.isdigit():
        return False
    if abs((now or time.time()) - int(timestamp)) > MAX_SKEW:
        return False
    expected = hmac.new(secret.encode(), timestamp.encode() + b"." + raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature or "")


def apply_callback(db: Session, raw: bytes) -> dict:
    from .sla import create_case
    try:
        j = json.loads(raw)
    except ValueError:
        raise ValueError("Body isn't JSON")
    s = db.get(IdvSession, str(j.get("reference", "")), execution_options={"all_tenants": True})
    if not s:
        raise LookupError("Unknown reference")
    from . import db as dbm
    dbm.scope(db, s.tenant_id)                     # the vendor's signed callback acts only on its own session's tenant
    if s.status in ("completed", "failed"):
        return {"reference": s.id, "status": s.status, "duplicate": True}  # replayed or repeated: no change
    results = j.get("results") or {}
    s.results, s.completed_at = results, datetime.utcnow()
    s.status = "failed" if j.get("status") == "failed" else "completed"
    s.vendor_ref = s.vendor_ref or str(j.get("vendor_ref", ""))[:120]
    minimum = float(cfg(db)["face_match_min"])
    failed = []
    doc = db.get(KycDocument, s.document_id) if s.document_id else db.scalar(
        select(KycDocument).where(KycDocument.customer_id == s.customer_id).order_by(KycDocument.uploaded_at.desc()).limit(1))
    if doc:
        checks = [dict(x) for x in (doc.checks or [])]
        for key, label in LABELS.items():
            r = results.get(key)
            if not isinstance(r, dict):
                continue
            res = str(r.get("result", "review")).lower()
            res = {"pass": "pass", "fail": "fail"}.get(res, "warn")
            score = r.get("score")
            if key == "face_match" and res == "pass" and isinstance(score, (int, float)) and score < minimum:
                res = "warn"
            detail = f"{s.provider}" + (f", score {score}" if score is not None else "") + (f": {r.get('detail')}" if r.get("detail") else "") + f" ({s.id})"
            new = {"check": label, "result": res, "detail": detail[:300]}
            for i, x in enumerate(checks):
                if x.get("check") == label:
                    checks[i] = new
                    break
            else:
                checks.append(new)
            if res == "fail":
                failed.append(label)
        doc.checks = checks
    if failed or s.status == "failed":
        case = create_case(db, "Identity mismatches", customer_id=s.customer_id, created_by="idv-vendor",
                           description=f"Identity verification {s.id} ({s.provider}): " + (", ".join(failed) + " failed" if failed else "vendor reported failure"))
        s.case_id = case.id
    return {"reference": s.id, "status": s.status, "failed_checks": failed}


def as_dict(s: IdvSession) -> dict:
    return {"reference": s.id, "provider": s.provider, "status": s.status, "link": s.link, "document_id": s.document_id, "results": s.results,
            "created_by": s.created_by, "created_at": s.created_at.isoformat(timespec="minutes"),
            "completed_at": s.completed_at.isoformat(timespec="minutes") if s.completed_at else None, "case_id": s.case_id}
