"""APIs for phases 1-6: cases and agent actions, telephony, Customer 360, compliance, KYC, AI, knowledge, analytics, settings, jobs."""
from __future__ import annotations

import csv
import hmac
import io
import os
from datetime import date, datetime, timedelta, timezone

from fastapi import APIRouter, Body, Depends, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import Response
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from . import ai, knowledge, kyc, monitoring, risk, screening, settings_store, telephony
from .analytics import next_run, segments, staffing
from .db import get_db
from .models import (AdverseMediaFinding, AiCallLog, Alert, AuditLog, Call, Case, CaseNote, Customer, KnowledgeDoc, KycDocument, KycReview, ReportRun, ReportSchedule, RiskAssessment,
                     ScreeningHit, ServiceRequest, TransferSnapshot, User, WatchlistEntry)
from .reports import COUNTRY, FACE, REASON_LABEL, REPORTS, RESTRICTED_REASONS
from .security import audit, current_user, mask_name, mask_phone, require, sees_compliance_detail, sees_full_pii
from .sla import create_case, deadlines

router = APIRouter(prefix="/api")
COMPLIANCE_CATEGORIES = {"Sanctions alerts", "PEP reviews", "AML alerts", "Fraud investigations", "Enhanced Due Diligence", "Regulatory inquiries"}
STAFF = ("agent", "supervisor", "manager", "compliance", "admin", "office")


def _ip(req: Request):
    return req.client.host if req.client else None


def _err(e: Exception, code: int = 422):
    raise HTTPException(403 if isinstance(e, PermissionError) else code, str(e))


# ================================================================== Phase 1: cases and agent actions
@router.post("/cases")
def new_case(request: Request, category: str = Body(...), description: str = Body(..., min_length=5, max_length=2000), customer_id: str | None = Body(None),
             transfer_ref: str | None = Body(None), source_call_id: int | None = Body(None),
             user: User = Depends(require("agent", "supervisor", "compliance", "manager")), db: Session = Depends(get_db)):
    if category not in settings_store.get(db, "sla")["category_priority"]:
        raise HTTPException(422, "Unknown case type")
    if customer_id and not db.get(Customer, customer_id):
        raise HTTPException(404, "No such customer")
    c = create_case(db, category, customer_id=customer_id, created_by=user.username, description=description, transfer_ref=transfer_ref,
                    source_call_id=source_call_id, assignee_id=user.id if user.role == "agent" else None)
    audit(db, user, "case_created", c.id, category, _ip(request))
    db.commit()
    d = deadlines(db, c.priority, c.opened_at)
    return {"id": c.id, "priority": c.priority, "department": c.department, "due": c.due_at.isoformat(timespec="minutes"), "first_response_by": d["first_response_by"].isoformat(timespec="minutes")}


def _case_visible(c: Case, user: User):
    if c.category in COMPLIANCE_CATEGORIES and user.role not in ("compliance", "manager"):
        raise HTTPException(403, "This case is handled by Compliance")


@router.get("/cases/{case_id}")
def get_case(case_id: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = db.get(Case, case_id)
    if not c:
        raise HTTPException(404, "No such case")
    _case_visible(c, user)
    notes = [{"at": n.at.isoformat(timespec="minutes"), "author": n.author, "kind": n.kind, "text": n.text} for n in db.scalars(select(CaseNote).where(CaseNote.case_id == c.id).order_by(CaseNote.at))]
    return {"id": c.id, "category": c.category, "priority": c.priority, "status": c.status, "department": c.department, "customer_id": c.customer_id, "transfer_ref": c.transfer_ref,
            "opened": c.opened_at.isoformat(timespec="minutes"), "due": c.due_at.isoformat(timespec="minutes"), "resolved": c.resolved_at.isoformat(timespec="minutes") if c.resolved_at else None,
            "assignee_id": c.assignee_id, "notes": notes}


@router.post("/cases/{case_id}/notes")
def add_note(case_id: str, request: Request, text: str = Body(..., embed=True, min_length=2, max_length=4000), user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = db.get(Case, case_id)
    if not c:
        raise HTTPException(404, "No such case")
    _case_visible(c, user)
    db.add(CaseNote(case_id=c.id, author=user.username, text=text))
    audit(db, user, "case_note", c.id, ip=_ip(request))
    db.commit()
    return {"ok": True}


@router.post("/cases/{case_id}/status")
def case_status(case_id: str, request: Request, status: str = Body(...), note: str = Body("", max_length=2000), user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = db.get(Case, case_id)
    if not c:
        raise HTTPException(404, "No such case")
    _case_visible(c, user)
    if status not in ("in_progress", "waiting_customer", "resolved", "closed"):
        raise HTTPException(422, "Unknown status")
    if status in ("resolved", "closed"):
        if c.category in COMPLIANCE_CATEGORIES and user.role != "compliance":
            raise HTTPException(403, "Only a compliance officer can close this case")
        if len(note.strip()) < 5:
            raise HTTPException(422, "Write how it was resolved")
        c.resolved_at = datetime.utcnow()
    c.status = status
    db.add(CaseNote(case_id=c.id, author=user.username, kind="status", text=f"Status → {status}. {note}".strip()))
    audit(db, user, "case_status", c.id, status, _ip(request))
    db.commit()
    return {"id": c.id, "status": c.status}


@router.post("/requests")
def new_request(request: Request, type: str = Body(...), transfer_ref: str = Body(..., pattern=r"^[A-Za-z0-9]{4,30}$"), amount_usd: float = Body(..., gt=0, le=100000),
                reason: str = Body(..., min_length=5, max_length=200), case_id: str | None = Body(None),
                user: User = Depends(require("agent", "supervisor", "compliance")), db: Session = Depends(get_db)):
    if type not in ("refund", "reversal", "cancel", "hold"):
        raise HTTPException(422, "type must be refund, reversal, cancel or hold")
    n = (db.scalar(select(func.count()).select_from(ServiceRequest)) or 0) + 1
    r = ServiceRequest(id=f"RQ-{90000 + n}", type=type, transfer_ref=transfer_ref, amount_usd=amount_usd, reason=reason, case_id=case_id, requested_by=user.id,
                       requested_at=datetime.utcnow(), status="pending")
    db.add(r)
    audit(db, user, "request_created", r.id, f"{type} {transfer_ref} {amount_usd}", _ip(request))
    db.commit()
    return {"id": r.id, "status": r.status, "note": "Waiting for a supervisor (holds and over 1,000 USD: a manager or compliance officer). Nothing is sent to FastPay until it is approved."}


# ================================================================== Phase 1: telephony
def telephony_auth(x_telephony_token: str = Header(default=""), x_cc_tenant: str = Header(default=""), db: Session = Depends(get_db)):
    """The phone server (and other system callers) with the shared token. It works across tenants (the phone system is shared);
    a call that belongs to one tenant names it in X-CC-Tenant, and handlers that act for a tenant scope to it."""
    tok = os.environ.get("CC_TELEPHONY_TOKEN", "")
    if not tok or not hmac.compare_digest(tok, x_telephony_token):
        raise HTTPException(401, "Bad telephony token")
    from . import db as dbm
    dbm.scope(db, x_cc_tenant.strip() or dbm.ALL)


@router.post("/telephony/route", dependencies=[Depends(telephony_auth)])
def route_call(language: str = Body("English"), intent: str = Body("Unknown"), agents_free: int = Body(0, ge=0), queue_length: int = Body(0, ge=0), db: Session = Depends(get_db)):
    return telephony.decide_route(db, language, intent, agents_free, queue_length)


@router.post("/telephony/calls", dependencies=[Depends(telephony_auth)])
def call_event(event: dict = Body(...), db: Session = Depends(get_db)):
    if not event.get("external_id"):
        raise HTTPException(422, "external_id is required")
    c = telephony.ingest_call_event(db, event)
    db.commit()
    return {"call_id": c.id, "customer_id": c.customer_id}


@router.get("/telephony/directory")
def phone_directory(user: User = Depends(require(*STAFF)), db: Session = Depends(get_db)):
    d = telephony.directory(db)
    cfg = settings_store.get(db, "telephony")
    return {**d, "my_extension": telephony.extension_of(db, user), "connected": bool(os.environ.get("CC_ARI_URL")),
            "outbound": {"countries": cfg["outbound_countries"], "caller_id_set": bool(cfg["outbound_caller_id"])}}


@router.post("/telephony/dial")
async def dial(request: Request, target_type: str = Body(...), value: str = Body(..., max_length=40), purpose: str = Body("", max_length=120),
               user: User = Depends(require("agent", "supervisor", "compliance", "manager", "office")), db: Session = Depends(get_db)):
    """Click-to-call: the phone system rings the agent's own phone, then connects the customer, colleague or number."""
    if target_type == "customer" and user.role not in ("agent", "supervisor", "compliance"):
        raise HTTPException(403, "Only the contact center calls customers by customer ID")
    try:
        t = telephony.resolve_target(db, target_type, value)
    except LookupError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(422, str(e))
    my_ext = telephony.extension_of(db, user)
    if t["kind"] == "colleague" and t["dial"] == my_ext:
        raise HTTPException(422, "That's your own extension.")
    call_id = f"OUT-{int(datetime.utcnow().timestamp())}-{user.id}"
    try:
        r = await telephony.originate(my_ext, t["dial"], call_id, settings_store.get(db, "telephony")["outbound_caller_id"])
    except RuntimeError as e:
        raise HTTPException(503, str(e))
    audit(db, user, "outbound_call", t.get("customer_id") or t["label"], f"{t['kind']} {t['shown']} · {r['mode']} · {purpose[:120]}".strip(" ·"), _ip(request))
    db.commit()
    out = {"call_id": call_id, "mode": r["mode"], "state": r["state"], "kind": t["kind"], "label": t["label"], "shown": t["shown"], "from_extension": my_ext}
    if t.get("status"):
        out["status"] = t["status"]
    return out


@router.get("/telephony/route-preview")
def route_preview(language: str = "English", intent: str = "Unknown", agents_free: int = 0, user: User = Depends(require("admin", "supervisor", "manager")), db: Session = Depends(get_db)):
    return telephony.decide_route(db, language, intent, agents_free)


# ================================================================== Phase 3: customers and Customer 360
def _cust_row(c: Customer, user: User) -> dict:
    full = sees_full_pii(user)
    return {"id": c.id, "name": c.full_name if full else mask_name(c.full_name), "phone": c.phone if full else mask_phone(c.phone), "country": COUNTRY.get(c.country, c.country),
            "language": c.language, "kyc": c.kyc_status, "account": c.account_status}


@router.get("/customers")
def find_customers(q: str = Query(..., min_length=2, max_length=60), user: User = Depends(require("agent", "supervisor", "manager", "compliance")), db: Session = Depends(get_db)):
    like = f"%{q.strip()}%"
    digits = "".join(ch for ch in q if ch.isdigit())
    cond = [Customer.id.ilike(like)]
    if user.role == "compliance":
        cond.append(Customer.full_name.ilike(like))
        cond.append(Customer.id_number.ilike(like))
    if len(digits) >= 6:
        cond.append(Customer.phone.like(f"%{digits}"))
    return [_cust_row(c, user) for c in db.scalars(select(Customer).where(or_(*cond)).limit(25))]


@router.get("/customers/{cid}")
def customer_360(cid: str, request: Request, user: User = Depends(require("agent", "supervisor", "manager", "compliance")), db: Session = Depends(get_db)):
    c = db.get(Customer, cid)
    if not c:
        raise HTTPException(404, "No such customer")
    comp = sees_compliance_detail(user)
    out = {"profile": {**_cust_row(c, user), "since": c.created_at.date().isoformat(), "kyc_expiry": c.kyc_expiry.isoformat() if c.kyc_expiry else None,
                       "next_review_due": c.next_review_due.isoformat() if c.next_review_due else None,
                       "account_reason": (REASON_LABEL.get(c.disabled_reason or "", "") if (comp or c.disabled_reason not in RESTRICTED_REASONS) else "Compliance hold (details restricted)") if c.disabled_reason else None}}
    tx = db.scalars(select(TransferSnapshot).where(TransferSnapshot.customer_id == cid).order_by(TransferSnapshot.created_at.desc()).limit(25)).all()
    out["transfers"] = [{"ref": t.ref, "at": t.created_at.isoformat(timespec="minutes"), "amount_usd": t.amount_usd, "payout": "Wallet" if t.payout_channel == "MOBILE_MONEY" else "Bank",
                         "status": t.status if comp else FACE.get(t.status, t.status), "beneficiary": ("*" * 6 + (t.beneficiary_ref or "")[-4:]) if t.beneficiary_ref else None} for t in tx]
    cases = db.scalars(select(Case).where(Case.customer_id == cid).order_by(Case.opened_at.desc()).limit(25)).all()
    out["cases"] = [{"id": k.id, "category": k.category if (comp or k.category not in COMPLIANCE_CATEGORIES) else "Restricted case", "priority": k.priority, "status": k.status,
                     "opened": k.opened_at.isoformat(timespec="minutes")} for k in cases if comp or user.role == "manager" or k.category not in COMPLIANCE_CATEGORIES]
    out["calls"] = [{"id": k.id, "at": k.started_at.isoformat(timespec="minutes"), "intent": k.intent, "handled_by": k.handled_by, "outcome": k.disposition, "summary": k.summary}
                    for k in db.scalars(select(Call).where(Call.customer_id == cid).order_by(Call.started_at.desc()).limit(15))]
    if comp:
        out["profile"].update({"name": c.full_name, "date_of_birth": c.date_of_birth.isoformat() if c.date_of_birth else None, "nationality": c.nationality, "occupation": c.occupation,
                               "id": c.id, "id_type": c.id_type, "id_number": c.id_number, "expected_monthly_usd": c.expected_monthly_usd, "risk_level": c.risk_level, "risk_score": c.risk_score,
                               "sanctions": c.sanctions_status, "pep": c.pep_status, "last_screened": c.last_screened_at.isoformat(timespec="minutes") if c.last_screened_at else None})
        ra = db.scalar(select(RiskAssessment).where(RiskAssessment.customer_id == cid).order_by(RiskAssessment.created_at.desc()).limit(1))
        out["risk"] = {"score": ra.score, "level": ra.level, "override": ra.override_level, "override_by": ra.override_by, "override_reason": ra.override_reason, "factors": ra.factors,
                       "model": ra.model_version, "at": ra.created_at.isoformat(timespec="minutes")} if ra else None
        out["screening"] = [_hit(h, db) for h in db.scalars(select(ScreeningHit).where(ScreeningHit.customer_id == cid))]
        from . import adverse_media as am
        out["profile"]["adverse_media"] = c.adverse_media_status
        out["adverse_media"] = [am.as_dict(f) for f in db.scalars(select(am.AdverseMediaFinding).where(am.AdverseMediaFinding.customer_id == cid).order_by(am.AdverseMediaFinding.created_at.desc()))]
        out["adverse_media_provider"] = am.cfg(db)["provider"]
        out["alerts"] = [_alert(a) for a in db.scalars(select(Alert).where(or_(Alert.customer_id == cid, Alert.evidence.is_not(None))).order_by(Alert.created_at.desc())) if a.customer_id == cid or cid in (a.evidence or {}).get("senders", []) + (a.evidence or {}).get("customers", [])][:30]
        out["documents"] = [_doc(d) for d in db.scalars(select(KycDocument).where(KycDocument.customer_id == cid).order_by(KycDocument.uploaded_at.desc()))]
        out["reviews"] = [_review(r) for r in db.scalars(select(KycReview).where(KycReview.customer_id == cid).order_by(KycReview.created_at.desc()))]
    audit(db, user, "customer_viewed", cid, ip=_ip(request))
    db.commit()
    return out


@router.post("/customers/{cid}/account-status")
def account_status(cid: str, request: Request, status: str = Body(...), reason: str = Body(..., min_length=10, max_length=500), user: User = Depends(require("compliance")), db: Session = Depends(get_db)):
    c = db.get(Customer, cid)
    if not c:
        raise HTTPException(404, "No such customer")
    if status not in ("active", "restricted", "disabled"):
        raise HTTPException(422, "status must be active, restricted or disabled")
    old = c.account_status
    c.account_status = status
    if status == "active":
        c.disabled_reason = c.disabled_at = c.next_action = c.owner_team = None
    else:
        c.disabled_at = c.disabled_at or datetime.utcnow()
        c.next_action = reason[:160]
        c.owner_team = "Compliance"
    audit(db, user, "account_status_changed", cid, f"{old} -> {status}: {reason}", _ip(request))
    db.commit()
    return {"id": cid, "account": status, "note": "Recorded on the platform. Apply the same change in the FastPay customer system (no API for this yet)."}


@router.post("/admin/import/customers")
async def import_customers(request: Request, file: UploadFile = File(...), user: User = Depends(require("admin", "compliance")), db: Session = Depends(get_db)):
    """CSV from the FastPay customer system. Columns: id,full_name,phone,country,language,date_of_birth,nationality,occupation,id_type,id_number,kyc_status,kyc_expiry,expected_monthly_usd"""
    text = (await file.read()).decode("utf-8-sig")
    rdr = csv.DictReader(io.StringIO(text))
    need = {"id", "full_name", "phone", "country"}
    if not need <= set(rdr.fieldnames or []):
        raise HTTPException(422, f"CSV needs columns: {', '.join(sorted(need))}")
    added = updated = 0
    touched = []
    idx = screening.Index.load(db)
    for row in rdr:
        c = db.get(Customer, row["id"].strip())
        vals = {k: (row.get(k) or "").strip() or None for k in ("full_name", "phone", "country", "language", "nationality", "occupation", "id_type", "id_number", "kyc_status")}
        for k in ("date_of_birth", "kyc_expiry"):
            if row.get(k):
                try:
                    vals[k] = date.fromisoformat(row[k].strip())
                except ValueError:
                    raise HTTPException(422, f"{k} must be YYYY-MM-DD (customer {row['id']})")
        if row.get("expected_monthly_usd"):
            vals["expected_monthly_usd"] = float(row["expected_monthly_usd"])
        vals = {k: v for k, v in vals.items() if v is not None}
        if c:
            for k, v in vals.items():
                setattr(c, k, v)
            updated += 1
        else:
            c = Customer(id=row["id"].strip(), kyc_status=vals.pop("kyc_status", "pending"), **vals)
            db.add(c)
            added += 1
        db.flush()
        screening.screen_customer(db, c, idx, user.username)
        risk.assess(db, c, "import")
        touched.append(c.id)
    audit(db, user, "customers_imported", file.filename, f"added {added}, updated {updated}", _ip(request))
    db.commit()
    return {"added": added, "updated": updated, "screened_and_scored": len(touched)}


# ================================================================== Phase 4/5: compliance workspace
def _hit(h: ScreeningHit, db: Session) -> dict:
    e = db.get(WatchlistEntry, h.entry_id)
    return {"id": h.id, "customer_id": h.customer_id, "list_type": h.list_type, "score": h.score, "status": h.status, "evidence": h.evidence, "created": h.created_at.isoformat(timespec="minutes"),
            "entry": {"source": e.source, "reference": e.reference, "name": e.name, "aliases": e.aliases, "date_of_birth": e.date_of_birth, "nationality": e.nationality, "listed_on": e.listed_on, "remarks": e.remarks},
            "reviewed_by": h.reviewed_by, "second_reviewer": h.second_reviewer, "review_note": h.review_note, "case_id": h.case_id}


def _alert(a: Alert) -> dict:
    return {"id": a.id, "kind": a.kind, "rule": a.rule, "customer_id": a.customer_id, "severity": a.severity, "score": a.score, "summary": a.summary, "evidence": a.evidence,
            "transfers": a.transfer_refs, "status": a.status, "case_id": a.case_id, "created": a.created_at.isoformat(timespec="minutes"), "closed_by": a.closed_by}


def _doc(d: KycDocument) -> dict:
    return {"id": d.id, "type": d.doc_type, "number": d.doc_number, "issuer": d.issuing_country, "expiry": d.expiry_date.isoformat() if d.expiry_date else None, "file": d.file_name,
            "status": d.status, "checks": d.checks, "extracted": d.extracted, "uploaded": d.uploaded_at.isoformat(timespec="minutes"), "by": d.uploaded_by}


def _review(r: KycReview) -> dict:
    return {"id": r.id, "customer_id": r.customer_id, "type": r.review_type, "status": r.status, "due": r.due_date.isoformat() if r.due_date else None, "checklist": r.checklist,
            "first_by": r.first_by, "decided_by": r.decided_by, "notes": r.notes}


@router.get("/compliance/overview")
def compliance_overview(user: User = Depends(require("compliance")), db: Session = Depends(get_db)):
    cnt = lambda q: db.scalar(select(func.count()).select_from(q.subquery())) or 0  # noqa: E731
    return {"hits_pending": cnt(select(ScreeningHit).where(ScreeningHit.status.in_(["pending_review", "confirm_pending"]))),
            "hits_awaiting_second": cnt(select(ScreeningHit).where(ScreeningHit.status == "confirm_pending")),
            "aml_open": cnt(select(Alert).where(Alert.kind == "aml", Alert.status.in_(["open", "investigating", "escalated"]))),
            "fraud_open": cnt(select(Alert).where(Alert.kind == "fraud", Alert.status.in_(["open", "investigating", "escalated"]))),
            "kyc_reviews_open": cnt(select(KycReview).where(KycReview.status.in_(["open", "awaiting_second_approval"]))),
            "edd_open": cnt(select(KycReview).where(KycReview.review_type == "edd", KycReview.status.in_(["open", "awaiting_second_approval"]))),
            "watchlist": {s: n for s, n in db.execute(select(WatchlistEntry.source, func.count()).where(WatchlistEntry.active.is_(True)).group_by(WatchlistEntry.source))},
            "list_versions": {s: v for s, v in db.execute(select(WatchlistEntry.source, func.max(WatchlistEntry.list_version)).group_by(WatchlistEntry.source))},
            "high_risk": cnt(select(Customer).where(Customer.risk_level.in_(["High", "Critical"]))),
            "adverse_pending": cnt(select(AdverseMediaFinding).where(AdverseMediaFinding.status.in_(["pending_review", "confirm_pending"])))}


# ------------------------------------------------------------------ adverse media
@router.get("/compliance/adverse-media")
def list_adverse_media(status: str = "open", user: User = Depends(require("compliance")), db: Session = Depends(get_db)):
    from . import adverse_media as am
    q = select(AdverseMediaFinding).order_by(AdverseMediaFinding.created_at.desc())
    if status == "open":
        q = q.where(AdverseMediaFinding.status.in_(am.OPEN))
    names = {c.id: c.full_name for c in db.scalars(select(Customer).where(Customer.id.in_(select(AdverseMediaFinding.customer_id))))}
    return {"findings": [{**am.as_dict(f), "customer_name": names.get(f.customer_id)} for f in db.scalars(q.limit(300))],
            "provider": am.cfg(db)["provider"], "categories": am.CATEGORIES}


@router.post("/compliance/customers/{cid}/adverse-media")
def add_adverse_media(cid: str, request: Request, headline: str = Body(..., min_length=5, max_length=300), category: str = Body(...), url: str = Body("", max_length=500),
                      publisher: str = Body("", max_length=120), published_on: date | None = Body(None), summary: str = Body("", max_length=4000),
                      subject_name: str = Body("", max_length=160), user: User = Depends(require("compliance")), db: Session = Depends(get_db)):
    from . import adverse_media as am
    c = db.get(Customer, cid)
    if not c:
        raise HTTPException(404, "No such customer")
    if url and not url.lower().startswith(("https://", "http://")):
        raise HTTPException(422, "The link must start with https:// or http://")
    try:
        f = am.add_finding(db, c, headline=headline, url=url, publisher=publisher, published_on=published_on, category=category, summary=summary,
                           subject_name=subject_name, source="manual", created_by=user.username)
    except ValueError as e:
        raise HTTPException(422, str(e))
    if f is None:
        raise HTTPException(409, "This article is already recorded for this customer.")
    risk.assess(db, c, f"adverse media recorded by {user.username}")
    audit(db, user, "adverse_media_recorded", cid, f"{category}: {headline[:120]}", _ip(request))
    db.commit()
    return am.as_dict(f)


@router.post("/compliance/customers/{cid}/adverse-media/search")
def search_adverse_media(cid: str, request: Request, user: User = Depends(require("compliance")), db: Session = Depends(get_db)):
    from . import adverse_media as am
    c = db.get(Customer, cid)
    if not c:
        raise HTTPException(404, "No such customer")
    if am.cfg(db)["provider"] == "none":
        raise HTTPException(409, "No adverse media provider is connected. Record findings by hand, or connect one in Rules & thresholds.")
    try:
        out = am.search_provider(db, c)
    except RuntimeError as e:
        raise HTTPException(502, str(e))
    risk.assess(db, c, "adverse media search")
    audit(db, user, "adverse_media_searched", cid, str(out)[:300], _ip(request))
    db.commit()
    return out


@router.post("/compliance/adverse-media/{fid}/review")
def review_adverse_media(fid: int, request: Request, decision: str = Body(...), note: str = Body("", max_length=2000), user: User = Depends(require("compliance")),
                         db: Session = Depends(get_db)):
    from . import adverse_media as am
    f = db.get(AdverseMediaFinding, fid)
    if not f:
        raise HTTPException(404, "No such finding")
    try:
        am.review(db, f, decision, user.username, note)
    except (ValueError, PermissionError) as e:
        _err(e)
    risk.assess(db, db.get(Customer, f.customer_id), f"adverse media {f.status}")
    audit(db, user, f"adverse_media_{decision}", str(fid), f"{f.customer_id}: {f.status}. {note[:200]}", _ip(request))
    db.commit()
    return am.as_dict(f)


@router.get("/compliance/hits")
def list_hits(status: str = "open", user: User = Depends(require("compliance")), db: Session = Depends(get_db)):
    st = ["pending_review", "confirm_pending"] if status == "open" else [status]
    return [_hit(h, db) for h in db.scalars(select(ScreeningHit).where(ScreeningHit.status.in_(st)).order_by(ScreeningHit.score.desc()).limit(300))]


@router.post("/compliance/hits/{hid}/review")
def review_hit(hid: int, request: Request, decision: str = Body(...), note: str = Body(""), user: User = Depends(require("compliance")), db: Session = Depends(get_db)):
    h = db.get(ScreeningHit, hid)
    if not h:
        raise HTTPException(404, "No such match")
    try:
        screening.review_hit(db, h, decision, user.username, note)
    except (ValueError, PermissionError) as e:
        _err(e)
    risk.assess(db, db.get(Customer, h.customer_id), "screening_review")
    audit(db, user, f"screening_{h.status}", str(hid), f"{h.customer_id}: {note[:200]}", _ip(request))
    db.commit()
    return _hit(h, db)


@router.get("/compliance/alerts")
def list_alerts(kind: str | None = None, status: str = "open", user: User = Depends(require("compliance")), db: Session = Depends(get_db)):
    q = select(Alert).order_by(Alert.score.desc(), Alert.created_at.desc()).limit(500)
    if kind:
        q = q.where(Alert.kind == kind)
    q = q.where(Alert.status.in_(["open", "investigating", "escalated"]) if status == "open" else Alert.status == status)
    return [_alert(a) for a in db.scalars(q)]


@router.post("/compliance/alerts/{aid}/status")
def alert_status(aid: str, request: Request, status: str = Body(...), note: str = Body(""), user: User = Depends(require("compliance")), db: Session = Depends(get_db)):
    a = db.get(Alert, aid)
    if not a:
        raise HTTPException(404, "No such alert")
    if status not in ("investigating", "escalated", "closed_no_action", "closed_reported", "false_positive"):
        raise HTTPException(422, "Unknown status")
    if status.startswith("closed") or status == "false_positive":
        if len(note.strip()) < 10:
            raise HTTPException(422, "Explain the decision (at least 10 characters); it is kept as evidence")
        a.closed_by, a.closed_at = user.username, datetime.utcnow()
    if status == "escalated" and not a.case_id:
        cat = "AML alerts" if a.kind == "aml" else "Fraud investigations"
        a.case_id = create_case(db, cat, customer_id=a.customer_id, created_by=user.username, description=f"{a.id}: {a.summary}", transfer_ref=(a.transfer_refs or [None])[0]).id
    a.status = status
    if a.case_id:
        db.add(CaseNote(case_id=a.case_id, author=user.username, kind="decision", text=f"Alert {a.id} → {status}. {note}"))
    audit(db, user, f"alert_{status}", aid, note[:300], _ip(request))
    db.commit()
    return _alert(a)


@router.get("/compliance/customers/{cid}/network")
def customer_network(cid: str, user: User = Depends(require("compliance")), db: Session = Depends(get_db)):
    return monitoring.network(db, cid)


@router.post("/compliance/customers/{cid}/risk")
def risk_action(cid: str, request: Request, action: str = Body(...), level: str | None = Body(None), reason: str = Body(""), user: User = Depends(require("compliance")), db: Session = Depends(get_db)):
    c = db.get(Customer, cid)
    if not c:
        raise HTTPException(404, "No such customer")
    try:
        ra = risk.assess(db, c, "manual") if action == "reassess" else risk.override(db, c, level or "", reason, user.username) if action == "override" else None
    except ValueError as e:
        _err(e)
    if ra is None:
        raise HTTPException(422, "action must be reassess or override")
    audit(db, user, f"risk_{action}", cid, f"{level or ''} {reason[:200]}", _ip(request))
    db.commit()
    return {"score": ra.score, "level": ra.override_level or ra.level, "factors": ra.factors}


@router.post("/compliance/watchlists/upload")
async def upload_watchlist(request: Request, kind: str = Form(...), source: str = Form("INTERNAL"), file: UploadFile = File(...),
                           user: User = Depends(require("compliance")), db: Session = Depends(get_db)):
    data = await file.read()
    if len(data) > 60 * 1024 * 1024:
        raise HTTPException(413, "File too large")
    try:
        if kind == "un_xml":
            res = screening.import_un_xml(db, data)
        elif kind == "csv":
            src = "".join(ch for ch in source.upper() if ch.isalnum() or ch == "_")[:30] or "INTERNAL"
            if src == "UN":
                raise ValueError("Use the UN XML option for the UN list")
            res = screening.import_csv(db, data.decode("utf-8-sig"), src)
        else:
            raise ValueError("kind must be un_xml or csv")
    except Exception as e:  # malformed files
        raise HTTPException(422, f"Couldn't read the list: {e}")
    res["rescreen"] = screening.screen_all(db, user.username)
    audit(db, user, "watchlist_imported", res["source"], str(res)[:400], _ip(request))
    db.commit()
    return res


JOBS = ("escalations", "aml", "fraud", "screening", "adverse_media", "kyc_lifecycle", "risk", "reports")


@router.post("/jobs/{name}")
def run_job_now(name: str, request: Request, user: User = Depends(require("compliance", "admin")), db: Session = Depends(get_db)):
    from .jobs import run_job
    if name not in JOBS:
        raise HTTPException(404, "Unknown job")
    out = run_job(name)
    audit(db, user, "job_run_manual", name, str(out)[:300], _ip(request))
    db.commit()
    return out


# ================================================================== Phase 3: KYC documents and reviews
# ------------------------------------------------------------------ vendor connectors: speech and identity verification
@router.get("/connectors/status")
def connectors_status(user: User = Depends(require("admin", "manager", "compliance")), db: Session = Depends(get_db)):
    from . import idv, speech
    from .adverse_media import cfg as am_cfg
    return {"speech": speech.status(db), "id_verification": {"provider": idv.cfg(db)["provider"], "connected": idv.connected(db)},
            "adverse_media": {"provider": am_cfg(db)["provider"], "connected": am_cfg(db)["provider"] != "none" and bool(am_cfg(db)["api_url"])}}


@router.post("/kyc/customers/{cid}/idv")
def start_idv(cid: str, request: Request, document_id: int | None = Body(None, embed=True), user: User = Depends(require("compliance")), db: Session = Depends(get_db)):
    from . import idv
    c = db.get(Customer, cid)
    if not c:
        raise HTTPException(404, "No such customer")
    doc = db.get(KycDocument, document_id) if document_id else None
    if doc and doc.customer_id != cid:
        raise HTTPException(404, "No such document for this customer")
    try:
        s = idv.start(db, c, doc, user.username)
    except RuntimeError as e:
        raise HTTPException(409 if "No identity" in str(e) else 502, str(e))
    audit(db, user, "idv_started", cid, s.id, _ip(request))
    db.commit()
    return idv.as_dict(s)


@router.get("/kyc/customers/{cid}/idv")
def list_idv(cid: str, user: User = Depends(require("compliance")), db: Session = Depends(get_db)):
    from . import idv
    from .models import IdvSession
    return {"connected": idv.connected(db), "provider": idv.cfg(db)["provider"],
            "sessions": [idv.as_dict(s) for s in db.scalars(select(IdvSession).where(IdvSession.customer_id == cid).order_by(IdvSession.created_at.desc()))]}


@router.post("/idv/callback", include_in_schema=False)
async def idv_callback(request: Request, db: Session = Depends(get_db)):
    """Called by the identity-verification vendor. No user session: the HMAC signature and timestamp authenticate it."""
    from . import idv
    from . import db as dbm
    dbm.scope(db, dbm.ALL)
    raw = await request.body()
    if len(raw) > 200_000 or not idv.verify_signature(raw, request.headers.get("x-idv-timestamp", ""), request.headers.get("x-idv-signature", "")):
        audit(db, None, "idv_callback_rejected", detail="bad or old signature", ip=_ip(request))
        db.commit()
        raise HTTPException(401, "Bad signature")
    try:
        out = idv.apply_callback(db, raw)
    except LookupError:
        raise HTTPException(404, "Unknown reference")
    except ValueError as e:
        raise HTTPException(422, str(e))
    db.add(AuditLog(username="idv-vendor", role="vendor", action="idv_result", target=out["reference"], detail=str(out)[:300], ip=_ip(request)))
    db.commit()
    return out


@router.post("/kyc/customers/{cid}/documents")
async def upload_document(cid: str, request: Request, doc_type: str = Form(...), mrz_text: str = Form(""), file: UploadFile = File(...),
                          user: User = Depends(require("compliance", "supervisor")), db: Session = Depends(get_db)):
    c = db.get(Customer, cid)
    if not c:
        raise HTTPException(404, "No such customer")
    try:
        d = kyc.process_document(db, c, doc_type, file.filename or "upload", await file.read(), user.username, mrz_text or None)
    except ValueError as e:
        _err(e)
    audit(db, user, "kyc_document_uploaded", cid, f"{doc_type} {d.id}", _ip(request))
    db.commit()
    return _doc(d)


@router.post("/kyc/documents/{did}/decision")
def document_decision(did: int, request: Request, decision: str = Body(...), note: str = Body(""), user: User = Depends(require("compliance")), db: Session = Depends(get_db)):
    d = db.get(KycDocument, did)
    if not d:
        raise HTTPException(404, "No such document")
    if decision not in ("accepted", "rejected"):
        raise HTTPException(422, "decision must be accepted or rejected")
    if decision == "accepted" and any(ch["result"] == "fail" for ch in d.checks) and len(note.strip()) < 10:
        raise HTTPException(422, "Some checks failed: explain why you accept it anyway")
    d.status = decision
    c = db.get(Customer, d.customer_id)
    if decision == "accepted" and d.expiry_date:
        c.kyc_expiry = d.expiry_date
        if d.doc_number:
            c.id_number = d.doc_number
    audit(db, user, f"kyc_document_{decision}", str(did), note[:300], _ip(request))
    db.commit()
    return _doc(d)


@router.get("/kyc/reviews")
def list_reviews(type: str | None = None, user: User = Depends(require("compliance")), db: Session = Depends(get_db)):
    q = select(KycReview).where(KycReview.status.in_(["open", "awaiting_second_approval"])).order_by(KycReview.due_date).limit(300)
    if type:
        q = q.where(KycReview.review_type == type)
    rows = []
    for r in db.scalars(q):
        c = db.get(Customer, r.customer_id)
        rows.append({**_review(r), "customer": c.full_name, "risk": c.risk_level})
    return rows


@router.post("/kyc/reviews/{rid}/checklist")
def tick(rid: int, index: int = Body(...), done: bool = Body(...), user: User = Depends(require("compliance")), db: Session = Depends(get_db)):
    r = db.get(KycReview, rid)
    if not r or not (0 <= index < len(r.checklist)):
        raise HTTPException(404, "Not found")
    items = [dict(i) for i in r.checklist]
    items[index].update(done=done, by=user.username, at=datetime.utcnow().isoformat(timespec="minutes"))
    r.checklist = items
    db.commit()
    return _review(r)


@router.post("/kyc/reviews/{rid}/decision")
def review_decision(rid: int, request: Request, decision: str = Body(...), note: str = Body(""), user: User = Depends(require("compliance")), db: Session = Depends(get_db)):
    r = db.get(KycReview, rid)
    if not r:
        raise HTTPException(404, "No such review")
    try:
        kyc.decide_review(db, r, decision, user.username, note)
    except (ValueError, PermissionError) as e:
        _err(e)
    audit(db, user, f"kyc_review_{r.status}", str(rid), note[:300], _ip(request))
    db.commit()
    return _review(r)


# ================================================================== Phase 2: AI
def _ai(db, user, prompt, payload):
    try:
        out = ai.run(db, user.username, prompt, payload)
    except ai.AiError as e:
        db.commit()
        raise HTTPException(503, f"AI unavailable: {e}")
    db.commit()
    return out


@router.post("/ai/copilot")
def copilot(transcript: list[dict] = Body(...), transfer_ref: str | None = Body(None), customer_id: str | None = Body(None),
            user: User = Depends(require("agent", "supervisor")), db: Session = Depends(get_db)):
    facts = []
    if transfer_ref:
        t = db.get(TransferSnapshot, transfer_ref)
        if t:
            facts.append({"id": "F1", "text": f"Transfer {t.ref}: status '{FACE.get(t.status, t.status)}', {t.amount_usd:,.2f} USD, last checked {t.last_checked_at:%d %b %H:%M} UTC."})
    if customer_id and db.get(Customer, customer_id):
        c = db.get(Customer, customer_id)
        facts.append({"id": "F2", "text": f"Customer account is {c.account_status}; KYC is {c.kyc_status.replace('_', ' ')}."})
    last = " ".join(m.get("text", "") for m in transcript[-3:])
    kn = [{"id": k["id"], "text": k["text"][:700], "doc": k["doc"]} for k in knowledge.search(db, last, user.role, 3)]
    return _ai(db, user, "copilot_v1", {"TRANSCRIPT": transcript[-20:], "FACTS": facts, "KNOWLEDGE": kn})


@router.post("/ai/summary")
def call_summary(transcript: list[dict] = Body(..., embed=True), user: User = Depends(require("agent", "supervisor")), db: Session = Depends(get_db)):
    return _ai(db, user, "summary_v1", {"TRANSCRIPT": transcript[-60:]})


def _investigation_facts(db: Session, cid: str) -> list[dict]:
    c = db.get(Customer, cid)
    if not c:
        raise HTTPException(404, "No such customer")
    f, n = [], 0

    def add(text):
        nonlocal n
        n += 1
        f.append({"id": f"F{n}", "text": text})
    add(f"Customer {c.id}, since {c.created_at:%Y-%m-%d}, sends from {c.country}, nationality {c.nationality}, occupation {c.occupation}, expected about {c.expected_monthly_usd or 0:,.0f} USD a month.")
    add(f"KYC {c.kyc_status}; account {c.account_status}; risk {c.risk_level} ({c.risk_score}); sanctions screening {c.sanctions_status}; PEP {c.pep_status}.")
    for h in db.scalars(select(ScreeningHit).where(ScreeningHit.customer_id == cid)):
        add(f"Screening {h.list_type} match {h.score} with {h.evidence.get('matched_name')} ({h.evidence.get('list')} {h.evidence.get('reference')}); status {h.status}.")
    for a in db.scalars(select(Alert).where(Alert.customer_id == cid)):
        add(f"{a.kind.upper()} alert {a.id} ({a.rule}, {a.severity}): {a.summary} Status {a.status}.")
    tot = db.execute(select(func.count(), func.coalesce(func.sum(TransferSnapshot.amount_usd), 0), func.count(func.distinct(TransferSnapshot.beneficiary_ref)))
                     .where(TransferSnapshot.customer_id == cid, TransferSnapshot.created_at >= datetime.utcnow() - timedelta(days=90))).one()
    add(f"Last 90 days: {tot[0]} transfers, {tot[1]:,.2f} USD, {tot[2]} different beneficiaries.")
    net = monitoring.network(db, cid)
    if len(net["customers"]) > 1:
        add(f"Linked to {len(net['customers']) - 1} other customer(s) through {len(net['shared'])} shared device/IP/beneficiary.")
    return f


@router.post("/ai/investigate/{cid}")
def investigate(cid: str, user: User = Depends(require("compliance")), db: Session = Depends(get_db)):
    facts = _investigation_facts(db, cid)
    out = _ai(db, user, "investigation_v1", {"FACTS": facts})
    out["facts_given"] = facts
    return out


@router.post("/ai/str-draft/{cid}")
def str_draft(cid: str, request: Request, user: User = Depends(require("compliance")), db: Session = Depends(get_db)):
    facts = _investigation_facts(db, cid)
    out = _ai(db, user, "str_draft_v1", {"FACTS": facts})
    out["facts_given"] = facts
    out["submission"] = "Only an authorised compliance officer can file a report with the regulator. This draft is not submitted anywhere."
    audit(db, user, "str_draft_generated", cid, ip=_ip(request))
    db.commit()
    return out


@router.get("/ai/log")
def ai_log(user: User = Depends(require("admin", "compliance")), db: Session = Depends(get_db)):
    rows = db.scalars(select(AiCallLog).order_by(AiCallLog.at.desc()).limit(300)).all()
    tot = db.execute(select(func.count(), func.coalesce(func.sum(AiCallLog.input_tokens), 0), func.coalesce(func.sum(AiCallLog.output_tokens), 0), func.avg(AiCallLog.latency_ms))).one()
    return {"totals": {"calls": tot[0], "input_tokens": tot[1], "output_tokens": tot[2], "avg_latency_ms": round(tot[3] or 0)},
            "calls": [{"at": r.at.isoformat(timespec="seconds"), "user": r.username, "purpose": r.purpose, "provider": r.provider, "model": r.model, "prompt": r.prompt_version,
                       "tokens": r.input_tokens + r.output_tokens, "latency_ms": r.latency_ms, "status": r.status, "detail": r.detail, "feedback": r.human_feedback} for r in rows]}


@router.post("/ai/log/{lid}/feedback")
def ai_feedback(lid: int, feedback: str = Body(..., embed=True), user: User = Depends(current_user), db: Session = Depends(get_db)):
    r = db.get(AiCallLog, lid)
    if not r or r.username != user.username:
        raise HTTPException(404, "Not found")
    if feedback not in ("accepted", "edited", "rejected"):
        raise HTTPException(422, "feedback must be accepted, edited or rejected")
    r.human_feedback = feedback
    db.commit()
    return {"ok": True}


# ================================================================== Phase 2: knowledge base
@router.post("/kb/ask")
def kb_ask(question: str = Body(..., embed=True, min_length=3, max_length=500), user: User = Depends(current_user), db: Session = Depends(get_db)):
    hits = knowledge.search(db, question, user.role, 4)
    if not hits:
        return {"answer": "", "not_found": True, "citations": [], "sources": [], "message": "No approved document covers this. Ask your supervisor."}
    out = _ai(db, user, "kb_answer_v1", {"QUESTION": question, "EXCERPTS": [{"id": h["id"], "text": h["text"]} for h in hits]})
    out["sources"] = [{k: h[k] for k in ("id", "doc", "version", "heading", "text", "approved_by")} for h in hits if h["id"] in out.get("citations", [])]
    return out


@router.get("/kb/docs")
def kb_docs(user: User = Depends(require("supervisor", "manager", "compliance", "admin")), db: Session = Depends(get_db)):
    return [{"id": d.id, "key": d.doc_key, "version": d.version, "title": d.title, "category": d.category, "status": d.status, "audience": d.audience,
             "expires_on": d.expires_on.isoformat() if d.expires_on else None, "created_by": d.created_by, "approved_by": d.approved_by, "body": d.body}
            for d in db.scalars(select(KnowledgeDoc).order_by(KnowledgeDoc.status, KnowledgeDoc.title, KnowledgeDoc.version.desc()))]


@router.post("/kb/docs")
async def kb_create(request: Request, title: str = Form(..., min_length=3, max_length=200), category: str = Form(...), audience: str = Form("staff"),
                    body: str = Form(""), expires_on: str = Form(""), doc_key: str = Form(""), file: UploadFile | None = File(None),
                    user: User = Depends(require("supervisor", "manager", "compliance", "admin")), db: Session = Depends(get_db)):
    text = body
    if file is not None and file.filename:
        raw = await file.read()
        if not file.filename.lower().endswith((".md", ".txt")):
            raise HTTPException(422, "Upload a .md or .txt file, or paste the text")
        text = raw.decode("utf-8-sig")
    if len(text.strip()) < 20:
        raise HTTPException(422, "The document needs some text")
    try:
        d = knowledge.create(db, title, category, text, user.username, audience, date.fromisoformat(expires_on) if expires_on else None, doc_key or None)
    except ValueError as e:
        _err(e)
    audit(db, user, "kb_draft_created", d.doc_key, f"v{d.version}", _ip(request))
    db.commit()
    return {"id": d.id, "version": d.version, "status": d.status}


@router.post("/kb/docs/{did}/approve")
def kb_approve(did: int, request: Request, user: User = Depends(require("manager", "compliance")), db: Session = Depends(get_db)):
    d = db.get(KnowledgeDoc, did)
    if not d:
        raise HTTPException(404, "Not found")
    try:
        knowledge.approve(db, d, user.username)
    except (ValueError, PermissionError) as e:
        _err(e)
    audit(db, user, "kb_approved", d.doc_key, f"v{d.version}", _ip(request))
    db.commit()
    return {"id": d.id, "status": d.status}


# ================================================================== Phase 6: analytics
@router.get("/analytics/staffing")
def staffing_api(weeks: int = Query(4, ge=1, le=12), service_level: float = Query(80, ge=50, le=99), answer_s: float = Query(20, ge=5, le=300),
                 shrinkage: float = Query(30, ge=0, le=60), user: User = Depends(require("manager", "supervisor")), db: Session = Depends(get_db)):
    from .regional import tz_name
    return staffing(db, weeks, service_level, answer_s, shrinkage, tz=tz_name(db))


@router.get("/analytics/forecast")
def forecast_api(days: int = Query(14, ge=1, le=28), weeks: int = Query(6, ge=2, le=12), service_level: float = Query(80, ge=50, le=99),
                 answer_s: float = Query(20, ge=5, le=300), shrinkage: float = Query(30, ge=0, le=60),
                 user: User = Depends(require("manager", "supervisor")), db: Session = Depends(get_db)):
    from .analytics import forecast
    from .regional import tz_name
    return forecast(db, days=days, weeks=weeks, target_pct=service_level, target_s=answer_s, shrinkage_pct=shrinkage, tz=tz_name(db))


@router.get("/analytics/segments")
def segments_api(user: User = Depends(require("manager", "compliance")), db: Session = Depends(get_db)):
    return segments(db)


@router.get("/report-schedules")
def list_schedules(user: User = Depends(require("manager", "compliance", "supervisor", "admin")), db: Session = Depends(get_db)):
    q = select(ReportSchedule).order_by(ReportSchedule.id)
    if user.role != "admin":
        q = q.where(ReportSchedule.owner == user.username)
    out = []
    for s in db.scalars(q):
        runs = db.scalars(select(ReportRun).where(ReportRun.schedule_id == s.id).order_by(ReportRun.at.desc()).limit(5)).all()
        out.append({"id": s.id, "report": s.report_id, "title": REPORTS[s.report_id].title if s.report_id in REPORTS else s.report_id, "frequency": s.frequency, "hour": s.hour_local,
                    "weekday": s.weekday, "recipients": s.recipients, "active": s.active, "next_run": s.next_run_at.isoformat(timespec="minutes") if s.next_run_at else None,
                    "runs": [{"id": r.id, "at": r.at.isoformat(timespec="minutes"), "rows": r.rows, "delivery": r.delivery} for r in runs]})
    return out


@router.post("/report-schedules")
def add_schedule(request: Request, report_id: str = Body(...), frequency: str = Body(...), hour_local: int = Body(7, ge=0, le=23), weekday: int | None = Body(None, ge=0, le=6),
                 recipients: str = Body(..., min_length=3, max_length=400), params: dict = Body({}), user: User = Depends(require("manager", "compliance", "supervisor")), db: Session = Depends(get_db)):
    r = REPORTS.get(report_id)
    if not r or user.role not in r.roles:
        raise HTTPException(403, "You can't schedule this report")
    if frequency not in ("daily", "weekly", "monthly"):
        raise HTTPException(422, "frequency must be daily, weekly or monthly")
    keep = {k: v for k, v in params.items() if k in r.params and k not in ("from", "to")}
    if params.get("format") in ("csv", "xlsx", "pdf", "all"):
        keep["format"] = params["format"]                      # 8.4.7: which branded files go with the email
    s = ReportSchedule(report_id=report_id, params=keep, frequency=frequency, hour_local=hour_local,
                       weekday=weekday, recipients=recipients, owner=user.username, owner_role=user.role)
    from .regional import tz_name
    s.next_run_at = next_run(s, datetime.utcnow(), tz_name(db))
    db.add(s)
    audit(db, user, "report_scheduled", report_id, f"{frequency} {recipients}", _ip(request))
    db.commit()
    return {"id": s.id, "next_run": s.next_run_at.isoformat(timespec="minutes")}


@router.post("/report-schedules/{sid}/delete")
def del_schedule(sid: int, request: Request, user: User = Depends(require("manager", "compliance", "supervisor", "admin")), db: Session = Depends(get_db)):
    s = db.get(ReportSchedule, sid)
    if not s or (s.owner != user.username and user.role != "admin"):
        raise HTTPException(404, "Not found")
    s.active = False
    audit(db, user, "report_schedule_stopped", str(sid), ip=_ip(request))
    db.commit()
    return {"ok": True}


@router.get("/report-runs/{rid}.csv")
def run_csv(rid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    r = db.get(ReportRun, rid)
    s = db.get(ReportSchedule, r.schedule_id) if r and r.schedule_id else None
    if not r or not s or (s.owner != user.username and user.role != "admin"):
        raise HTTPException(404, "Not found")
    return Response("﻿" + r.csv, media_type="text/csv; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="{r.report_id}_{r.at:%Y%m%d}.csv"'})


# ================================================================== settings
EDITORS = {"aml": {"compliance", "admin"}, "screening": {"compliance", "admin"}, "risk": {"compliance", "admin"}, "fraud": {"compliance", "admin"}, "kyc": {"compliance", "admin"},
           "ai": {"admin"}, "ivr": {"admin", "manager"}, "sla": {"admin", "manager"}, "routing": {"admin", "manager"}, "workspace": {"admin", "manager"}, "telephony": {"admin"}, "reports": {"admin"},
           "adverse_media": {"compliance", "admin"}, "speech": {"admin"}, "id_verification": {"admin", "compliance"}}


@router.get("/settings/{key}")
def get_setting(key: str, user: User = Depends(require("compliance", "admin", "manager")), db: Session = Depends(get_db)):
    if key not in EDITORS:
        raise HTTPException(404, "Unknown setting")
    return {"key": key, "value": settings_store.get(db, key), "can_edit": user.role in EDITORS[key]}


@router.post("/sla/preview")
def sla_preview(opened_at: str = Body(..., embed=True), priority: dict = Body(..., embed=True), calendar: dict | None = Body(None, embed=True),
                user: User = Depends(require("admin", "manager", "supervisor")), db: Session = Depends(get_db)):
    """The SLA clock for a case opened at `opened_at` (an instant: ISO 8601 with Z or an offset), computed by the same engine as
    real cases. `calendar` (optional) previews unsaved working-calendar changes. Times come back as UTC instants; the page shows
    them in the viewer's zone, the calendar's zone and UTC."""
    from zoneinfo import ZoneInfo
    from . import sla as S
    try:
        t = datetime.fromisoformat(opened_at.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(422, "opened_at: an ISO 8601 time with its zone, e.g. 2026-12-24T09:30:00Z")
    if t.tzinfo is None:
        raise HTTPException(422, "opened_at must say its zone (Z or +03:00): a time without a zone means different moments in different places")
    try:
        p = {"response_h": float(priority["response_h"]), "days": float(priority["days"]), "escalate_pct": float(priority["escalate_pct"]),
             "clock": priority["clock"] if priority.get("clock") in ("business", "24x7") else "business"}
        if not (0 <= p["response_h"] <= 1000 and 0 < p["days"] <= 365 and 0 <= p["escalate_pct"] <= 100):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise HTTPException(422, "priority: response_h (hours), days (1-365), escalate_pct (0-100) and clock (business or 24x7)")
    cal = settings_store.get(db, "sla")["calendar"]
    if calendar:
        try:
            cal = S.check_calendar({**cal, **calendar})
        except ValueError as e:
            raise HTTPException(422, str(e))
    zone = (cal.get("timezone") or "").strip() or S.zone_name(db)
    tz = ZoneInfo(zone)
    d = S.compute(p, t.astimezone(timezone.utc).replace(tzinfo=None), cal, tz)
    z = lambda x: x.isoformat(timespec="seconds") + "Z"
    return {"zone": zone, "opened_at": z(t.astimezone(timezone.utc).replace(tzinfo=None)), "first_response_by": z(d["first_response_by"]),
            "escalate_at": z(d["escalate_at"]), "due": z(d["due"]), "hours_per_day": S.day_hours(cal), "clock": p["clock"],
            "open_now": S.is_open(datetime.utcnow(), cal, tz)}


@router.post("/settings/{key}")
def put_setting(key: str, request: Request, value: dict = Body(..., embed=True), user: User = Depends(require("compliance", "admin", "manager")), db: Session = Depends(get_db)):
    if key not in EDITORS or user.role not in EDITORS[key]:
        raise HTTPException(403, "Your role can't change this setting")
    base = settings_store.DEFAULTS[key]
    for k, v in value.items():
        if k not in base:
            raise HTTPException(422, f"Unknown field {k}")
        if type(base[k]) in (int, float) and not isinstance(v, (int, float)) or type(base[k]) in (list, dict, bool, str) and not isinstance(v, type(base[k])):
            raise HTTPException(422, f"{k} must be {type(base[k]).__name__}")
    if key == "ai" and value.get("provider") not in (None, "test", "anthropic"):
        raise HTTPException(422, "provider must be test or anthropic")
    if key == "sla" and "calendar" in value:
        from .sla import check_calendar
        try:
            value = {**value, "calendar": check_calendar({**settings_store.get(db, "sla")["calendar"], **value["calendar"]})}
        except ValueError as e:
            raise HTTPException(422, str(e))
    old = settings_store.get(db, key)
    settings_store.put(db, key, value, user.username)
    audit(db, user, "setting_changed", key, "; ".join(f"{k}: {old.get(k)!r} -> {v!r}" for k, v in value.items())[:1000], _ip(request))
    db.commit()
    return {"key": key, "value": settings_store.get(db, key)}
