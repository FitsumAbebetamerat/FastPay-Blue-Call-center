"""8.9: CRM API: Customer 360, contacts, search, duplicates and merging, wallet enquiry, documents, cases and their lifecycle."""
from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import Response
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from . import crm, roles, settings_store
from .db import get_db
from .models import Case, CaseNote, Consent, CrmFile, Customer, CustomerContact, CustomerMerge, KycDocument, User
from .security import audit, client_ip, current_user, mask_name, mask_phone

router = APIRouter(prefix="/api/crm")
STAFF = ("agent", "supervisor", "manager", "compliance", "admin")


def _base(u: User) -> str:
    return roles.profile(u)["base"]


def _staff(user: User = Depends(current_user)) -> User:
    if _base(user) not in STAFF:
        raise HTTPException(403, "Your role doesn't use the CRM.")
    return user


def _full(u: User) -> bool:
    """Who sees names, numbers and addresses in full: compliance roles. Everyone else sees them masked."""
    return _base(u) == "compliance"


def _lead(u: User) -> bool:
    return _base(u) in ("supervisor", "manager", "admin") or roles.profile_name(u) == "crm_admin"


def _merger(u: User) -> bool:
    return roles.profile_name(u) in ("compliance", "crm_admin", "admin")


def _cust(db: Session, cid: str) -> Customer:
    c = db.get(Customer, cid)
    if c is None:
        raise HTTPException(404, "No such customer")
    return c


def _err(e: crm.Refused):
    msg = str(e)
    raise HTTPException(403 if msg.startswith("Only ") else 422, msg)


# ------------------------------------------------------------------ reference data
@router.get("/meta")
def meta(user: User = Depends(_staff), db: Session = Depends(get_db)):
    sla, c = settings_store.get(db, "sla"), crm.cfg(db)
    people = db.scalars(select(User).where(User.active.is_(True), User.role.in_(("agent", "supervisor", "manager", "compliance"))).order_by(User.full_name))
    return {"statuses": crm.STATUSES, "categories": sorted(sla["category_priority"]), "category_priority": sla["category_priority"],
            "departments": sorted(set(sla["category_department"].values()) | {"Customer Service"}), "priorities": sla["priorities"],
            "resolution_codes": c["resolution_codes"], "document_types": c["document_types"], "channels": c["channels"],
            "attachment_types": c["attachment_types"], "attachment_max_mb": c["attachment_max_mb"], "reopen_days": c["reopen_days"],
            "people": [{"id": u.id, "name": u.full_name or u.username, "role": roles.label(u)} for u in people],
            "me": {"id": user.id, "lead": _lead(user), "merge": _merger(user), "full": _full(user), "edit": not roles.profile(user).get("read_only"),
                   "settings": roles.profile_name(user) in ("admin", "crm_admin", "manager")}}


# ------------------------------------------------------------------ search and Customer 360
def _row(c: Customer, u: User, why: str = "") -> dict:
    full = _full(u)
    return {"id": c.id, "name": c.full_name if full else mask_name(c.full_name), "phone": c.phone if full else mask_phone(c.phone),
            "kyc": c.kyc_status, "account": c.account_status, "segment": c.segment, "language": c.language, "matched": why}


@router.get("/search")
def search(request: Request, q: str = Query(..., min_length=2, max_length=80), user: User = Depends(_staff), db: Session = Depends(get_db)):
    by_name = _full(user) or _lead(user) or bool(crm.cfg(db).get("agents_search_by_name", True))
    rows = crm.search(db, q, by_name=by_name)
    audit(db, user, "customer_search", None, f"{len(rows)} found", client_ip(request))
    db.commit()
    return {"results": [_row(c, user, why) for c, why in rows]}


@router.get("/customers/{cid}")
def customer(cid: str, request: Request, user: User = Depends(_staff), db: Session = Depends(get_db)):
    c = _cust(db, cid)
    if c.merged_into:
        return {"merged_into": c.merged_into}
    full, comp = _full(user), _base(user) == "compliance"
    officer = db.get(User, c.relationship_officer_id) if c.relationship_officer_id else None
    cases = list(db.scalars(select(Case).where(Case.customer_id == c.id).order_by(Case.opened_at.desc()).limit(50)))
    visible = [k for k in cases if comp or _base(user) == "manager" or k.category not in crm.COMPLIANCE_CATEGORIES]
    consents = [{"purpose": x.purpose, "channel": x.channel, "status": x.status, "at": x.at.isoformat(timespec="minutes") if x.at else None}
                for x in db.scalars(select(Consent).where(Consent.customer_id == c.id).order_by(Consent.at.desc()).limit(20))]
    kdocs = list(db.scalars(select(KycDocument).where(KycDocument.customer_id == c.id)))
    today = datetime.utcnow().date()
    kyc_docs = [{"type": d.doc_type.replace("_", " "), "status": getattr(d, "status", None),
                 "expires": d.expiry_date.isoformat() if getattr(d, "expiry_date", None) else None,
                 "expired": bool(getattr(d, "expiry_date", None) and d.expiry_date < today)} for d in kdocs]
    out = {
        "personal": {**_row(c, user), "title": c.title, "date_of_birth": c.date_of_birth.isoformat() if (c.date_of_birth and full) else None,
                     "nationality": c.nationality if full else None, "occupation": c.occupation if full else None,
                     "since": c.created_at.date().isoformat() if c.created_at else None, "source": c.source_system,
                     "officer": {"id": officer.id, "name": officer.full_name or officer.username} if officer else None, "owner_team": c.owner_team},
        "contacts": crm.contacts(db, c, full),
        "kyc": {"status": c.kyc_status, "expiry": c.kyc_expiry.isoformat() if c.kyc_expiry else None, "next_review": c.next_review_due.isoformat() if c.next_review_due else None,
                "submitted": c.kyc_submitted_at.isoformat(timespec="minutes") if c.kyc_submitted_at else None,
                "expired": bool(c.kyc_expiry and c.kyc_expiry < today), "documents": kyc_docs,
                "pending_review": c.kyc_status in ("pending", "submitted", "in_review"),
                "note": "KYC decisions are made in Compliance & KYC; this is the current status only."},
        "account": {"status": c.account_status, "next_action": c.next_action},
        "cases": {"open": sum(1 for k in visible if k.resolved_at is None), "total": len(visible),
                  "list": [crm.case_dict(db, k, full=False) for k in visible[:20]]},
        "consents": consents,
        "documents": [crm.file_dict(f) for f in db.scalars(select(CrmFile).where(CrmFile.customer_id == c.id, CrmFile.case_id.is_(None), CrmFile.deleted_at.is_(None))
                                                          .order_by(CrmFile.uploaded_at.desc()))],
        "duplicates": len(crm.duplicates(db, c)),
        "merges": [{"id": m.id, "survivor": m.survivor_id, "merged": m.merged_id, "by": m.by, "at": m.at.isoformat(timespec="minutes"), "reason": m.reason,
                    "undone": bool(m.undone_at)} for m in db.scalars(select(CustomerMerge).where(or_(CustomerMerge.survivor_id == c.id, CustomerMerge.merged_id == c.id)))],
    }
    audit(db, user, "customer_viewed", c.id, "crm", client_ip(request))
    db.commit()
    return out


@router.get("/customers/{cid}/timeline")
def timeline(cid: str, user: User = Depends(_staff), db: Session = Depends(get_db)):
    return {"items": crm.timeline(db, _cust(db, cid), user)}


@router.post("/customers/{cid}/contacts")
def add_contact(cid: str, request: Request, kind: str = Body(...), value: str = Body(..., max_length=300), label: str = Body("", max_length=40),
                primary: bool = Body(False), user: User = Depends(_staff), db: Session = Depends(get_db)):
    c = _cust(db, cid)
    try:
        row = crm.add_contact(db, c, kind, value, label, user.username, primary)
    except crm.Refused as e:
        _err(e)
    audit(db, user, "customer_contact_added", c.id, kind, client_ip(request))
    db.commit()
    return {"id": row.id, "contacts": crm.contacts(db, c, _full(user))}


@router.delete("/customers/{cid}/contacts/{rid}")
def remove_contact(cid: str, rid: int, request: Request, user: User = Depends(_staff), db: Session = Depends(get_db)):
    c = _cust(db, cid)
    row = db.get(CustomerContact, rid)
    if row is None or row.customer_id != c.id:
        raise HTTPException(404, "No such contact")
    if not _lead(user) and not _full(user) and row.created_by != user.username:
        raise HTTPException(403, "Only a supervisor can remove contact details someone else added.")
    db.delete(row)
    audit(db, user, "customer_contact_removed", c.id, row.kind, client_ip(request))
    db.commit()
    return {"contacts": crm.contacts(db, c, _full(user))}


@router.post("/customers/{cid}/officer")
def set_officer(cid: str, request: Request, user_id: int | None = Body(None, embed=True), user: User = Depends(_staff), db: Session = Depends(get_db)):
    if not _lead(user):
        raise HTTPException(403, "Supervisors, managers and CRM administrators assign relationship officers.")
    c = _cust(db, cid)
    if user_id is not None and not db.get(User, user_id):
        raise HTTPException(404, "No such person")
    old, c.relationship_officer_id = c.relationship_officer_id, user_id
    audit(db, user, "customer_officer_changed", c.id, f"{old} -> {user_id}", client_ip(request))
    db.commit()
    return {"ok": True}


@router.get("/customers/{cid}/wallet")
def wallet(cid: str, request: Request, user: User = Depends(_staff), db: Session = Depends(get_db)):
    """Read-only: the wallet and recent transactions from FastPay's customer system. Nothing here can move money."""
    from . import customer_api
    c = _cust(db, cid)
    w = customer_api.enquire(db, "wallet", id=c.id)
    t = customer_api.enquire(db, "transactions", id=c.id)
    audit(db, user, "customer_wallet_viewed", c.id, None, client_ip(request))
    db.commit()
    return {"wallet": w, "transactions": _mask_tx(t, _full(user)), "read_only": True}


def _mask_tx(t: dict, full: bool) -> dict:
    if not t.get("available") or full or not isinstance(t.get("data"), list):
        return t
    rows = []
    for x in t["data"][:50]:
        if isinstance(x, dict):
            x = dict(x)
            for k in ("counterparty", "beneficiary", "beneficiaryAccount", "account", "recipient"):
                if isinstance(x.get(k), str) and len(x[k]) > 4:
                    x[k] = "****" + x[k][-4:]
        rows.append(x)
    return {**t, "data": rows}


@router.get("/reference/{ref}")
def reference(ref: str, request: Request, user: User = Depends(_staff), db: Session = Depends(get_db)):
    """A transaction or remittance reference: FastCC's own record, then FastPay's customer system when set up."""
    from . import customer_api
    from .models import TransferSnapshot
    t = db.get(TransferSnapshot, ref.strip().upper())
    local = {"ref": t.ref, "customer_id": t.customer_id, "status": t.status, "amount_usd": t.amount_usd,
             "at": t.created_at.isoformat(timespec="minutes")} if t else None
    remote = customer_api.enquire(db, "reference", ref=ref.strip())
    audit(db, user, "reference_looked_up", ref[:30], None, client_ip(request))
    db.commit()
    return {"local": local, "fastpay": remote}


# ------------------------------------------------------------------ duplicates and merging
@router.get("/customers/{cid}/duplicates")
def dups(cid: str, user: User = Depends(_staff), db: Session = Depends(get_db)):
    c = _cust(db, cid)
    out = crm.duplicates(db, c)
    if not _full(user):
        out = [{**d, "name": mask_name(d["name"])} for d in out]
    return {"candidates": out, "can_merge": _merger(user)}


@router.post("/merge")
def merge(request: Request, survivor: str = Body(...), other: str = Body(...), reason: str = Body(..., max_length=300),
          user: User = Depends(_staff), db: Session = Depends(get_db)):
    if not _merger(user):
        raise HTTPException(403, "Only compliance, CRM administrators and system administrators merge customer records.")
    s, o = _cust(db, survivor), _cust(db, other)
    try:
        rec = crm.merge(db, s, o, user.username, reason)
    except crm.Refused as e:
        _err(e)
    audit(db, user, "customers_merged", s.id, f"{o.id} merged into {s.id}: {reason[:150]}", client_ip(request))
    db.commit()
    return {"id": rec.id, "moved": {k: len(v) for k, v in rec.moved.items()}}


@router.post("/merges/{mid}/undo")
def undo_merge(mid: int, request: Request, user: User = Depends(_staff), db: Session = Depends(get_db)):
    if not _merger(user):
        raise HTTPException(403, "Only compliance, CRM administrators and system administrators undo a merge.")
    rec = db.get(CustomerMerge, mid)
    if rec is None:
        raise HTTPException(404, "No such merge")
    try:
        crm.unmerge(db, rec, user.username)
    except crm.Refused as e:
        _err(e)
    audit(db, user, "customers_unmerged", rec.survivor_id, f"{rec.merged_id} separated again", client_ip(request))
    db.commit()
    return {"ok": True}


# ------------------------------------------------------------------ documents and attachments
@router.post("/customers/{cid}/documents")
async def upload_document(cid: str, request: Request, file: UploadFile = File(...), doc_type: str = Form("Other"), note: str = Form(""),
                          user: User = Depends(_staff), db: Session = Depends(get_db)):
    c = _cust(db, cid)
    data = await file.read()
    try:
        row = crm.save_file(db, data, file.filename or "file", file.content_type or "", user.username, customer_id=c.id, kind="document", doc_type=doc_type, note=note)
    except crm.Refused as e:
        _err(e)
    audit(db, user, "customer_document_added", c.id, f"{row.filename} ({row.size} bytes)", client_ip(request))
    db.commit()
    return crm.file_dict(row)


@router.get("/files/{fid}")
def download(fid: str, request: Request, user: User = Depends(_staff), db: Session = Depends(get_db)):
    row = db.get(CrmFile, fid)
    if row is None or row.deleted_at:
        raise HTTPException(404, "No such file")
    if row.case_id:
        k = db.get(Case, row.case_id)
        if k is not None and k.category in crm.COMPLIANCE_CATEGORIES and _base(user) not in ("compliance", "manager"):
            raise HTTPException(403, "This case is handled by Compliance")
    try:
        data = crm.read_file(row)
    except crm.Refused as e:
        _err(e)
    audit(db, user, "crm_file_downloaded", row.case_id or row.customer_id, row.filename, client_ip(request))
    db.commit()
    safe = row.filename.replace('"', "")
    return Response(data, media_type=row.content_type if row.content_type in ("application/pdf", "image/png", "image/jpeg", "text/plain", "text/csv") else "application/octet-stream",
                    headers={"Content-Disposition": f'attachment; filename="{safe}"', "X-Content-Type-Options": "nosniff"})


@router.delete("/files/{fid}")
def remove_file(fid: str, request: Request, user: User = Depends(_staff), db: Session = Depends(get_db)):
    row = db.get(CrmFile, fid)
    if row is None or row.deleted_at:
        raise HTTPException(404, "No such file")
    if not _lead(user) and row.uploaded_by != user.username:
        raise HTTPException(403, "Only a supervisor can remove a file someone else added.")
    row.deleted_at = datetime.utcnow()       # kept on disk: a removed document may still be needed by an investigation
    audit(db, user, "crm_file_removed", row.case_id or row.customer_id, row.filename, client_ip(request))
    db.commit()
    return {"ok": True}


# ------------------------------------------------------------------ cases
def _case(db: Session, case_id: str, user: User) -> Case:
    k = db.get(Case, case_id)
    if k is None:
        raise HTTPException(404, "No such case")
    if k.category in crm.COMPLIANCE_CATEGORIES and _base(user) not in ("compliance", "manager"):
        raise HTTPException(403, "This case is handled by Compliance")
    return k


@router.get("/cases")
def list_cases(view: str = "open", q: str = "", status: str = "", department: str = "", category: str = "", page: int = 1,
               user: User = Depends(_staff), db: Session = Depends(get_db)):
    st = select(Case)
    if _base(user) not in ("compliance", "manager"):
        st = st.where(Case.category.notin_(crm.COMPLIANCE_CATEGORIES))
    now = datetime.utcnow()
    if view == "mine":
        st = st.where(Case.assignee_id == user.id, Case.resolved_at.is_(None))
    elif view == "unassigned":
        st = st.where(Case.assignee_id.is_(None), Case.resolved_at.is_(None))
    elif view == "breached":
        st = st.where(Case.resolved_at.is_(None), Case.due_at < now)
    elif view == "open":
        st = st.where(Case.resolved_at.is_(None))
    elif view == "resolved":
        st = st.where(Case.resolved_at.is_not(None))
    if status:
        st = st.where(Case.status.in_([status] + [k for k, v in crm.ALIASES.items() if v == status]))
    if department:
        st = st.where(Case.department == department)
    if category:
        st = st.where(Case.category == category)
    if q.strip():
        like = f"%{q.strip()}%"
        st = st.where(or_(Case.id.ilike(like), Case.subject.ilike(like), Case.customer_id.ilike(like), Case.transfer_ref.ilike(like)))
    total = db.scalar(select(func.count()).select_from(st.subquery())) or 0
    rows = list(db.scalars(st.order_by(Case.due_at.asc() if view in ("open", "mine", "unassigned", "breached") else Case.opened_at.desc())
                           .offset((max(page, 1) - 1) * 50).limit(50)))
    counts = {}
    base = select(func.count()).select_from(Case).where(Case.resolved_at.is_(None))
    if _base(user) not in ("compliance", "manager"):
        base = base.where(Case.category.notin_(crm.COMPLIANCE_CATEGORIES))
    counts["open"] = db.scalar(base) or 0
    counts["mine"] = db.scalar(base.where(Case.assignee_id == user.id)) or 0
    counts["unassigned"] = db.scalar(base.where(Case.assignee_id.is_(None))) or 0
    counts["breached"] = db.scalar(base.where(Case.due_at < now)) or 0
    return {"cases": [crm.case_dict(db, k, full=False) for k in rows], "total": total, "page": page, "counts": counts}


@router.post("/cases")
def new_case(request: Request, category: str = Body(...), subject: str = Body(..., min_length=3, max_length=200), description: str = Body(..., min_length=5, max_length=4000),
             customer_id: str | None = Body(None), channel: str | None = Body(None), assignee_id: int | None = Body(None), priority: str | None = Body(None),
             transfer_ref: str | None = Body(None), user: User = Depends(_staff), db: Session = Depends(get_db)):
    from .sla import create_case
    sla = settings_store.get(db, "sla")
    if category not in sla["category_priority"]:
        raise HTTPException(422, "Unknown case type")
    if customer_id:
        _cust(db, customer_id)
    if channel and channel not in crm.cfg(db)["channels"]:
        raise HTTPException(422, "Unknown channel")
    if priority and (priority not in sla["priorities"] or not _lead(user)):
        raise HTTPException(422 if priority not in sla["priorities"] else 403, "Priority: set by the case type; supervisors can change it")
    if assignee_id and assignee_id != user.id and not _lead(user):
        raise HTTPException(403, "Only supervisors assign cases to other people")
    if _base(user) == "agent" and assignee_id is None:
        assignee_id = user.id
    k = create_case(db, category, customer_id=customer_id, created_by=user.username, description=description, transfer_ref=transfer_ref,
                    priority=priority, assignee_id=assignee_id, subject=subject, channel=channel)
    audit(db, user, "case_created", k.id, category, client_ip(request))
    db.commit()
    return crm.case_dict(db, k)


@router.get("/cases/{case_id}")
def get_case(case_id: str, user: User = Depends(_staff), db: Session = Depends(get_db)):
    return crm.case_dict(db, _case(db, case_id, user))


@router.post("/cases/{case_id}/status")
def set_status(case_id: str, request: Request, status: str = Body(...), note: str = Body("", max_length=4000), resolution_code: str | None = Body(None),
               user: User = Depends(_staff), db: Session = Depends(get_db)):
    k = _case(db, case_id, user)
    try:
        crm.change_status(db, k, status, user, note, resolution_code)
    except crm.Refused as e:
        _err(e)
    audit(db, user, "case_status", k.id, status, client_ip(request))
    db.commit()
    return crm.case_dict(db, k)


@router.post("/cases/{case_id}/assign")
def assign(case_id: str, request: Request, user_id: int | None = Body(None), note: str = Body("", max_length=500), department: str | None = Body(None),
           user: User = Depends(_staff), db: Session = Depends(get_db)):
    k = _case(db, case_id, user)
    if not _lead(user) and user_id not in (user.id, None):
        raise HTTPException(403, "Agents can take a case themselves; supervisors assign it to others")
    if not _lead(user) and user_id is None and k.assignee_id != user.id:
        raise HTTPException(403, "Only the person working the case or a supervisor can give it back")
    to = db.get(User, user_id) if user_id else None
    if user_id and (to is None or not to.active):
        raise HTTPException(404, "No such person")
    if department:
        if not _lead(user):
            raise HTTPException(403, "Supervisors move cases between departments")
        old = k.department
        k.department = department[:40]
        db.add(CaseNote(case_id=k.id, author=user.username, kind="assignment", text=f"Moved from {old} to {k.department}. {note}".strip()))
    crm.assign(db, k, to, user, note)
    audit(db, user, "case_assigned", k.id, f"-> {user_id}" + (f", {department}" if department else ""), client_ip(request))
    db.commit()
    return crm.case_dict(db, k)


@router.post("/cases/{case_id}/notes")
def add_note(case_id: str, request: Request, text: str = Body(..., embed=True, min_length=2, max_length=4000), user: User = Depends(_staff), db: Session = Depends(get_db)):
    k = _case(db, case_id, user)
    db.add(CaseNote(case_id=k.id, author=user.username, kind="note", text=text))
    crm.responded(k, user)
    audit(db, user, "case_note", k.id, None, client_ip(request))
    db.commit()
    return crm.case_dict(db, k)


@router.post("/cases/{case_id}/files")
async def upload_case_file(case_id: str, request: Request, file: UploadFile = File(...), note: str = Form(""), user: User = Depends(_staff), db: Session = Depends(get_db)):
    k = _case(db, case_id, user)
    data = await file.read()
    try:
        row = crm.save_file(db, data, file.filename or "file", file.content_type or "", user.username, case_id=k.id, customer_id=k.customer_id, note=note)
    except crm.Refused as e:
        _err(e)
    db.add(CaseNote(case_id=k.id, author=user.username, kind="note", text=f"Attached {row.filename}"))
    audit(db, user, "case_file_added", k.id, f"{row.filename} ({row.size} bytes)", client_ip(request))
    db.commit()
    return crm.case_dict(db, k)


# ------------------------------------------------------------------ settings (CRM administrators)
@router.get("/settings")
def get_settings_(user: User = Depends(_staff), db: Session = Depends(get_db)):
    return {"crm": crm.cfg(db), "sla": settings_store.get(db, "sla"), "can_edit": roles.profile_name(user) in ("admin", "crm_admin", "manager")}


@router.post("/settings")
def save_settings(request: Request, crm_value: dict | None = Body(None, alias="crm"), sla_value: dict | None = Body(None, alias="sla"),
                  user: User = Depends(_staff), db: Session = Depends(get_db)):
    if roles.profile_name(user) not in ("admin", "crm_admin", "manager"):
        raise HTTPException(403, "CRM settings: system administrators, CRM administrators and managers.")
    if crm_value:
        v = {**crm.cfg(db), **crm_value}
        try:
            v["reopen_days"] = int(v["reopen_days"])
            v["attachment_max_mb"] = int(v["attachment_max_mb"])
        except (TypeError, ValueError):
            raise HTTPException(422, "Reopen days and attachment size: whole numbers")
        if not 0 <= v["reopen_days"] <= 365 or not 1 <= v["attachment_max_mb"] <= 50:
            raise HTTPException(422, "Reopen within 0-365 days; files up to 1-50 MB")
        for k in ("resolution_codes", "document_types", "attachment_types", "channels"):
            if not isinstance(v.get(k), list) or not all(isinstance(x, str) and 0 < len(x) <= 60 for x in v[k]) or not v[k]:
                raise HTTPException(422, f"{k.replace('_', ' ')}: a list of short names")
        if any(t in ("exe", "js", "html", "htm", "svg", "bat", "cmd", "sh", "ps1", "dll", "msi", "jar") for t in v["attachment_types"]):
            raise HTTPException(422, "Program and web-page files can't be allowed as attachments")
        settings_store.put(db, "crm", v, user.username)
    if sla_value:
        cur = settings_store.get(db, "sla")
        for k in ("category_priority", "category_department"):
            if k in sla_value:
                if not isinstance(sla_value[k], dict):
                    raise HTTPException(422, f"{k}: name → value")
                cur[k] = {str(a)[:40]: str(b)[:40] for a, b in sla_value[k].items()}
        for cat, pri in cur["category_priority"].items():
            if pri not in cur["priorities"]:
                raise HTTPException(422, f"{cat}: priority {pri} doesn't exist ({', '.join(cur['priorities'])})")
        if "priorities" in sla_value:
            for p, d in sla_value["priorities"].items():
                if p not in cur["priorities"]:
                    raise HTTPException(422, f"Unknown priority {p}")
                for f, lo, hi in (("response_h", 0.25, 720), ("days", 0.1, 365), ("escalate_pct", 10, 100)):
                    if f in d:
                        try:
                            x = float(d[f])
                        except (TypeError, ValueError):
                            raise HTTPException(422, f"{p} {f}: a number")
                        if not lo <= x <= hi:
                            raise HTTPException(422, f"{p} {f}: between {lo} and {hi}")
                        cur["priorities"][p][f] = x
                if "clock" in d and d["clock"] in ("24x7", "business"):
                    cur["priorities"][p]["clock"] = d["clock"]
        settings_store.put(db, "sla", cur, user.username)
    audit(db, user, "setting_changed", "crm", ", ".join(k for k, v in (("crm", crm_value), ("sla", sla_value)) if v), client_ip(request))
    db.commit()
    return get_settings_(user, db)
