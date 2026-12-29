"""8.10: Phone system › Extensions: list, change switch by switch, versions (compare, restore), templates, import/export,
devices (approve, revoke) and replacing an extension's phone password."""
from __future__ import annotations

from fastapi import APIRouter, Body, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import Response
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from . import extmgr, roles
from .db import get_db
from .models import Extension, ExtensionTemplate, ExtensionVersion, PhoneDevice, User
from .security import audit, client_ip, current_user

router = APIRouter(prefix="/api/extensions")
EDIT = ("admin", "telephony_admin", "manager")
VIEW = EDIT + ("security_admin", "auditor", "supervisor")


def _who(user: User, allowed=VIEW) -> User:
    if roles.profile_name(user) not in allowed:
        raise HTTPException(403, f"Your role ({roles.label(user)}) can't manage extensions.")
    return user


def _ext(db: Session, eid: int) -> Extension:
    e = db.get(Extension, eid)
    if e is None:
        raise HTTPException(404, "No such extension")
    return e


def _refused(e: extmgr.Refused):
    raise HTTPException(422, str(e))


def _pushed(db: Session) -> None:
    """The phone system picks changes up at its next sync (every minute); nothing to restart."""


@router.get("")
def list_all(q: str = "", category: str = "", status: str = "", user: User = Depends(current_user), db: Session = Depends(get_db)):
    _who(user)
    extmgr.ensure_all(db)
    db.commit()
    st = select(Extension)
    if category:
        st = st.where(Extension.category == category)
    if status:
        st = st.where(Extension.status == status)
    if q.strip():
        like = f"%{q.strip()}%"
        st = st.where(or_(Extension.number.like(like), Extension.name.ilike(like), Extension.department.ilike(like), Extension.location.ilike(like)))
    rows = list(db.scalars(st.order_by(Extension.number)))
    pend = {}
    for d in db.scalars(select(PhoneDevice).where(PhoneDevice.status == "pending")):
        pend[d.extension] = pend.get(d.extension, 0) + 1
    return {"extensions": [{**extmgr.as_dict(db, e), "devices_waiting": pend.get(e.number, 0)} for e in rows],
            "categories": extmgr.CATEGORIES, "services": {k: v[1] for k, v in extmgr.SERVICES.items()}, "limits": extmgr.LIMITS,
            "params": sorted(extmgr.PARAMS), "templates": [{"id": t.id, "name": t.name, "category": t.category, "by": t.by} for t in
                                                           db.scalars(select(ExtensionTemplate).order_by(ExtensionTemplate.name))],
            "can_edit": roles.profile_name(user) in EDIT}


@router.get("/{eid:int}")
def one(eid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    _who(user)
    e = _ext(db, eid)
    vers = [{"version": v.version, "by": v.by, "at": v.at.isoformat(timespec="minutes"), "reason": v.reason}
            for v in db.scalars(select(ExtensionVersion).where(ExtensionVersion.extension_id == e.id).order_by(ExtensionVersion.version.desc()))]
    devs = [{"id": d.id, "kind": d.kind, "label": d.label, "status": d.status, "first_ip": d.first_ip, "last_ip": d.last_ip,
             "first_seen": d.first_seen.isoformat(timespec="minutes"), "last_seen": d.last_seen.isoformat(timespec="minutes"), "decided_by": d.decided_by}
            for d in db.scalars(select(PhoneDevice).where(PhoneDevice.extension == e.number).order_by(PhoneDevice.last_seen.desc()))]
    return {**extmgr.as_dict(db, e), "versions": vers, "devices": devs}


@router.post("")
def create(request: Request, number: str = Body(...), category: str = Body(...), name: str = Body(...), targets: list = Body([]),
           department: str = Body(""), location: str = Body(""), valid_until: str | None = Body(None), template_id: int | None = Body(None),
           user: User = Depends(current_user), db: Session = Depends(get_db)):
    _who(user, EDIT)
    v = {"targets": targets} if category in ("department", "reception", "virtual") else {}
    if department:
        v["department"] = department
    if location:
        v["location"] = location
    if valid_until:
        v["valid_until"] = valid_until
    try:
        e = extmgr.create_shared(db, number.strip(), category, name, v, user.username)
        if template_id:
            t = db.get(ExtensionTemplate, template_id)
            if t is None:
                raise extmgr.Refused("No such template")
            res = extmgr.apply_template(db, t, [e], user.username)
            if res["refused"]:
                raise extmgr.Refused(next(iter(res["refused"].values())))
    except extmgr.Refused as err:
        _refused(err)
    audit(db, user, "extension_changed", e.number, f"created {category}", client_ip(request))
    db.commit()
    return extmgr.as_dict(db, e)


@router.post("/{eid:int}")
def change(eid: int, request: Request, value: dict = Body(..., embed=True), reason: str = Body("", embed=True),
           user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Change only what is sent: one switch, one limit, one parameter (empty value removes that parameter only)."""
    _who(user, EDIT)
    e = _ext(db, eid)
    try:
        changed = extmgr.apply(db, e, value, user.username, reason[:200])
    except extmgr.Refused as err:
        _refused(err)
    if changed:
        audit(db, user, "extension_changed", e.number, ", ".join(changed)[:300], client_ip(request))
    db.commit()
    return {**extmgr.as_dict(db, e), "changed": changed}


@router.get("/{eid:int}/compare")
def compare(eid: int, a: int, b: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    _who(user)
    e = _ext(db, eid)
    va = db.scalar(select(ExtensionVersion).where(ExtensionVersion.extension_id == e.id, ExtensionVersion.version == a))
    vb = db.scalar(select(ExtensionVersion).where(ExtensionVersion.extension_id == e.id, ExtensionVersion.version == b))
    if va is None or vb is None:
        raise HTTPException(404, "No such version")
    return {"a": a, "b": b, "differences": extmgr.compare(va.snapshot, vb.snapshot)}


@router.post("/{eid:int}/restore")
def restore(eid: int, request: Request, version: int = Body(..., embed=True), user: User = Depends(current_user), db: Session = Depends(get_db)):
    _who(user, EDIT)
    e = _ext(db, eid)
    try:
        changed = extmgr.restore(db, e, version, user.username)
    except extmgr.Refused as err:
        _refused(err)
    audit(db, user, "extension_restored", e.number, f"version {version}: {', '.join(changed)[:250]}", client_ip(request))
    db.commit()
    return {**extmgr.as_dict(db, e), "changed": changed}


@router.post("/{eid:int}/copy-to")
def copy_to(eid: int, request: Request, numbers: list = Body(...), parts: list = Body(["services", "limits", "params"]),
            user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Copy this extension's switches, limits and/or parameters to other extensions."""
    _who(user, EDIT)
    e = _ext(db, eid)
    t = ExtensionTemplate(name=f"(copy of {e.number})", services=extmgr.effective(e)[0], limits=extmgr.effective(e)[1], params=extmgr.effective(e)[2], by=user.username)
    targets = list(db.scalars(select(Extension).where(Extension.number.in_([str(n) for n in numbers][:500]))))
    res = extmgr.apply_template(db, t, targets, user.username, tuple(p for p in parts if p in ("services", "limits", "params")))
    audit(db, user, "extension_changed", e.number, f"copied to {len(res['applied'])} extensions", client_ip(request))
    db.commit()
    return res


@router.post("/{eid:int}/revoke-password")
def revoke_password(eid: int, request: Request, reason: str = Body(..., embed=True, min_length=5, max_length=200),
                    user: User = Depends(current_user), db: Session = Depends(get_db)):
    _who(user, EDIT + ("security_admin",))
    e = _ext(db, eid)
    if e.user_id is None:
        raise HTTPException(422, "Only a person's phone has a password")
    extmgr.revoke_credentials(db, e, user.username, reason)
    audit(db, user, "extension_password_replaced", e.number, reason, client_ip(request))
    db.commit()
    return {**extmgr.as_dict(db, e), "message": "New phone password: browser phones get it at their next sign-in; desk phones must be set up again "
                                                "(Staff & access › phone sign-in). The old password stops working within a minute."}


@router.post("/devices/{did}")
def device(did: int, request: Request, action: str = Body(..., embed=True), user: User = Depends(current_user), db: Session = Depends(get_db)):
    _who(user, EDIT + ("security_admin",))
    d = db.get(PhoneDevice, did)
    if d is None:
        raise HTTPException(404, "No such device")
    if action not in ("approve", "revoke"):
        raise HTTPException(422, "approve or revoke")
    e = db.scalar(select(Extension).where(Extension.number == d.extension))
    if action == "approve" and e is not None and extmgr.count_devices(db, d.extension) >= int(extmgr.effective(e)[1]["max_devices"]):
        raise HTTPException(422, "This extension already has as many phones as it may: revoke one first, or allow more")
    d.status, d.decided_by = ("approved" if action == "approve" else "revoked"), user.username
    audit(db, user, f"phone_device_{action}d", d.extension, f"{d.label} {d.last_ip or ''}", client_ip(request))
    db.commit()
    return {"ok": True, "status": d.status}


# ------------------------------------------------------------------ templates
@router.post("/templates")
def new_template(request: Request, from_id: int = Body(...), name: str = Body(...), user: User = Depends(current_user), db: Session = Depends(get_db)):
    _who(user, EDIT)
    try:
        t = extmgr.template_from(db, _ext(db, from_id), name, user.username)
    except extmgr.Refused as err:
        _refused(err)
    audit(db, user, "extension_changed", None, f"template {t.name} saved", client_ip(request))
    db.commit()
    return {"id": t.id, "name": t.name}


@router.post("/templates/{tid}/apply")
def apply_template(tid: int, request: Request, numbers: list = Body([]), category: str = Body(""), department: str = Body(""),
                   parts: list = Body(["services", "limits", "params"]), user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Apply to listed extensions, or to every extension of a category and/or department."""
    _who(user, EDIT)
    t = db.get(ExtensionTemplate, tid)
    if t is None:
        raise HTTPException(404, "No such template")
    st = select(Extension)
    if numbers:
        st = st.where(Extension.number.in_([str(n) for n in numbers][:500]))
    elif category or department:
        if category:
            st = st.where(Extension.category == category)
        if department:
            st = st.where(Extension.department == department)
    else:
        raise HTTPException(422, "Say which extensions: numbers, a category or a department")
    res = extmgr.apply_template(db, t, list(db.scalars(st)), user.username, tuple(p for p in parts if p in ("services", "limits", "params")))
    audit(db, user, "extension_changed", None, f"template {t.name} applied to {len(res['applied'])}", client_ip(request))
    db.commit()
    return res


@router.delete("/templates/{tid}")
def delete_template(tid: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    _who(user, EDIT)
    t = db.get(ExtensionTemplate, tid)
    if t is None:
        raise HTTPException(404, "No such template")
    db.delete(t)
    audit(db, user, "extension_changed", None, f"template {t.name} deleted", client_ip(request))
    db.commit()
    return {"ok": True}


# ------------------------------------------------------------------ import / export
@router.get(".csv")
def export(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    _who(user)
    rows = list(db.scalars(select(Extension).order_by(Extension.number)))
    audit(db, user, "extensions_exported", None, f"{len(rows)} extensions", client_ip(request))
    db.commit()
    return Response(extmgr.export_csv(rows), media_type="text/csv", headers={"Content-Disposition": 'attachment; filename="fastcc-extensions.csv"'})


@router.post("/import")
async def import_(request: Request, file: UploadFile = File(...), apply: bool = False, user: User = Depends(current_user), db: Session = Depends(get_db)):
    _who(user, EDIT)
    text = (await file.read()).decode("utf-8-sig", "replace")
    try:
        res = extmgr.import_csv(db, text, user.username, dry_run=not apply)
    except extmgr.Refused as err:
        _refused(err)
    if apply and res.get("ok"):
        audit(db, user, "extension_changed", None, f"import: {res.get('created', 0)} created, {res.get('updated', 0)} changed", client_ip(request))
        db.commit()
    else:
        db.rollback()
    return res
