"""Phone system (FastPay Blue) settings. Admin: everything. Manager: routing (numbers, queues, ring groups, blocklist,
speed dials) and everyone's phone settings. Supervisors no longer open these pages (decision 1, 23 Dec 2026).
Staff change their own phone settings only if Features > staff_self_service is on."""
from __future__ import annotations

import copy
from datetime import datetime, timedelta

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from . import pbx, phone, regional, settings_store
from .api_v2 import telephony_auth
from .db import get_db
from .models import Call, User
from .security import audit, current_user, mask_phone, require

router = APIRouter(prefix="/api")
SECTIONS_ROUTING = ("numbers", "queues", "ring_groups", "blocklist", "speed_dials")
SECTIONS_ADMIN = ("features", "voicemail_email")


def _ip(r: Request):
    return r.client.host if r.client else None


def manages(me: User, u: User) -> bool:
    if me.role == "admin":
        return True
    if me.role == "manager":
        return u.role != "admin"
    if me.role == "supervisor":
        return u.role in ("agent", "office") and (not me.team or (u.team or "") == me.team)
    return False


def _save(db: Session, me: User, request: Request, section: str, new_cfg: dict, summary: str):
    try:
        checked = pbx.check(db, copy.deepcopy(new_cfg))
    except pbx.Invalid as e:
        raise HTTPException(422, str(e))
    settings_store.put(db, "pbx", {section: checked[section]}, me.username)
    audit(db, me, "pbx_changed", section, summary[:1000], _ip(request))
    db.commit()
    return checked[section]


def _staff_rows(db: Session, me: User) -> list[dict]:
    rows = []
    for u in db.scalars(select(User).where(User.active.is_(True)).order_by(User.full_name)):
        if not phone.has_phone(u):
            continue
        ext = phone.extension(db, u)
        rows.append({"id": u.id, "ext": ext, "name": u.full_name, "role": u.role, "team": u.team or "", "phone": u.phone_type or "browser",
                     "languages": u.languages or "", "settings": pbx.personal(u), "can_edit": manages(me, u)})
    return rows


@router.get("/pbx")
def get_pbx(user: User = Depends(require("admin", "manager")), db: Session = Depends(get_db)):
    c = pbx.cfg(db)
    return {"config": c, "staff": _staff_rows(db, user), "members": pbx.queue_members(db, c),
            "can": {"routing": user.role in ("admin", "manager"), "features": user.role == "admin", "members": True, "team": user.team or ""},
            "options": {"destinations": pbx.DEST_TYPES, "ring_strategies": pbx.STRATEGIES, "queue_strategies": pbx.QUEUE_STRATEGIES, "messages": pbx.MESSAGES},
            "calendar": {**settings_store.get(db, "sla")["calendar"], "timezone": regional.tz_name(db)}, "connected": phone.configured()}


@router.post("/pbx/{section}")
def put_section(section: str, request: Request, value: list | dict = Body(..., embed=True), user: User = Depends(require("admin", "manager")),
                db: Session = Depends(get_db)):
    if section in SECTIONS_ADMIN and user.role != "admin":
        raise HTTPException(403, "Only an administrator can change this")
    if section not in SECTIONS_ROUTING + SECTIONS_ADMIN:
        raise HTTPException(404, "Unknown section")
    c = pbx.cfg(db)
    if isinstance(c[section], list) != isinstance(value, list):
        raise HTTPException(422, f"{section} must be a {'list' if isinstance(c[section], list) else 'set of fields'}")
    if isinstance(value, dict):
        unknown = set(value) - set(c[section])
        if unknown:
            raise HTTPException(422, "Unknown field " + ", ".join(sorted(unknown)))
        value = {**c[section], **value}
    new = {**c, section: value}
    saved = _save(db, user, request, section, new, f"{section}: {len(value) if isinstance(value, list) else ', '.join(sorted(value))}")
    return {"section": section, "value": saved, "applies": "FastPay Blue picks this up within a minute."}


@router.post("/pbx/queues/{name}/members")
def put_queue_members(name: str, request: Request, members: dict = Body(..., embed=True), user: User = Depends(require("admin", "manager")),
                      db: Session = Depends(get_db)):
    """{ext: skill level 0-9 or "off"} for this queue. Supervisors: only people in their team."""
    c = pbx.cfg(db)
    if name not in {q["name"] for q in c["queues"]}:
        raise HTTPException(404, "No such queue")
    exts = pbx.extensions(db)
    for e in members:
        if e not in exts:
            raise HTTPException(422, f"Extension {e} doesn't exist")
        if not manages(user, exts[e]):
            raise HTTPException(403, f"{exts[e].full_name} isn't in your team")
    qm = copy.deepcopy(c.get("queue_members") or {})
    qm.setdefault(name, {}).update(members)
    _save(db, user, request, "queue_members", {**c, "queue_members": qm}, f"{name}: " + ", ".join(f"{e}={p}" for e, p in members.items()))
    return {"queue": name, "members": pbx.queue_members(db, pbx.cfg(db))[name]}


@router.post("/pbx/ring_groups/{number}/members")
def put_group_members(number: str, request: Request, members: list = Body(..., embed=True), user: User = Depends(require("admin", "manager")),
                      db: Session = Depends(get_db)):
    c = pbx.cfg(db)
    groups = copy.deepcopy(c["ring_groups"])
    g = next((x for x in groups if x["number"] == number), None)
    if not g:
        raise HTTPException(404, "No such ring group")
    if user.role == "supervisor" and (not user.team or g.get("team") != user.team):
        raise HTTPException(403, "This ring group isn't your team's")
    g["members"] = members
    saved = _save(db, user, request, "ring_groups", {**c, "ring_groups": groups}, f"ring group {number} members: {', '.join(map(str, members))}")
    return next(x for x in saved if x["number"] == number)


async def _apply_personal(db: Session, me: User, u: User, request: Request, value: dict) -> dict:
    ext = phone.extension(db, u)
    try:
        p = pbx.check_personal(db, ext, {**pbx.personal(u), **value})
    except pbx.Invalid as e:
        raise HTTPException(422, str(e))
    old = pbx.personal(u)
    u.phone_settings = p
    changed = {k: v for k, v in p.items() if old.get(k) != v}
    audit(db, me, "phone_settings", u.username, "; ".join(f"{k}: {old.get(k)!r} -> {v!r}" for k, v in changed.items())[:1000], _ip(request))
    db.commit()
    live = await pbx.push_now(ext, p)
    return {"ext": ext, "settings": p, "applied_now": live}


@router.post("/pbx/phones/{uid}")
async def put_phone_settings(uid: int, request: Request, value: dict = Body(..., embed=True), user: User = Depends(require("admin", "manager")),
                             db: Session = Depends(get_db)):
    u = db.get(User, uid)
    if not u or not u.active or not phone.has_phone(u):
        raise HTTPException(404, "No such phone")
    if not manages(user, u):
        raise HTTPException(403, "You can't change this person's phone")
    return await _apply_personal(db, user, u, request, value)


# ------------------------------------------------------------------ My phone page
@router.get("/phone/mine")
def my_phone(user: User = Depends(require(*phone.PHONE_ROLES)), db: Session = Depends(get_db)):
    ext = phone.extension(db, user)
    c = pbx.cfg(db)
    since = datetime.utcnow() - timedelta(days=14)
    calls = list(db.scalars(select(Call).where(Call.agent_id == user.id, Call.started_at >= since).order_by(Call.started_at.desc()).limit(30)))
    groups = [g for g in c["ring_groups"] if ext in g["members"]]
    queues = [q for q, m in pbx.queue_members(db, c).items() if ext in m]
    f = c["features"]
    return {"extension": ext, "name": user.full_name, "settings": pbx.personal(user), "can_edit": bool(f.get("staff_self_service")),
            "voicemail_pin": pbx.voicemail_pin(ext) if pbx.secret() else None, "ring_groups": [{"number": g["number"], "name": g["name"]} for g in groups],
            "queues": queues, "codes": {"voicemail": f["voicemail_code"], "pickup": f["pickup_code"], "directed_pickup": "**<ext>",
                                        "intercom": f["intercom_prefix"] + "<ext>", "park": f"{f['park_prefix']}01-{f['park_prefix']}{f['park_slots']:02d}",
                                        "retrieve": f"701-{700 + f['park_slots']}", "echo_test": "600"},
            "speed_dials": [{"code": s["code"], "name": s["name"]} for s in c["speed_dials"]],
            "calls": [{"at": x.started_at.isoformat(timespec="minutes"), "direction": x.direction, "queue": x.queue, "intent": x.intent,
                       "seconds": x.handle_s, "outcome": x.disposition or x.handled_by} for x in calls]}


@router.post("/phone/mine")
async def put_my_phone(request: Request, value: dict = Body(..., embed=True), user: User = Depends(require(*phone.PHONE_ROLES)), db: Session = Depends(get_db)):
    if not pbx.cfg(db)["features"].get("staff_self_service"):
        raise HTTPException(403, "Your phone settings are managed by a manager or an administrator")
    return await _apply_personal(db, user, user, request, value)


# ------------------------------------------------------------------ for FastPay Blue
@router.get("/telephony/pbx-config", dependencies=[Depends(telephony_auth)])
def pbx_config(db: Session = Depends(get_db)):
    """Generated Asterisk files (install-asterisk.sh --sync, every minute). No passwords or PINs: placeholders only."""
    return pbx.bundle(db)


# ------------------------------------------------------------------ SIP trunks (administrators)
from . import trunks as tk  # noqa: E402

# Own router, registered before `router`: /api/pbx/{section} would otherwise catch /api/pbx/trunks.
trunk_router = APIRouter(prefix="/api")


def _trunk_rows(db: Session) -> dict:
    st = settings_store.get(db, "pbx_status")
    return {"trunks": [dict(tk.public(t), status=tk.status_for(t, st), endpoint=tk.endpoint(t)) for t in tk.stored(db)],
            "status_at": st.get("at"), "presets": tk.PRESETS, "transports": tk.TRANSPORTS, "auth_modes": tk.AUTH_MODES,
            "codecs": tk.CODECS, "dtmf": tk.DTMF, "media": tk.MEDIA}


def _put_trunks(db: Session, me: User, request: Request, lst: list[dict], summary: str):
    settings_store.put(db, "trunks", {"list": lst}, me.username)
    audit(db, me, "trunk_changed", "trunks", summary[:1000], _ip(request))
    db.commit()


@trunk_router.get("/pbx/trunks")
def get_trunks(user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    return _trunk_rows(db)


@trunk_router.post("/pbx/trunks")
def add_trunk(request: Request, value: dict = Body(..., embed=True), user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    lst = tk.stored(db)
    if len(lst) >= 20:
        raise HTTPException(422, "At most 20 trunks")
    try:
        t = tk.validate(value, None, lst)
    except tk.Invalid as e:
        raise HTTPException(422, str(e))
    _put_trunks(db, user, request, lst + [t], f"added {t['name']} ({t['host']}:{t['port']}/{t['transport']}, {t['auth']})")
    return _trunk_rows(db)


@trunk_router.put("/pbx/trunks/{tid}")
def edit_trunk(tid: str, request: Request, value: dict = Body(..., embed=True), user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    lst = tk.stored(db)
    cur = next((t for t in lst if t["id"] == tid), None)
    if not cur:
        raise HTTPException(404, "No such trunk")
    try:
        t = tk.validate(value, cur, [o for o in lst if o["id"] != tid])
    except tk.Invalid as e:
        raise HTTPException(422, str(e))
    changed = sorted(k for k in t if k != "secret" and t.get(k) != cur.get(k)) + (["password"] if t.get("secret") != cur.get("secret") else [])
    _put_trunks(db, user, request, [t if o["id"] == tid else o for o in lst], f"changed {t['name']}: {', '.join(changed) or 'nothing'}")
    return _trunk_rows(db)


@trunk_router.post("/pbx/trunks/order")
def order_trunks(request: Request, ids: list[str] = Body(..., embed=True), user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    lst = tk.stored(db)
    if sorted(ids) != sorted(t["id"] for t in lst):
        raise HTTPException(422, "Send every trunk once")
    by = {t["id"]: t for t in lst}
    _put_trunks(db, user, request, [by[i] for i in ids], "failover order: " + " > ".join(by[i]["name"] for i in ids))
    return _trunk_rows(db)


@trunk_router.delete("/pbx/trunks/{tid}")
def delete_trunk(tid: str, request: Request, user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    lst = tk.stored(db)
    t = next((t for t in lst if t["id"] == tid), None)
    if not t:
        raise HTTPException(404, "No such trunk")
    _put_trunks(db, user, request, [o for o in lst if o["id"] != tid], f"removed {t['name']}")
    return _trunk_rows(db)


@trunk_router.post("/pbx/trunks/{tid}/test")
def test_trunk(tid: str, request: Request, user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    t = next((t for t in tk.stored(db) if t["id"] == tid), None)
    if not t:
        raise HTTPException(404, "No such trunk")
    steps = tk.test(t)
    audit(db, user, "trunk_tested", t["name"], "; ".join(f"{s['step']}: {s['result']}" for s in steps), _ip(request))
    db.commit()
    return {"steps": steps, "status": tk.status_for(t, settings_store.get(db, "pbx_status"))}


@trunk_router.post("/telephony/pbx-status", dependencies=[Depends(telephony_auth)])
def pbx_status(value: dict = Body(...), db: Session = Depends(get_db)):
    """The PBX reports trunk registrations and reachability every minute (install-asterisk.sh --sync)."""
    st = {"at": datetime.utcnow().isoformat(timespec="seconds"),
          "trunks": tk.parse_status(str(value.get("registrations", ""))[:20000], str(value.get("contacts", ""))[:50000]),
          "version": str(value.get("version", ""))[:32],
          "meta_ranges": int(value.get("meta_ranges") or 0) if str(value.get("meta_ranges") or "0").isdigit() else 0}
    prev = settings_store.get(db, "pbx_status")
    settings_store.put(db, "pbx_status", st, "pbx")
    from . import mailer
    for t in tk.stored(db):
        if not t["enabled"]:
            continue
        before, now_ = tk.status_for(t, prev)["level"], tk.status_for(t, st)["level"]
        if now_ == "bad" and before != "bad":
            mailer.alert(db, f"SIP trunk {t['name']} is down", "high", tk.status_for(t, st)["text"] + ". Calls use the next trunk in the failover order, if there is one.",
                         "/pbx#trunks", ref=f"trunk:{t['id']}")
        elif before == "bad" and now_ == "good":
            mailer.alert(db, f"SIP trunk {t['name']} is working again", "info", tk.status_for(t, st)["text"], "/pbx#trunks", ref=f"trunk:{t['id']}")
    db.commit()
    return {"ok": True}
