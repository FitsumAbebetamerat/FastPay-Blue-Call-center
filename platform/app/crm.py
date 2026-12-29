"""8.9 CRM core: the case lifecycle, contacts, search by any reference, duplicates and controlled merging (with undo),
documents and attachments (encrypted), and one timeline of everything that happened with a customer.

FastCC never moves money: wallet and transaction information is read from FastPay's systems (customer_api) and shown.
"""
from __future__ import annotations

import hashlib
import os
import re
import secrets
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from . import settings_store
from .models import (Call, Callback, CampaignContact, Case, CaseNote, Consent, Conversation, CrmFile, Customer, CustomerContact, CustomerEvent,
                     CustomerMerge, IdvSession, KycDocument, KycReview, RiskAssessment, ScreeningHit, TransferSnapshot, User)

# ------------------------------------------------------------------ case lifecycle
STATUSES = {
    "new": "New", "open": "Open", "assigned": "Assigned", "in_progress": "In progress", "pending_customer": "Pending customer",
    "pending_third_party": "Pending third party", "escalated": "Escalated", "resolved": "Resolved", "closed": "Closed", "reopened": "Reopened",
}
ALIASES = {"waiting_customer": "pending_customer"}
WORKING = ("open", "assigned", "in_progress", "pending_customer", "pending_third_party", "escalated", "reopened")
NEXT = {
    "new": {"open", "assigned", "in_progress", "pending_customer", "pending_third_party", "escalated", "resolved", "closed"},
    "open": {"assigned", "in_progress", "pending_customer", "pending_third_party", "escalated", "resolved", "closed"},
    "assigned": {"in_progress", "pending_customer", "pending_third_party", "escalated", "resolved", "closed"},
    "in_progress": {"assigned", "pending_customer", "pending_third_party", "escalated", "resolved", "closed"},
    "pending_customer": {"in_progress", "assigned", "escalated", "resolved", "closed"},
    "pending_third_party": {"in_progress", "assigned", "escalated", "resolved", "closed"},
    "escalated": {"in_progress", "assigned", "pending_customer", "pending_third_party", "resolved", "closed"},
    "reopened": {"assigned", "in_progress", "pending_customer", "pending_third_party", "escalated", "resolved", "closed"},
    "resolved": {"closed", "reopened"},
    "closed": {"reopened"},
}
COMPLIANCE_CATEGORIES = ("Sanctions alerts", "AML alerts", "PEP reviews", "Enhanced Due Diligence", "Fraud investigations", "Regulatory inquiries")


class Refused(Exception):
    pass


def cfg(db: Session) -> dict:
    return settings_store.get(db, "crm")


def initial_status(assignee_id: int | None) -> str:
    return "assigned" if assignee_id else "new"


def change_status(db: Session, c: Case, status: str, by: User, note: str = "", resolution_code: str | None = None) -> Case:
    """Move a case to another status, with the rules people expect (every move is a note on the case)."""
    from . import roles
    status = ALIASES.get(status, status)
    if status not in STATUSES:
        raise Refused(f"Unknown status. Statuses: {', '.join(STATUSES)}")
    cur = ALIASES.get(c.status, c.status)
    if status == cur:
        return c
    if status not in NEXT.get(cur, set()):
        raise Refused(f"A {STATUSES.get(cur, cur).lower()} case can't go to {STATUSES[status].lower()}. Possible: "
                      + ", ".join(STATUSES[s] for s in sorted(NEXT.get(cur, ()))))
    note = (note or "").strip()
    if status in ("resolved", "closed"):
        if c.category in COMPLIANCE_CATEGORIES and roles.profile(by)["base"] != "compliance":
            raise Refused("Only compliance can close this case")
        if status == "resolved" or not c.resolution:
            if len(note) < 5:
                raise Refused("Write how it was resolved")
            c.resolution = note[:4000]
        codes = cfg(db)["resolution_codes"]
        if resolution_code:
            if resolution_code not in codes:
                raise Refused(f"Resolution: one of {', '.join(codes)}")
            c.resolution_code = resolution_code
        c.resolved_at = c.resolved_at or datetime.utcnow()
        if status == "closed":
            c.closed_at = datetime.utcnow()
    if status == "reopened":
        days = int(cfg(db)["reopen_days"])
        when = c.closed_at or c.resolved_at
        if when and datetime.utcnow() - when > timedelta(days=days) and roles.profile(by)["base"] not in ("supervisor", "manager", "compliance", "admin"):
            raise Refused(f"Closed more than {days} days ago: a supervisor can reopen it, or open a new case")
        if len(note) < 5:
            raise Refused("Say why the case is reopened")
        c.resolved_at = c.closed_at = None
        c.reopened_count = (c.reopened_count or 0) + 1
        from .sla import deadlines
        c.due_at = deadlines(db, c.priority, datetime.utcnow())["due"]      # a fresh clock from the moment it is reopened
    if status == "assigned" and not c.assignee_id:
        raise Refused("Assign it to someone first")
    c.status = status
    responded(c, by)
    db.add(CaseNote(case_id=c.id, author=by.username, kind="status", text=f"Status → {STATUSES[status]}. {note}".strip()[:4000]))
    return c


def responded(c: Case, by: User | None) -> None:
    """The first time a person (not the system, not the one who opened it) acts on a case: the first response."""
    if c.first_response_at is None and by is not None and by.username not in ("system", c.created_by or ""):
        c.first_response_at = datetime.utcnow()


def assign(db: Session, c: Case, to: User | None, by: User, note: str = "") -> Case:
    old = c.assignee_id
    c.assignee_id = to.id if to else None
    if to and ALIASES.get(c.status, c.status) in ("new", "open", "reopened"):
        c.status = "assigned"
    if to is None and c.status == "assigned":
        c.status = "open"
    db.add(CaseNote(case_id=c.id, author=by.username, kind="assignment",
                    text=(f"Assigned to {to.full_name or to.username}" if to else "Unassigned") + (f". {note}" if note else "") + (f" (was user {old})" if old else "")))
    responded(c, by)
    return c


def case_dict(db: Session, c: Case, full: bool = True) -> dict:
    from .sla import deadlines
    d = deadlines(db, c.priority, c.opened_at)
    now = datetime.utcnow()
    who = db.get(User, c.assignee_id) if c.assignee_id else None
    out = {"id": c.id, "ticket": c.id, "subject": c.subject, "category": c.category, "priority": c.priority, "status": ALIASES.get(c.status, c.status),
           "status_label": STATUSES.get(ALIASES.get(c.status, c.status), c.status), "department": c.department, "customer_id": c.customer_id,
           "assignee_id": c.assignee_id, "assignee": (who.full_name or who.username) if who else None, "channel": c.channel, "created_by": c.created_by,
           "opened": c.opened_at.isoformat(timespec="minutes"), "due": c.due_at.isoformat(timespec="minutes"),
           "first_response_by": d["first_response_by"].isoformat(timespec="minutes"),
           "first_response": c.first_response_at.isoformat(timespec="minutes") if c.first_response_at else None,
           "resolved": c.resolved_at.isoformat(timespec="minutes") if c.resolved_at else None,
           "closed": c.closed_at.isoformat(timespec="minutes") if c.closed_at else None,
           "resolution": c.resolution, "resolution_code": c.resolution_code, "reopened": c.reopened_count or 0, "transfer_ref": c.transfer_ref,
           "sla": ("met" if c.resolved_at and c.resolved_at <= c.due_at else "breached" if (c.resolved_at or now) > c.due_at
                   else "at_risk" if now >= d["escalate_at"] else "on_track"),
           "first_response_sla": ("met" if c.first_response_at and c.first_response_at <= d["first_response_by"]
                                  else "breached" if (c.first_response_at or now) > d["first_response_by"] else "on_track"),
           "next": [s for s in STATUSES if s in NEXT.get(ALIASES.get(c.status, c.status), ())]}
    if full:
        out["notes"] = [{"at": n.at.isoformat(timespec="minutes"), "author": n.author, "kind": n.kind, "text": n.text}
                        for n in db.scalars(select(CaseNote).where(CaseNote.case_id == c.id).order_by(CaseNote.at))]
        out["escalations"] = [n for n in out["notes"] if n["kind"] == "escalation"]
        out["files"] = [file_dict(f) for f in db.scalars(select(CrmFile).where(CrmFile.case_id == c.id, CrmFile.deleted_at.is_(None)).order_by(CrmFile.uploaded_at))]
    return out


# ------------------------------------------------------------------ contacts
KINDS = ("phone", "email", "address", "wallet", "account")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")


def norm(kind: str, value: str) -> str:
    v = (value or "").strip()
    if kind in ("phone", "wallet"):
        d = re.sub(r"\D", "", v)
        return d[-9:] if kind == "phone" and len(d) >= 9 else d
    if kind == "email":
        return v.lower()
    if kind == "account":
        return re.sub(r"[\s-]", "", v).upper()
    return re.sub(r"\s+", " ", v).lower()


def add_contact(db: Session, cust: Customer, kind: str, value: str, label: str | None, by: str, primary: bool = False, source: str = "agent") -> CustomerContact:
    if kind not in KINDS:
        raise Refused(f"Kind: {', '.join(KINDS)}")
    value = (value or "").strip()
    if kind == "email" and not EMAIL_RE.match(value):
        raise Refused("E-mail: not an e-mail address")
    if kind in ("phone", "wallet") and len(re.sub(r"\D", "", value)) < 6:
        raise Refused("Number: at least 6 digits, with the country code for phones")
    if kind == "address" and len(value) < 5:
        raise Refused("Address: too short")
    if not 1 <= len(value) <= 300:
        raise Refused("Value: up to 300 characters")
    n = norm(kind, value)
    if db.scalar(select(CustomerContact).where(CustomerContact.customer_id == cust.id, CustomerContact.kind == kind, CustomerContact.norm == n)):
        raise Refused("This customer already has it")
    if primary:
        db.execute(update(CustomerContact).where(CustomerContact.customer_id == cust.id, CustomerContact.kind == kind).values(is_primary=False))
    row = CustomerContact(customer_id=cust.id, kind=kind, value=value, norm=n, label=(label or "").strip()[:40] or None, is_primary=primary,
                          source=source, created_by=by)
    db.add(row)
    db.flush()
    return row


def contacts(db: Session, cust: Customer, full: bool) -> list[dict]:
    from .security import mask_phone
    rows = list(db.scalars(select(CustomerContact).where(CustomerContact.customer_id == cust.id).order_by(CustomerContact.kind, CustomerContact.is_primary.desc())))
    out = [{"id": None, "kind": "phone", "value": cust.phone if full else mask_phone(cust.phone), "label": "registered", "primary": not any(r.kind == "phone" and r.is_primary for r in rows),
            "verified": True, "source": "registration"}] if cust.phone else []
    for r in rows:
        v = r.value
        if not full:
            v = (mask_phone(v) if r.kind in ("phone", "wallet") else _mask_email(v) if r.kind == "email" else
                 ("****" + v[-4:]) if r.kind == "account" else v.split(",")[-1].strip() if r.kind == "address" else v)
        out.append({"id": r.id, "kind": r.kind, "value": v, "label": r.label, "primary": r.is_primary, "verified": r.verified, "source": r.source,
                    "added": r.created_at.isoformat(timespec="minutes"), "by": r.created_by})
    return out


def _mask_email(e: str) -> str:
    u, _, d = e.partition("@")
    return (u[:1] + "***@" + d) if d else "***"


# ------------------------------------------------------------------ search
def search(db: Session, q: str, limit: int = 25, by_name: bool = True) -> list[tuple[Customer, str]]:
    """Find customers by ID, name, phone, e-mail, wallet, account, transaction or remittance reference. → [(customer, matched on)]"""
    q = (q or "").strip()
    if len(q) < 2:
        return []
    found: dict[str, tuple[Customer, str]] = {}

    def add(c: Customer | None, why: str):
        if c is not None and c.id not in found and not c.merged_into:
            found[c.id] = (c, why)

    add(db.get(Customer, q.upper()) or db.get(Customer, q), "customer ID")
    digits = re.sub(r"\D", "", q)
    if len(digits) >= 6:
        for c in db.scalars(select(Customer).where(Customer.phone.like(f"%{digits[-9:]}")).limit(limit)):
            add(c, "phone")
        for r in db.scalars(select(CustomerContact).where(CustomerContact.kind.in_(("phone", "wallet")),
                                                          CustomerContact.norm.like(f"%{digits[-9:] if len(digits) > 9 else digits}%")).limit(limit)):
            add(db.get(Customer, r.customer_id), r.kind)
    if "@" in q:
        for r in db.scalars(select(CustomerContact).where(CustomerContact.kind == "email", CustomerContact.norm == q.lower()).limit(limit)):
            add(db.get(Customer, r.customer_id), "e-mail")
        for u in db.scalars(select(Customer).where(Customer.id.in_(select(CustomerContact.customer_id).where(CustomerContact.norm.like(f"%{q.lower()}%"))))):
            add(u, "e-mail")
    ref = re.sub(r"[\s-]", "", q).upper()
    if re.fullmatch(r"[A-Z0-9]{4,30}", ref):
        t = db.get(TransferSnapshot, ref) or db.get(TransferSnapshot, q)
        if t is not None and t.customer_id:
            add(db.get(Customer, t.customer_id), "transaction reference")
        for r in db.scalars(select(CustomerContact).where(CustomerContact.kind == "account", CustomerContact.norm == ref).limit(limit)):
            add(db.get(Customer, r.customer_id), "account reference")
        for c in db.scalars(select(Case).where(Case.id == q.upper()).limit(1)):
            if c.customer_id:
                add(db.get(Customer, c.customer_id), f"case {c.id}")
    if by_name and re.search(r"[^\W\d_]{2,}", q):
        like = f"%{q}%"
        for c in db.scalars(select(Customer).where(Customer.full_name.ilike(like)).order_by(Customer.full_name).limit(limit)):
            add(c, "name")
    return list(found.values())[:limit]


# ------------------------------------------------------------------ duplicates and merging
def duplicates(db: Session, cust: Customer) -> list[dict]:
    """Other customer records that look like the same person, with the reasons."""
    hits: dict[str, set] = {}

    def hit(other_id: str, why: str):
        if other_id and other_id != cust.id:
            hits.setdefault(other_id, set()).add(why)

    d = re.sub(r"\D", "", cust.phone or "")
    if len(d) >= 9:
        for o in db.scalars(select(Customer.id).where(Customer.phone.like(f"%{d[-9:]}"))):
            hit(o, "same phone")
        for o in db.scalars(select(CustomerContact.customer_id).where(CustomerContact.kind == "phone", CustomerContact.norm == d[-9:])):
            hit(o, "same phone")
    mine = list(db.scalars(select(CustomerContact).where(CustomerContact.customer_id == cust.id)))
    for r in mine:
        for o in db.scalars(select(CustomerContact.customer_id).where(CustomerContact.kind == r.kind, CustomerContact.norm == r.norm)):
            hit(o, f"same {r.kind}")
        if r.kind == "phone":
            for o in db.scalars(select(Customer.id).where(Customer.phone.like(f"%{r.norm}"))):
                hit(o, "same phone")
    if cust.id_number:
        for o in db.scalars(select(Customer.id).where(Customer.id_number == cust.id_number, Customer.id_type == cust.id_type)):
            hit(o, "same ID document")
    if cust.date_of_birth and cust.full_name:
        for o in db.scalars(select(Customer.id).where(Customer.date_of_birth == cust.date_of_birth, Customer.full_name.ilike(cust.full_name.strip()))):
            hit(o, "same name and date of birth")
    out = []
    for oid, why in hits.items():
        o = db.get(Customer, oid)
        if o is None or o.merged_into:
            continue
        score = sum({"same ID document": 60, "same name and date of birth": 50, "same e-mail": 35, "same phone": 30, "same wallet": 40,
                     "same account": 40, "same address": 15}.get(w, 10) for w in why)
        out.append({"id": o.id, "name": o.full_name, "reasons": sorted(why), "score": min(score, 100), "kyc": o.kyc_status, "since": o.created_at.date().isoformat()})
    return sorted(out, key=lambda x: -x["score"])


MOVABLE = (Call, Case, Conversation, CustomerEvent, Consent, TransferSnapshot, KycDocument, KycReview, ScreeningHit, RiskAssessment,
           Callback, CampaignContact, IdvSession, CustomerContact, CrmFile)


def _pk(model):
    return list(model.__table__.primary_key.columns)[0]


def merge(db: Session, survivor: Customer, other: Customer, by: str, reason: str) -> CustomerMerge:
    """Move everything of `other` to `survivor`; `other` stays as a pointer (merged_into) so links still work. Undo restores it."""
    if survivor.id == other.id:
        raise Refused("Pick two different customers")
    if survivor.merged_into or other.merged_into:
        raise Refused("One of them was already merged")
    if len((reason or "").strip()) < 10:
        raise Refused("Say why these are the same person (at least 10 characters)")
    moved = {}
    for m in MOVABLE:
        pk = _pk(m)
        ids = [str(x) for x in db.scalars(select(pk).where(m.customer_id == other.id))]
        if ids:
            db.execute(update(m).where(m.customer_id == other.id).values(customer_id=survivor.id))
            moved[m.__tablename__] = ids
    # the other record's registered phone becomes a contact of the survivor, so it is still found by number
    if other.phone and norm("phone", other.phone) != norm("phone", survivor.phone or ""):
        try:
            row = add_contact(db, survivor, "phone", other.phone, "from merged record", by, source="merge")
            moved.setdefault("_added_contacts", []).append(str(row.id))
        except Refused:
            pass
    other.merged_into = survivor.id
    rec = CustomerMerge(survivor_id=survivor.id, merged_id=other.id, reason=reason.strip()[:300], moved=moved, by=by)
    db.add(rec)
    db.add(CustomerEvent(customer_id=survivor.id, field="merged", old=other.id, new=survivor.id, by=by, audience="staff"))
    db.flush()
    return rec


def unmerge(db: Session, rec: CustomerMerge, by: str) -> None:
    if rec.undone_at:
        raise Refused("Already undone")
    tables = {m.__tablename__: m for m in MOVABLE}
    for t, ids in (rec.moved or {}).items():
        if t == "_added_contacts":
            for i in ids:
                row = db.get(CustomerContact, int(i))
                if row is not None:
                    db.delete(row)
            continue
        m = tables.get(t)
        if m is None or not ids:
            continue
        pk = _pk(m)
        keys = [int(i) if str(pk.type).startswith("INTEGER") else i for i in ids]
        db.execute(update(m).where(pk.in_(keys), m.customer_id == rec.survivor_id).values(customer_id=rec.merged_id))
    other = db.get(Customer, rec.merged_id)
    if other is not None:
        other.merged_into = None
    rec.undone_at, rec.undone_by = datetime.utcnow(), by


# ------------------------------------------------------------------ files
def folder() -> Path:
    p = Path(os.environ.get("CC_STORAGE_DIR", "./storage")) / "crm"
    p.mkdir(parents=True, exist_ok=True)
    return p


def save_file(db: Session, data: bytes, filename: str, content_type: str, by: str, case_id: str | None = None, customer_id: str | None = None,
              kind: str = "attachment", doc_type: str | None = None, note: str | None = None) -> CrmFile:
    from .recordings import encrypt
    c = cfg(db)
    name = re.sub(r"[^\w.() -]", "_", os.path.basename(filename or "file"))[:200] or "file"
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext not in c["attachment_types"]:
        raise Refused(f"Files allowed: {', '.join(c['attachment_types'])}")
    if not data:
        raise Refused("The file is empty")
    if len(data) > int(c["attachment_max_mb"]) * 1024 * 1024:
        raise Refused(f"Up to {c['attachment_max_mb']} MB per file")
    if ext in ("pdf",) and not data.startswith(b"%PDF"):
        raise Refused("This doesn't look like a PDF")
    if ext in ("jpg", "jpeg") and not data.startswith(b"\xff\xd8"):
        raise Refused("This doesn't look like a JPEG picture")
    if ext == "png" and not data.startswith(b"\x89PNG"):
        raise Refused("This doesn't look like a PNG picture")
    if kind == "document" and doc_type and doc_type not in c["document_types"]:
        raise Refused(f"Document type: one of {', '.join(c['document_types'])}")
    fid = secrets.token_hex(16)
    (folder() / fid).write_bytes(encrypt(data))
    row = CrmFile(id=fid, case_id=case_id, customer_id=customer_id, kind=kind, doc_type=doc_type, filename=name,
                  content_type=(content_type or "application/octet-stream")[:100], size=len(data), sha256=hashlib.sha256(data).hexdigest(),
                  note=(note or "")[:300] or None, uploaded_by=by)
    db.add(row)
    db.flush()
    return row


def read_file(row: CrmFile) -> bytes:
    from .recordings import decrypt
    data = decrypt((folder() / row.id).read_bytes())
    if hashlib.sha256(data).hexdigest() != row.sha256:
        raise Refused("This file has changed since it was uploaded")
    return data


def file_dict(f: CrmFile) -> dict:
    return {"id": f.id, "name": f.filename, "type": f.content_type, "size": f.size, "kind": f.kind, "doc_type": f.doc_type, "note": f.note,
            "by": f.uploaded_by, "at": f.uploaded_at.isoformat(timespec="minutes"), "case_id": f.case_id}


# ------------------------------------------------------------------ timeline
def timeline(db: Session, cust: Customer, user: User, limit: int = 200) -> list[dict]:
    """Calls, messages, cases and their notes, account events, documents: newest first. Restricted items are left out."""
    from . import roles
    comp = roles.profile(user)["base"] == "compliance"
    ids = [cust.id] + list(db.scalars(select(Customer.id).where(Customer.merged_into == cust.id)))
    items = []
    for k in db.scalars(select(Call).where(Call.customer_id.in_(ids)).order_by(Call.started_at.desc()).limit(limit)):
        items.append({"at": k.started_at, "type": "call", "channel": "phone", "title": f"{'Outgoing' if (k.direction or '') == 'outbound' else 'Incoming'} call"
                      + (f": {k.intent}" if k.intent else ""), "detail": k.summary or k.disposition or "", "ref": str(k.id), "by": k.handled_by})
    for cv in db.scalars(select(Conversation).where(Conversation.customer_id.in_(ids)).order_by(Conversation.last_message_at.desc()).limit(limit)):
        items.append({"at": cv.last_message_at or cv.created_at, "type": "conversation", "channel": cv.channel, "title": f"{cv.channel.title()} conversation"
                      + (f": {cv.subject}" if cv.subject else ""), "detail": f"Status {cv.status}", "ref": cv.id, "by": cv.assigned_to})
    for c in db.scalars(select(Case).where(Case.customer_id.in_(ids)).order_by(Case.opened_at.desc()).limit(limit)):
        if c.category in COMPLIANCE_CATEGORIES and not comp:
            continue
        items.append({"at": c.opened_at, "type": "case", "channel": c.channel or "", "title": f"Case {c.id} opened: {c.subject or c.category}",
                      "detail": f"{STATUSES.get(ALIASES.get(c.status, c.status), c.status)} · {c.priority}", "ref": c.id, "by": c.created_by})
        if c.resolved_at:
            items.append({"at": c.resolved_at, "type": "case", "channel": "", "title": f"Case {c.id} resolved", "detail": c.resolution or "", "ref": c.id})
    for e in db.scalars(select(CustomerEvent).where(CustomerEvent.customer_id.in_(ids)).order_by(CustomerEvent.id.desc()).limit(limit)):
        d = _event_view(e, comp)
        if d:
            items.append(d)
    for f in db.scalars(select(CrmFile).where(CrmFile.customer_id.in_(ids), CrmFile.deleted_at.is_(None)).limit(limit)):
        items.append({"at": f.uploaded_at, "type": "document", "channel": "", "title": f"Document added: {f.filename}", "detail": f.doc_type or "", "ref": f.id, "by": f.uploaded_by})
    for m in db.scalars(select(CustomerMerge).where(or_(CustomerMerge.survivor_id == cust.id, CustomerMerge.merged_id == cust.id))):
        items.append({"at": m.at, "type": "merge", "channel": "", "title": f"Records merged: {m.merged_id} into {m.survivor_id}" + (" (undone)" if m.undone_at else ""),
                      "detail": m.reason, "ref": str(m.id), "by": m.by})
    items = [i for i in items if i["at"]]
    items.sort(key=lambda i: i["at"], reverse=True)
    for i in items:
        i["at"] = i["at"].isoformat(timespec="minutes")
    return items[:limit]


def _event_view(e, comp: bool) -> dict | None:
    """Customer events (8.6.1) as timeline items; compliance-only ones (screening) only for compliance (no tipping-off)."""
    if e.audience == "compliance" and not comp:
        return None
    label = e.field.replace("_", " ")
    title = f"Merged: {e.old} into {e.new}" if e.field == "merged" else f"{label.capitalize()}: {e.old or '–'} → {e.new or '–'}"
    return {"at": e.at, "type": "account", "channel": "", "title": title[:200], "detail": "", "ref": str(e.id), "by": e.by}
