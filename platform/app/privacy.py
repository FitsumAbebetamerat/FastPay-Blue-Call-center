"""9.2: data protection: customers' requests about their personal data, legal holds, and the record of processing.

Requests (Personal Data Protection Proclamation No. 1321/2024; deadlines are settings, to be confirmed by FastPay's lawyers)
  received -> verified (identity checked and how) -> in_progress -> waiting_approval (four eyes) -> completed | refused
  access / portability   a copy of the customer's data (JSON, encrypted on the server, downloaded by staff and handed over
                         safely). Data kept for anti-money-laundering and fraud work is left out: telling a customer about it
                         could tip them off, and the law allows it to be withheld (each exclusion is listed in the request).
  correction             the changes are prepared by one person and applied by another
  deletion               what the law lets FastPay erase is erased (marketing stops, survey answers and web chats go); records
                         FastPay must keep (KYC, transfers, cases: AML_KEEP_YEARS) stay, and the request says until when. A
                         customer with nothing FastPay must keep is anonymised.
  objection              marketing and profiling for marketing stop (do-not-call for marketing, consents withdrawn)
Legal holds
  customer, case, conversation or call: kept whatever the retention rules say, until a hold is released.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
from datetime import datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from . import settings_store
from .models import (Call, Case, CaseNote, ChannelMessage, Consent, Conversation, CrmFile, Customer, CustomerContact, DataRequest, DoNotCall,
                     LegalHold, SurveyInvite)

KINDS = {"access": "A copy of my data", "correction": "Correct my data", "deletion": "Delete my data", "objection": "Stop using my data for marketing",
         "portability": "My data to take elsewhere"}
COMPLIANCE_CASES = ("Sanctions alerts", "AML alerts", "PEP reviews", "Enhanced Due Diligence", "Fraud investigations", "Regulatory inquiries")
HIDDEN_FIELD = re.compile(r"risk|screen|pep|sanction|aml|fraud|watch|adverse|edd|tenant_id|merged_into|relationship_officer|disabled_reason|next_action|owner_team", re.I)
CORRECTABLE = {"full_name": 120, "title": 16, "phone": 30, "language": 20, "country": 2}


class Refused(Exception):
    pass


def cfg(db: Session) -> dict:
    return settings_store.get(db, "privacy")


def _log(r: DataRequest, by: str, what: str) -> None:
    r.history = (r.history or []) + [{"at": datetime.utcnow().isoformat(timespec="seconds"), "by": by, "what": what}]


# ---------------------------------------------------------------- requests
def receive(db: Session, kind: str, by: str, customer_id: str | None, requester: str | None, details: str | None, channel: str,
            corrections: dict | None = None) -> DataRequest:
    if kind not in KINDS:
        raise Refused(f"Kind: {', '.join(KINDS)}")
    if customer_id and db.get(Customer, customer_id) is None:
        raise Refused("No such customer")
    if not customer_id and not (requester or "").strip():
        raise Refused("Who is asking? Pick the customer or write their name")
    if kind == "correction":
        corrections = check_corrections(corrections or {})
    now = datetime.utcnow()
    r = DataRequest(id="DSR-" + secrets.token_hex(3).upper(), kind=kind, customer_id=customer_id, requester=(requester or "").strip()[:120] or None,
                    details=(details or "").strip()[:4000] or None, channel=channel if channel in ("phone", "email", "branch", "letter", "app", "web", "chat") else "phone",
                    corrections=corrections, received_at=now, due_at=now + timedelta(days=int(cfg(db)["response_days"])), assignee=by, history=[])
    _log(r, by, f"received ({KINDS[kind]})")
    db.add(r)
    db.flush()
    from . import updates
    updates.post(db, "privacy", f"Data request {r.id}: {KINDS[kind]}", f"Answer by {r.due_at:%d %b %Y}.", roles=("compliance",), link=f"/privacy#req={r.id}", ref=r.id)
    return r


def check_corrections(c: dict) -> dict:
    out = {}
    for k, v in (c or {}).items():
        if k not in CORRECTABLE:
            raise Refused(f"“{k}” can't be corrected here (correctable: {', '.join(CORRECTABLE)}); KYC details go through a KYC review")
        v = str(v or "").strip()
        if not 1 <= len(v) <= CORRECTABLE[k]:
            raise Refused(f"{k}: 1-{CORRECTABLE[k]} characters")
        if k == "phone" and not re.fullmatch(r"\+?\d[\d ]{6,20}", v):
            raise Refused("Phone: an international number")
        if k == "country" and not re.fullmatch(r"[A-Z]{2}", v.upper()):
            raise Refused("Country: two letters, e.g. ET")
        out[k] = v.upper() if k == "country" else v
    if not out:
        raise Refused("Say what to correct")
    return out


def verify(db: Session, r: DataRequest, by: str, how: str, customer_id: str | None) -> None:
    if r.status not in ("received",):
        raise Refused("Already verified")
    how = (how or "").strip()
    if len(how) < 5:
        raise Refused("Say how the person's identity was checked (e.g. 'call-back to registered number + date of birth')")
    if customer_id:
        if db.get(Customer, customer_id) is None:
            raise Refused("No such customer")
        r.customer_id = customer_id
    if not r.customer_id:
        raise Refused("Link the request to the customer record first")
    r.status, r.verified_by, r.verified_how = "verified", by, how[:200]
    _log(r, by, f"identity verified: {how[:120]}")


def extend(db: Session, r: DataRequest, by: str, reason: str) -> None:
    if r.status in ("completed", "refused"):
        raise Refused("This request is closed")
    if any("extended" in h["what"] for h in r.history or []):
        raise Refused("The deadline can be extended once")
    if len((reason or "").strip()) < 10:
        raise Refused("Give the reason (it is told to the customer)")
    r.due_at += timedelta(days=int(cfg(db)["extension_days"]))
    _log(r, by, f"deadline extended to {r.due_at:%d %b %Y}: {reason.strip()[:200]}")


def held_customers(db: Session) -> set[str]:
    return set(db.scalars(select(LegalHold.ref).where(LegalHold.scope == "customer", LegalHold.released_at.is_(None))))


def held(db: Session, scope: str, ref: str) -> bool:
    return bool(db.scalar(select(LegalHold.id).where(LegalHold.scope == scope, LegalHold.ref == str(ref), LegalHold.released_at.is_(None)).limit(1)))


def export(db: Session, cust: Customer) -> tuple[dict, list[str]]:
    """Everything FastCC holds about the customer that may be given to them, and what was left out (and why)."""
    left_out = []
    prof = {}
    hidden = []
    for col in Customer.__table__.columns:
        if HIDDEN_FIELD.search(col.name):
            if col.name not in ("tenant_id", "merged_into", "relationship_officer_id"):
                hidden.append(col.name)
            continue
        v = getattr(cust, col.name)
        prof[col.name] = v.isoformat() if hasattr(v, "isoformat") else v
    if hidden:
        left_out.append(f"{len(hidden)} profile fields used for anti-money-laundering, fraud or internal case work ({', '.join(hidden)})")
    out = {"generated_at": datetime.utcnow().isoformat(timespec="seconds") + "Z", "controller": cfg(db)["controller"], "customer": prof}
    out["contacts"] = [{"kind": c.kind, "value": c.value, "label": c.label, "primary": c.is_primary} for c in db.scalars(select(CustomerContact).where(CustomerContact.customer_id == cust.id))]
    cases = []
    for c in db.scalars(select(Case).where(Case.customer_id == cust.id)):
        if c.category in COMPLIANCE_CASES:
            continue
        notes = [{"at": n.at.isoformat(timespec="minutes"), "text": n.text} for n in db.scalars(select(CaseNote).where(CaseNote.case_id == c.id))
                 if n.kind in ("note", "status")]
        cases.append({"id": c.id, "category": c.category, "subject": c.subject, "status": c.status, "opened_at": c.opened_at.isoformat(timespec="minutes"),
                      "resolved_at": c.resolved_at.isoformat(timespec="minutes") if c.resolved_at else None, "notes": notes})
    if db.scalar(select(Case.id).where(Case.customer_id == cust.id, Case.category.in_(COMPLIANCE_CASES)).limit(1)):
        left_out.append("some cases (anti-money-laundering / fraud work)")
    out["cases"] = cases
    out["calls"] = [{"at": c.started_at.isoformat(timespec="minutes"), "direction": c.direction, "reason": c.intent, "waited_s": c.wait_s, "talked_s": c.handle_s,
                     "outcome": c.disposition, "your_rating": c.csat, "summary": c.summary, "transcript": c.transcript, "recorded": bool(c.recording and not c.recording_purged_at)}
                    for c in db.scalars(select(Call).where(Call.customer_id == cust.id).order_by(Call.started_at))]
    convs = []
    for cv in db.scalars(select(Conversation).where(Conversation.customer_id == cust.id).order_by(Conversation.created_at)):
        convs.append({"channel": cv.channel, "started": cv.created_at.isoformat(timespec="minutes"), "subject": cv.subject,
                      "messages": [{"at": m.created_at.isoformat(timespec="seconds"), "from": "you" if m.direction == "in" else "FastPay", "text": m.body}
                                   for m in db.scalars(select(ChannelMessage).where(ChannelMessage.conversation_id == cv.id, ChannelMessage.direction.in_(("in", "out")))
                                                       .order_by(ChannelMessage.created_at))]})
    out["conversations"] = convs
    out["surveys"] = [{"at": s.answered_at.isoformat(timespec="minutes"), "rating": s.rating, "comment": s.comment}
                      for s in db.scalars(select(SurveyInvite).where(SurveyInvite.customer_id == cust.id, SurveyInvite.status == "answered"))]
    out["consents"] = [{"purpose": c.purpose, "channel": c.channel, "status": c.status, "at": c.at.isoformat(timespec="minutes"), "source": c.source}
                       for c in db.scalars(select(Consent).where(Consent.customer_id == cust.id))]
    out["documents"] = [{"name": f.filename, "type": f.doc_type or f.kind, "uploaded": f.uploaded_at.isoformat(timespec="minutes")}
                        for f in db.scalars(select(CrmFile).where(CrmFile.customer_id == cust.id, CrmFile.deleted_at.is_(None), CrmFile.kind != "export"))]
    if left_out:
        out["not_included"] = "Some information is kept for legal duties (anti-money-laundering and fraud prevention) and is not included."
    return out, left_out


def prepare(db: Session, r: DataRequest, by: str) -> None:
    """Do the work up to the point a second person approves it (access: the copy; others: nothing changes until approval)."""
    if r.status not in ("verified", "in_progress"):
        raise Refused("Verify the person's identity first" if r.status == "received" else "This request is past that step")
    cust = db.get(Customer, r.customer_id)
    if r.kind in ("access", "portability"):
        from .crm import folder
        from .recordings import encrypt
        data, left = export(db, cust)
        raw = json.dumps(data, ensure_ascii=False, indent=1, default=str).encode()
        fid = secrets.token_hex(16)
        (folder() / fid).write_bytes(encrypt(raw))
        db.add(CrmFile(id=fid, customer_id=cust.id, kind="export", filename=f"{r.id}-{cust.id}.json", content_type="application/json", size=len(raw),
                       sha256=hashlib.sha256(raw).hexdigest(), uploaded_by=by, note=f"copy for data request {r.id}"))
        r.export_file = fid
        _log(r, by, f"copy prepared ({len(raw)} bytes)" + (f"; left out: {'; '.join(left)}" if left else ""))
    else:
        _log(r, by, "prepared: " + plan(db, r))
    r.status, r.prepared_by = ("waiting_approval" if cfg(db)["four_eyes"] else "in_progress"), by


def plan(db: Session, r: DataRequest) -> str:
    cust = db.get(Customer, r.customer_id)
    if r.kind == "correction":
        return "; ".join(f"{k}: {getattr(cust, k)!r} -> {v!r}" for k, v in (r.corrections or {}).items())
    if r.kind == "objection":
        return "marketing stopped on every channel; marketing consents withdrawn"
    if r.kind == "deletion":
        keep = obligations(db, cust)
        return ("anonymise the customer completely" if not keep else
                "erase survey answers, web and app chats, contacts that aren't the main phone; stop marketing; keep " + ", ".join(keep)
                + f" until the legal period ends ({cfg(db)['aml_keep_years']} years)")
    return "copy of the data"


def obligations(db: Session, cust: Customer) -> list[str]:
    keep = []
    if cust.kyc_status:
        keep.append("identity (KYC) records")
    from .models import TransferSnapshot
    if db.scalar(select(TransferSnapshot.ref).where(TransferSnapshot.customer_id == cust.id).limit(1)):
        keep.append("transfer records")
    if db.scalar(select(Case.id).where(Case.customer_id == cust.id).limit(1)):
        keep.append("cases")
    if held(db, "customer", cust.id):
        keep.append("everything (legal hold)")
    return keep


def approve(db: Session, r: DataRequest, by: str, outcome: str) -> None:
    if r.status not in ("waiting_approval", "in_progress"):
        raise Refused("Nothing waiting for approval")
    if cfg(db)["four_eyes"] and by == r.prepared_by:
        raise Refused("A second person approves (four eyes)")
    cust = db.get(Customer, r.customer_id)
    from . import updates
    if r.kind == "correction":
        for k, v in (r.corrections or {}).items():
            old = getattr(cust, k)
            setattr(cust, k, v)
            updates.customer_change(db, cust.id, k, old, v, by=by)
    elif r.kind in ("objection", "deletion"):
        _stop_marketing(db, cust, by, r.id)
        if r.kind == "deletion":
            _erase(db, cust, full=not obligations(db, cust))
    r.status, r.outcome, r.closed_at, r.closed_by = "completed", (outcome or "").strip()[:4000] or plan(db, r), datetime.utcnow(), by
    _log(r, by, "approved and completed")


def _stop_marketing(db: Session, cust: Customer, by: str, ref: str) -> None:
    for c in db.scalars(select(Consent).where(Consent.customer_id == cust.id, Consent.purpose == "marketing", Consent.status == "granted")):
        db.add(Consent(customer_id=cust.id, digits=c.digits, purpose="marketing", channel=c.channel, status="withdrawn", source=f"data request {ref}", by=by))
    d = re.sub(r"\D", "", cust.phone or "")
    if d and not db.scalar(select(DoNotCall.id).where(DoNotCall.digits == d, DoNotCall.scope.in_(("all", "marketing")))):
        db.add(DoNotCall(digits=d, scope="marketing", reason=f"data request {ref}", source="customer_request", added_by=by))


def _erase(db: Session, cust: Customer, full: bool) -> None:
    for s in db.scalars(select(SurveyInvite).where(SurveyInvite.customer_id == cust.id)):
        db.delete(s)
    for cv in db.scalars(select(Conversation).where(Conversation.customer_id == cust.id, Conversation.channel.in_(("webchat", "appchat") if not full else
                                                                                                             ("webchat", "appchat", "whatsapp", "telegram", "email", "sms")))):
        for m in db.scalars(select(ChannelMessage).where(ChannelMessage.conversation_id == cv.id)):
            db.delete(m)
        db.delete(cv)
    for c in db.scalars(select(CustomerContact).where(CustomerContact.customer_id == cust.id)):
        if full or not c.is_primary:
            db.delete(c)
    if full:
        for c in db.scalars(select(Call).where(Call.customer_id == cust.id)):
            c.transcript = c.summary = None
            c.caller = None
        cust.full_name, cust.phone, cust.title = "Erased customer", "", None


def refuse(db: Session, r: DataRequest, by: str, reason: str) -> None:
    if r.status in ("completed", "refused"):
        raise Refused("This request is closed")
    if len((reason or "").strip()) < 10:
        raise Refused("Give the reason (the customer is told, and may complain to the regulator)")
    r.status, r.refusal_reason, r.closed_at, r.closed_by = "refused", reason.strip()[:2000], datetime.utcnow(), by
    _log(r, by, "refused")


def as_dict(db: Session, r: DataRequest) -> dict:
    cust = db.get(Customer, r.customer_id) if r.customer_id else None
    now = datetime.utcnow()
    return {"id": r.id, "kind": r.kind, "kind_label": KINDS.get(r.kind, r.kind), "customer_id": r.customer_id, "customer": cust.full_name if cust else None,
            "requester": r.requester, "channel": r.channel, "details": r.details, "corrections": r.corrections, "status": r.status,
            "received_at": r.received_at.isoformat(timespec="minutes"), "due_at": r.due_at.isoformat(timespec="minutes"),
            "days_left": (r.due_at - now).days if r.status not in ("completed", "refused") else None,
            "overdue": r.status not in ("completed", "refused") and now > r.due_at, "verified_by": r.verified_by, "verified_how": r.verified_how,
            "prepared_by": r.prepared_by, "outcome": r.outcome, "refusal_reason": r.refusal_reason, "has_export": bool(r.export_file),
            "plan": plan(db, r) if r.customer_id and r.status in ("verified", "in_progress", "waiting_approval") else None,
            "history": r.history or [], "closed_at": r.closed_at.isoformat(timespec="minutes") if r.closed_at else None}


def due_alerts(db: Session) -> int:
    """Jobs: requests 5 days from their deadline, and late ones, are raised for compliance (once a day each)."""
    from . import updates
    now, n = datetime.utcnow(), 0
    for r in db.scalars(select(DataRequest).where(DataRequest.status.notin_(("completed", "refused")))):
        left = (r.due_at - now).days
        from .models import Notice
        if (left < 0 or left == 5) and not db.scalar(select(Notice.id).where(Notice.ref == f"{r.id}:{now:%Y%m%d}").limit(1)):
            updates.post(db, "privacy", f"Data request {r.id} is {'late' if left < 0 else 'due in 5 days'}", f"{KINDS[r.kind]}: answer by {r.due_at:%d %b %Y}.",
                         roles=("compliance", "admin"), severity="warning" if left < 0 else "info", link=f"/privacy#req={r.id}",
                         ref=f"{r.id}:{now:%Y%m%d}")
            n += 1
    return n


# ---------------------------------------------------------------- holds
def hold(db: Session, scope: str, ref: str, reason: str, by: str) -> LegalHold:
    if scope not in ("customer", "case", "conversation", "call"):
        raise Refused("Hold: customer, case, conversation or call")
    model = {"customer": Customer, "case": Case, "conversation": Conversation, "call": Call}[scope]
    key = int(ref) if scope == "call" and str(ref).isdigit() else ref
    if db.get(model, key) is None:
        raise Refused(f"No such {scope}")
    if len((reason or "").strip()) < 5:
        raise Refused("Give the reason (e.g. the court order or investigation)")
    if held(db, scope, str(ref)):
        raise Refused("Already on hold")
    h = LegalHold(scope=scope, ref=str(ref), reason=reason.strip()[:300], by=by)
    db.add(h)
    if scope == "call":
        from .models import Recording
        rec = db.scalar(select(Recording).where(Recording.call_id == key))
        if rec is not None:
            rec.legal_hold, rec.hold_reason, rec.hold_by, rec.hold_at = True, h.reason, by, datetime.utcnow()
    db.flush()
    return h


def release(db: Session, h: LegalHold, by: str) -> None:
    if h.released_at:
        raise Refused("Already released")
    h.released_at, h.released_by = datetime.utcnow(), by


# ---------------------------------------------------------------- record of processing (for the legal review)
def register(db: Session) -> list[dict]:
    from . import integrations
    ret = settings_store.get(db, "retention")
    rec_days = settings_store.get(db, "telephony").get("recording_retention_days") or 0
    msg_days = settings_store.get(db, "messaging").get("retention_days") or 0
    ic = integrations.cfg(db)
    ai_on = bool((ic.get("ai") or {}).get("provider") not in (None, "", "none", "off", "test"))
    sms_on = bool((ic.get("sms") or {}).get("provider") not in (None, "", "none", "off"))
    d = lambda n: "for ever" if not n else f"{n} days ({round(int(n) / 365, 1)} years)"  # noqa: E731
    p = settings_store.get(db, "privacy")
    return [
        {"data": "Customer profile and contacts", "purpose": "Serving the customer, identifying callers", "basis": "Contract; legal duty (KYC)", "kept": f"While a customer, then {p['aml_keep_years']} years (AML)", "where": "FastCC database (this server)", "shared": "FastPay Connect (read only)"},
        {"data": "Identity documents and KYC decisions", "purpose": "Know-your-customer checks", "basis": "Legal duty", "kept": f"{p['aml_keep_years']} years after the relationship ends", "where": "FastCC database, encrypted files", "shared": "Identity verification provider (if set up)"},
        {"data": "Screening and anti-money-laundering alerts", "purpose": "Sanctions, PEP, AML and fraud checks", "basis": "Legal duty", "kept": f"{p['aml_keep_years']} years", "where": "FastCC database", "shared": "Adverse-media provider (if set up); never told to the customer"},
        {"data": "Call recordings", "purpose": "Quality, disputes, training", "basis": "Legitimate interest; notice at the start of the call", "kept": d(rec_days), "where": "Phone server, encrypted (AES-256)", "shared": "-"},
        {"data": "Call transcripts and summaries", "purpose": "Service, quality", "basis": "Legitimate interest", "kept": d(ret["call_transcripts"]), "where": "FastCC database", "shared": "Speech and AI providers when switched on" if ai_on else "-"},
        {"data": "Messages (WhatsApp, Telegram, e-mail, SMS, web and app chat)", "purpose": "Answering the customer", "basis": "Contract", "kept": d(ret["conversations"]), "where": "FastCC database, encrypted attachments", "shared": "Meta / Telegram / e-mail / SMS provider as carriers"},
        {"data": "Satisfaction survey answers", "purpose": "Improving the service", "basis": "Legitimate interest", "kept": d(ret["survey_answers"]), "where": "FastCC database", "shared": "SMS provider (sending)" if sms_on else "-"},
        {"data": "Cases and notes", "purpose": "Resolving requests and complaints", "basis": "Contract; legal duty", "kept": d(ret["closed_cases"]) + " after closing", "where": "FastCC database", "shared": "-"},
        {"data": "Marketing consents and do-not-call", "purpose": "Respecting the customer's choices", "basis": "Consent", "kept": "For as long as it applies", "where": "FastCC database", "shared": "-"},
        {"data": "Staff messages and meeting attendance", "purpose": "Internal work", "basis": "Legitimate interest (employment)", "kept": f"{d(msg_days)} / {d(ret['meeting_attendance'])}", "where": "FastCC server", "shared": "-"},
        {"data": "Quality evaluations, leave and shifts", "purpose": "Managing staff", "basis": "Employment", "kept": f"{d(ret['quality'])} / {d(ret['leave_and_swaps'])}", "where": "FastCC database", "shared": "-"},
        {"data": "Audit log", "purpose": "Security and accountability", "basis": "Legal duty; legitimate interest", "kept": "Append-only; removed only by the database owner", "where": "FastCC database", "shared": "-"},
        {"data": "AI assistance", "purpose": "Suggested replies, summaries", "basis": "Legitimate interest", "kept": "Not kept by FastCC beyond the conversation", "where": "-", "shared": "AI provider (Anthropic Claude) with personal data masked" if ai_on else "Off"},
    ]
