"""The Workspace: one screen per role for voice, WhatsApp, Telegram and email.

  Agent       softphone, channel bar, inbox, customer and payout lookup, quick replies, wrap-up codes, recent calls
  Supervisor  + live queues, agents and their channel load, listen / coach / join, SLA alerts, reassigning conversations, cases and calls
  Manager     + cross-channel figures, carrier health, SLA compliance, queue membership and routing
"""
from __future__ import annotations

import os
import re
import statistics
from datetime import datetime, timedelta

import httpx
from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import channels, phone, regional, settings_store
from . import trunks as tk
from .db import get_db
from .models import Call, Case, ChannelMessage, Conversation, Customer, LiveCall, User
from .security import audit, mask_name, require, sees_full_pii
from . import secrets_service as _sv

router = APIRouter(prefix="/api")
ROLES = ("agent", "supervisor", "manager", "admin")
LEADS = ("supervisor", "manager", "admin")
OPS = ("manager", "admin")
CHANNELS = ("whatsapp", "telegram", "email", "sms", "webchat", "appchat")


def _ip(r: Request):
    return r.client.host if r.client else None


def wcfg(db: Session) -> dict:
    return settings_store.get(db, "workspace")


def _today_utc(db: Session) -> datetime:
    z = regional.tz(db)
    return regional.utc_bounds(regional.local_today(z), regional.local_today(z), z)[0]


def _my_queues(db: Session, user: User) -> set[str]:
    from . import pbx
    ext = phone.extension(db, user)
    return {q for q, members in pbx.queue_members(db, pbx.cfg(db)).items() if ext in members}


# ------------------------------------------------------------------ everyone
@router.get("/workspace")
def workspace(user: User = Depends(require(*ROLES)), db: Session = Depends(get_db)):
    c = channels.cfg(db)
    lead = user.role in LEADS
    board = phone.board(db)
    mine = _my_queues(db, user)
    waiting = [r for r in board["calls"] if r["state"] == "waiting" and (lead or r["queue"] in mine)]
    my_call = next((r for r in board["calls"] if (r.get("agent") or {}).get("ext") == phone.extension(db, user) and r["state"] in ("talking", "dialing")), None)
    vis = channels.visible(user)
    ch = {}
    for name in CHANNELS:
        base = select(func.count()).select_from(Conversation).where(Conversation.channel == name, Conversation.status != "closed", vis)
        ch[name] = {"enabled": bool(c[name].get("enabled")), "unassigned": db.scalar(base.where(Conversation.assigned_to.is_(None))) or 0,
                    "mine": db.scalar(base.where(Conversation.assigned_to == user.username)) or 0,
                    "unread": db.scalar(select(func.coalesce(func.sum(Conversation.unread), 0)).where(
                        Conversation.channel == name, Conversation.status != "closed", vis,
                        (Conversation.assigned_to == user.username) | Conversation.assigned_to.is_(None))) or 0}
    from .main import AGENT_STATUSES
    from . import switchboard
    return {"role": user.role, "me": {"id": user.id, "name": user.full_name, "username": user.username, "ext": phone.extension(db, user), "status": user.status,
                   "reason": user.status_reason or ""},
            "statuses": AGENT_STATUSES, "pause_reasons": switchboard.pause_reasons(db), "can": {"team": lead, "ops": user.role in OPS, "voice": user.role in phone.PHONE_ROLES},
            "channels": {"voice": {"enabled": phone.configured(), "waiting": len(waiting), "talking": board["counts"]["talking"],
                                   "longest_wait_s": max([r["waiting_seconds"] or 0 for r in waiting], default=0), "my_call": my_call,
                                   "my_queues": sorted(mine)}, **ch},
            "campaigns": _my_campaigns(db, user),
            "dispositions": wcfg(db)["dispositions"], "case_types": list(settings_store.get(db, "sla")["category_priority"]),
            "at": datetime.utcnow().isoformat(timespec="seconds") + "Z"}


def _my_campaigns(db: Session, user: User) -> dict:
    """8.6: running outbound campaigns this person may call for, and how many customers wait."""
    from . import campaigns
    from .models import CampaignContact
    ks = campaigns.my_campaigns(db, user) if user.role in phone.PHONE_ROLES else []
    n = db.scalar(select(func.count()).select_from(CampaignContact).where(CampaignContact.campaign_id.in_([k.id for k in ks]), CampaignContact.status == "pending")) if ks else 0
    return {"running": len(ks), "waiting": n or 0}


@router.get("/workspace/calls")
def recent_calls(user: User = Depends(require(*ROLES)), db: Session = Depends(get_db)):
    """My calls in the last 24 hours (newest first), with what's needed to call back and to finish the wrap-up."""
    since = datetime.utcnow() - timedelta(hours=24)
    rows = db.scalars(select(Call).where(Call.agent_id == user.id, Call.started_at >= since).order_by(Call.started_at.desc()).limit(40))
    full = sees_full_pii(user)
    out = []
    for k in rows:
        cu = db.get(Customer, k.customer_id) if k.customer_id else None
        out.append({"id": k.id, "uniqueid": k.external_id, "at": k.started_at.isoformat(timespec="seconds") + "Z", "direction": k.direction,
                    "queue": k.queue, "service": k.service_line, "language": k.language, "seconds": k.handle_s or 0, "wait_s": k.wait_s or 0,
                    "disposition": k.disposition, "resolved": k.first_contact_resolved, "note": k.summary,
                    "customer": {"id": cu.id, "name": cu.full_name if full else mask_name(cu.full_name)} if cu else None})
    return out


@router.post("/workspace/wrapup")
def wrapup(request: Request, uniqueid: str = Body(..., embed=True, max_length=80), disposition: str = Body(..., embed=True),
           note: str = Body("", embed=True, max_length=2000), resolved: bool | None = Body(None, embed=True),
           customer_id: str | None = Body(None, embed=True), case_category: str | None = Body(None, embed=True),
           next_status: str | None = Body(None, embed=True), user: User = Depends(require(*ROLES)), db: Session = Depends(get_db)):
    """Wrap-up code for a call I took (or, for supervisors, anyone's), with an optional note, resolution, customer and case."""
    from .main import AGENT_STATUSES
    from .sla import create_case
    from .telephony import ingest_call_event
    codes = {d["code"]: d for d in wcfg(db)["dispositions"]}
    if disposition not in codes:
        raise HTTPException(422, "Choose a wrap-up code from the list")
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", uniqueid):
        raise HTTPException(422, "Unknown call")
    c = db.scalar(select(Call).where(Call.external_id == uniqueid))
    if c and c.agent_id not in (None, user.id) and user.role not in LEADS:
        raise HTTPException(403, "This call was handled by someone else")
    if customer_id and not db.get(Customer, customer_id):
        raise HTTPException(404, "No such customer")
    c = ingest_call_event(db, {"external_id": uniqueid, "disposition": disposition, "summary": note.strip() or None,
                               "handled_by": (c.handled_by if c else "human"), "agent_username": (None if c and c.agent_id else user.username)})
    if resolved is not None:
        c.first_contact_resolved = bool(resolved)
    if customer_id:
        c.customer_id = customer_id
    case_id = None
    if case_category or codes[disposition].get("case"):
        cat = case_category or codes[disposition]["case"]
        if cat not in settings_store.get(db, "sla")["category_priority"]:
            raise HTTPException(422, "Unknown case type")
        cs = create_case(db, cat, customer_id=c.customer_id, created_by=user.username, description=f"From a call ({codes[disposition]['label']}). {note}".strip(),
                         source_call_id=c.id, assignee_id=user.id if user.role == "agent" else None)
        case_id = cs.id
    audit(db, user, "call_wrapup", uniqueid, f"{disposition}{' case ' + case_id if case_id else ''}", _ip(request))
    if next_status in AGENT_STATUSES and user.role in phone.PHONE_ROLES:
        user.status = next_status
    db.commit()
    return {"id": c.id, "disposition": c.disposition, "case_id": case_id, "status": user.status}


@router.get("/workspace/customer-lookup")
def customer_lookup(q: str = Query(..., min_length=2, max_length=60), user: User = Depends(require(*ROLES)), db: Session = Depends(get_db)):
    """Find a customer by ID or phone (any country) for the side panel."""
    from .api_v2 import _cust_row
    digits = "".join(ch for ch in q if ch.isdigit())
    cond = [Customer.id.ilike(f"%{q.strip()}%")]
    if len(digits) >= 6:
        cond.append(Customer.phone.like(f"%{digits[-9:]}"))
    from sqlalchemy import or_
    from .models import TransferSnapshot
    out = []
    for c in db.scalars(select(Customer).where(or_(*cond)).limit(10)):
        tx = db.scalars(select(TransferSnapshot).where(TransferSnapshot.customer_id == c.id).order_by(TransferSnapshot.created_at.desc()).limit(5))
        out.append(_cust_row(c, user) | {"risk": c.risk_level, "payouts": [{"ref": t.ref, "at": t.created_at.isoformat(timespec="minutes") + "Z",
                                                                             "amount_usd": t.amount_usd, "channel": t.payout_channel, "provider": t.provider,
                                                                             "status": t.status} for t in tx]})   # 8.4.7: payout history
    return out


# ------------------------------------------------------------------ supervisors
def _alerts(db: Session, now: datetime) -> list[dict]:
    w = wcfg(db)
    out = []
    names = {u.username: u.full_name for u in db.scalars(select(User))}
    ids = {u.id: u.full_name for u in db.scalars(select(User))}
    for c in db.scalars(select(Case).where(Case.resolved_at.is_(None), Case.due_at < now + timedelta(hours=w["case_warning_hours"])).order_by(Case.due_at).limit(50)):
        out.append({"kind": "case", "id": c.id, "level": "breach" if c.due_at < now else "risk", "title": f"{c.id} · {c.category} · {c.priority}",
                    "due": c.due_at.isoformat(timespec="seconds") + "Z", "owner": ids.get(c.assignee_id), "owner_id": c.assignee_id})
    convs = list(db.scalars(select(Conversation).where(Conversation.status != "closed").order_by(Conversation.last_message_at).limit(500)))
    for cv in convs:
        last = db.scalar(select(ChannelMessage).where(ChannelMessage.conversation_id == cv.id, ChannelMessage.direction != "note")
                         .order_by(ChannelMessage.created_at.desc()))
        if not last or last.direction != "in":
            continue                                    # the customer isn't waiting for us
        target = int(w["first_response_minutes"].get(cv.channel, 15))
        waited = (now - last.created_at).total_seconds() / 60
        if waited < target / 2:
            continue
        due = last.created_at + timedelta(minutes=target)
        out.append({"kind": "conversation", "id": cv.id, "channel": cv.channel, "level": "breach" if waited >= target else "risk",
                    "title": f"{channels.NAMES[cv.channel]} · {cv.contact_name or 'customer'} waiting {int(waited)} min", "due": due.isoformat(timespec="seconds") + "Z",
                    "owner": names.get(cv.assigned_to) if cv.assigned_to else None, "owner_username": cv.assigned_to})
    sl = settings_store.get(db, "telephony").get("service_level_seconds", 30)
    for r in phone.board(db)["calls"]:
        if r["state"] == "waiting" and (r["waiting_seconds"] or 0) >= sl:
            out.append({"kind": "call", "id": r["id"], "level": "breach" if (r["waiting_seconds"] or 0) >= 2 * sl else "risk",
                        "title": f"Call waiting {r['waiting_seconds']} s in {r['queue'] or 'a queue'}", "due": None, "queue": r["queue"]})
    order, kinds = {"breach": 0, "risk": 1}, {"call": 0, "conversation": 1, "case": 2}
    return sorted(out, key=lambda a: (order[a["level"]], kinds[a["kind"]], a.get("due") or ""))   # people waiting now come first


@router.get("/workspace/team")
def team(user: User = Depends(require(*LEADS)), db: Session = Depends(get_db)):
    now = datetime.utcnow()
    board = phone.board(db)
    load = {}
    for name, who, n in db.execute(select(Conversation.channel, Conversation.assigned_to, func.count()).where(Conversation.status != "closed")
                                   .group_by(Conversation.channel, Conversation.assigned_to)).all():
        if who:
            load.setdefault(who, {})[name] = n
    users = {u.id: u for u in db.scalars(select(User))}
    staff = []
    for s in board["staff"]:
        u = users.get(s["id"])
        staff.append({**s, "username": u.username if u else None, "load": load.get(u.username if u else "", {}),
                      "open_conversations": sum(load.get(u.username if u else "", {}).values())})
    unassigned = {name: db.scalar(select(func.count()).select_from(Conversation).where(Conversation.channel == name, Conversation.status != "closed",
                                                                                      Conversation.assigned_to.is_(None))) or 0 for name in CHANNELS}
    from . import pbx
    return {"board": {**board, "staff": staff}, "unassigned": unassigned, "alerts": _alerts(db, now), "queues": [q["name"] for q in pbx.cfg(db)["queues"]],
            "assignable": [{"id": u.id, "username": u.username, "name": u.full_name, "role": u.role} for u in users.values()
                           if u.active and u.role in ("agent", "supervisor")],
            "can_move_calls": bool(_sv.secret("pbx/ami-password", "api_workspace")), "at": now.isoformat(timespec="seconds") + "Z"}


@router.post("/live/calls/{uniqueid}/move")
async def move_call(uniqueid: str, request: Request, to: str = Body(..., embed=True), target: str = Body(..., embed=True, max_length=40),
                    user: User = Depends(require(*LEADS)), db: Session = Depends(get_db)):
    """Reassign a call that is waiting or in progress: to a person (rings their phone now) or to another queue."""
    from . import ami, pbx
    if not re.fullmatch(r"[0-9.]{3,40}", uniqueid):
        raise HTTPException(404, "No such call")
    lc = db.get(LiveCall, uniqueid)
    if not lc:
        raise HTTPException(404, "That call has ended")
    if to == "agent":
        u = db.scalar(select(User).where(User.username == target, User.active.is_(True)))
        if not u or u.role not in phone.PHONE_ROLES:
            raise HTTPException(404, "No such person with a phone")
        ctx, exten, label = "cc-staff", phone.extension(db, u), u.full_name
    elif to == "queue":
        if target not in {q["name"] for q in pbx.cfg(db)["queues"]}:
            raise HTTPException(404, "No such queue")
        ctx, exten, label = "cc-queue-in", target, target
    else:
        raise HTTPException(422, "to must be agent or queue")
    url = os.environ.get("CC_ARI_URL", "").rstrip("/")
    if not url:
        raise HTTPException(503, "The phone system isn't connected")
    try:
        async with httpx.AsyncClient(timeout=4) as c:
            r = await c.get(f"{url}/ari/channels/{uniqueid}", auth=(os.environ.get("CC_ARI_USER", ""), _sv.secret("pbx/ari-password", "api_workspace")))
        if r.status_code == 404:
            raise HTTPException(404, "That call has ended")
        name = r.json()["name"]
        await ami.redirect(name, ctx, exten)
    except ami.AmiError as e:
        raise HTTPException(503, str(e))
    except (httpx.HTTPError, KeyError, ValueError) as e:
        raise HTTPException(503, f"The phone system isn't answering ({type(e).__name__})")
    audit(db, user, "call_moved", uniqueid, f"{lc.state} call from {lc.queue or '-'} to {to} {target}", _ip(request))
    lc.state, lc.queue = ("waiting", target) if to == "queue" else (lc.state, lc.queue)
    db.commit()
    return {"ok": True, "detail": f"Moved to {label}."}


# ------------------------------------------------------------------ managers
def _voice(db: Session, since: datetime) -> dict:
    rows = list(db.scalars(select(Call).where(Call.started_at >= since, Call.direction == "inbound")))
    sl = settings_store.get(db, "telephony").get("service_level_seconds", 30)
    ans = [c for c in rows if c.handled_by in ("human", "ai_then_human")]
    ab = [c for c in rows if c.handled_by == "abandoned"]
    out_n = db.scalar(select(func.count()).select_from(Call).where(Call.started_at >= since, Call.direction == "outbound")) or 0
    by_service = {}
    for c in rows:
        k = c.service_line or "(no service line)"
        d = by_service.setdefault(k, {"service": k, "calls": 0, "answered": 0, "abandoned": 0})
        d["calls"] += 1
        d["answered"] += c in ans
        d["abandoned"] += c in ab
    return {"inbound": len(rows), "outbound": out_n, "answered_by_people": len(ans), "by_ai": sum(c.handled_by == "ai" for c in rows),
            "abandoned": len(ab), "abandon_pct": round(100 * len(ab) / len(rows), 1) if rows else None,
            "asa_s": round(sum(c.wait_s or 0 for c in ans) / len(ans)) if ans else None,
            "aht_s": round(sum(c.handle_s or 0 for c in ans) / len(ans)) if ans else None,
            "service_level_pct": round(100 * sum((c.wait_s or 0) <= sl for c in ans) / len(ans)) if ans else None, "service_level_seconds": sl,
            "by_service": sorted(by_service.values(), key=lambda d: -d["calls"])}


def _messaging(db: Session, since: datetime) -> dict:
    w = wcfg(db)
    out = {}
    for name in CHANNELS:
        convs = list(db.scalars(select(Conversation).where(Conversation.channel == name, Conversation.created_at >= since)))
        cin = db.scalar(select(func.count()).select_from(ChannelMessage).join(Conversation, Conversation.id == ChannelMessage.conversation_id)
                        .where(Conversation.channel == name, ChannelMessage.direction == "in", ChannelMessage.created_at >= since)) or 0
        cout = db.scalar(select(func.count()).select_from(ChannelMessage).join(Conversation, Conversation.id == ChannelMessage.conversation_id)
                         .where(Conversation.channel == name, ChannelMessage.direction == "out", ChannelMessage.author != "auto-reply",
                                ChannelMessage.status != "call", ChannelMessage.created_at >= since)) or 0
        firsts = []
        for cv in convs:
            first_in = db.scalar(select(ChannelMessage.created_at).where(ChannelMessage.conversation_id == cv.id, ChannelMessage.direction == "in")
                                 .order_by(ChannelMessage.created_at))
            if not first_in:
                continue
            reply = db.scalar(select(ChannelMessage.created_at).where(ChannelMessage.conversation_id == cv.id, ChannelMessage.direction == "out",
                                                                      ChannelMessage.author != "auto-reply", ChannelMessage.created_at >= first_in)
                              .order_by(ChannelMessage.created_at))
            if reply:
                firsts.append((reply - first_in).total_seconds() / 60)
        target = int(w["first_response_minutes"].get(name, 15))
        out[name] = {"conversations": len(convs), "messages_in": cin, "messages_out": cout,
                     "first_response_median_min": round(statistics.median(firsts), 1) if firsts else None,
                     "first_response_within_target_pct": round(100 * sum(f <= target for f in firsts) / len(firsts)) if firsts else None,
                     "target_min": target,
                     "open_now": db.scalar(select(func.count()).select_from(Conversation).where(Conversation.channel == name, Conversation.status != "closed")) or 0}
    return out


@router.get("/workspace/ops")
def ops(days: int = Query(1, ge=1, le=90), user: User = Depends(require(*OPS)), db: Session = Depends(get_db)):
    from . import pbx
    now = datetime.utcnow()
    since = _today_utc(db) if days == 1 else now - timedelta(days=days)
    resolved = list(db.scalars(select(Case).where(Case.resolved_at >= now - timedelta(days=30))))
    by_p = {}
    for c in db.scalars(select(Case).where(Case.resolved_at.is_(None))):
        d = by_p.setdefault(c.priority, {"priority": c.priority, "open": 0, "overdue": 0})
        d["open"] += 1
        d["overdue"] += c.due_at < now
    st = settings_store.get(db, "pbx_status")
    trunk_rows = [{"name": t["name"], "enabled": t["enabled"], "country": t.get("country") or "", "prefixes": t.get("prefixes") or [],
                   "status": tk.status_for(t, st)} for t in tk.stored(db)]
    c = pbx.cfg(db)
    members = pbx.queue_members(db, c)
    exts = pbx.extensions(db)
    ch = channels.cfg(db)
    return {"since": since.isoformat(timespec="seconds") + "Z", "days": days, "voice": _voice(db, since), "messaging": _messaging(db, since),
            "cases": {"open": sum(d["open"] for d in by_p.values()), "overdue": sum(d["overdue"] for d in by_p.values()),
                      "sla_met_30d_pct": round(100 * sum(c2.resolved_at <= c2.due_at for c2 in resolved) / len(resolved)) if resolved else None,
                      "resolved_30d": len(resolved), "by_priority": sorted(by_p.values(), key=lambda d: d["priority"])},
            "carriers": {"trunks": trunk_rows, "status_at": st.get("at"), "whatsapp_calls": channels.calls_on(ch),
                         "channels": {n: bool(ch[n].get("enabled")) for n in CHANNELS}},
            "routing": {"queues": [{"name": q["name"], "label": q["label"], "strategy": q["strategy"], "ring_seconds": q["ring_seconds"],
                                    "max_wait_seconds": q["max_wait_seconds"], "members": members.get(q["name"], {})} for q in c["queues"]],
                        "staff": [{"ext": e, "name": u.full_name, "role": u.role, "status": u.status} for e, u in sorted(exts.items())
                                  if u.role in ("agent", "supervisor")],
                        "settings": settings_store.get(db, "routing"), "workspace": wcfg(db)}}
