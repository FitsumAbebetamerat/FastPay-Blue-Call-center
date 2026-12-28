"""Real-time supervision (8.4.8): the visual switchboard and the wallboard.

Live state comes from Fast Blue CC itself (AMI QueueStatus: callers waiting, each agent's queues, paused or not and why,
last call), joined with the platform's own records (calls in progress, today's calls per queue and per agent). When the
phone system's management interface isn't reachable, the same picture is built from the platform's records alone, so the
boards never go blank; "source" says which.
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import ami, pbx, regional, settings_store
from .models import Call, LiveCall, User
from .phone import PHONE_ROLES, extension

STALE = timedelta(hours=4)
DEVICE = {"0": "unknown", "1": "free", "2": "on_call", "3": "busy", "4": "offline", "5": "offline", "6": "ringing", "7": "on_call", "8": "on_hold"}


def pause_reasons(db: Session) -> list[str]:
    return settings_store.get(db, "telephony").get("pause_reasons") or pbx.PAUSE_REASONS


async def ami_queues(db: Session) -> dict | None:
    """{queue: {"params": {...}, "members": {ext: {...}}, "entries": [...]}} for this tenant's queues, or None."""
    if not ami.configured():
        return None
    try:
        events = await ami.action_list({"Action": "QueueStatus"})
    except ami.AmiError:
        return None
    mine = {pbx.qname(q["name"]): q["name"] for q in pbx.cfg(db)["queues"]}
    out: dict[str, dict] = {}
    for ev in events:
        q = mine.get(ev.get("Queue", ""))
        if not q:
            continue
        box = out.setdefault(q, {"params": {}, "members": {}, "entries": []})
        kind = ev.get("Event")
        if kind == "QueueParams":
            box["params"] = ev
        elif kind == "QueueMember":
            iface = ev.get("Location") or ev.get("Interface") or ""
            ext = iface.split("/")[-1]
            box["members"][ext] = {"penalty": int(ev.get("Penalty") or 0), "dynamic": ev.get("Membership") == "dynamic",
                                   "paused": ev.get("Paused") == "1", "reason": ev.get("PausedReason") or "", "in_call": ev.get("InCall") == "1",
                                   "device": DEVICE.get(ev.get("Status", "0"), "unknown"), "calls": int(ev.get("CallsTaken") or 0),
                                   "last_call": int(ev.get("LastCall") or 0), "last_pause": int(ev.get("LastPause") or 0)}
        elif kind == "QueueEntry":
            box["entries"].append({"position": int(ev.get("Position") or 0), "caller": ev.get("CallerIDNum") or "", "name": ev.get("CallerIDName") or "",
                                   "wait": int(ev.get("Wait") or 0), "priority": int(ev.get("Priority") or 0)})
    return out


def _secs(t: datetime | None) -> int | None:
    return max(0, int((datetime.utcnow() - t).total_seconds())) if t else None


async def snapshot(db: Session) -> dict:
    """Everything the switchboard and the wallboard show."""
    c = pbx.cfg(db)
    live = await ami_queues(db)
    static = pbx.queue_members(db, c)
    now = datetime.utcnow()
    zone = regional.tz(db)
    d = regional.local_today(zone)
    day0 = regional.utc_bounds(d, d, zone)[0]           # midnight in the organisation's time zone
    calls = list(db.scalars(select(LiveCall).where(LiveCall.updated_at >= now - STALE)))
    today = list(db.scalars(select(Call).where(Call.started_at >= day0)))
    names = {q["name"]: q for q in c["queues"]}
    users = [u for u in db.scalars(select(User).where(User.active.is_(True), User.role.in_(PHONE_ROLES)).order_by(User.full_name))]
    by_ext = {extension(db, u): u for u in users}

    queues = []
    for name, q in names.items():
        qn = pbx.qname(name)
        mine_today = [x for x in today if x.queue in (name, qn) and x.direction == "inbound"]
        answered = [x for x in mine_today if x.handled_by in ("human", "ai_then_human")]
        abandoned = [x for x in mine_today if x.handled_by == "abandoned"]
        sl = int(q.get("service_level_seconds") or 30)
        waiting_db = [x for x in calls if x.queue in (name, qn) and x.state == "waiting"]
        talking_db = [x for x in calls if x.queue in (name, qn) and x.state == "talking"]
        box = (live or {}).get(name)
        if box:
            entries = sorted(box["entries"], key=lambda e: e["position"])
            members = box["members"]
        else:
            entries = [{"position": i + 1, "caller": x.caller or "", "name": "", "wait": _secs(x.queued_at or x.started_at) or 0, "priority": x.priority or 0}
                       for i, x in enumerate(sorted(waiting_db, key=lambda x: (-(x.priority or 0), x.queued_at or x.started_at)))]
            members = {}
            for e, pen in static.get(name, {}).items():
                u = by_ext.get(e)
                members[e] = {"penalty": pen, "dynamic": False, "paused": bool(u and u.status != "available"), "reason": (u.status_reason or "") if u else "",
                              "in_call": bool(u and any(x.agent_id == u.id and x.state == "talking" for x in calls)), "device": "unknown",
                              "calls": 0, "last_call": 0, "last_pause": 0}
        free = [e for e, m in members.items() if not m["paused"] and not m["in_call"] and m["device"] not in ("offline", "ringing", "on_call", "busy")]
        on_call = [e for e, m in members.items() if m["in_call"] or m["device"] in ("on_call", "busy", "on_hold")]
        queues.append({
            "name": name, "label": q.get("label") or name, "number": q.get("number") or "", "strategy": q.get("strategy"),
            "waiting": len(entries), "longest_wait": max([e["wait"] for e in entries], default=0), "entries": entries[:20],
            "active_calls": max(len(talking_db), len(on_call)), "agents": len(members), "agents_free": len(free),
            "agents_paused": sum(1 for m in members.values() if m["paused"]), "agents_on_call": len(on_call),
            "members": [{"ext": e, "name": by_ext[e].full_name if e in by_ext else e, **m} for e, m in sorted(members.items(), key=lambda x: (x[1]["penalty"], x[0]))],
            "today": {"offered": len(mine_today), "answered": len(answered), "abandoned": len(abandoned),
                      "abandon_rate": round(100 * len(abandoned) / len(mine_today), 1) if mine_today else 0.0,
                      "avg_wait": round(sum(x.wait_s or 0 for x in answered) / len(answered)) if answered else 0,
                      "avg_talk": round(sum(x.handle_s or 0 for x in answered) / len(answered)) if answered else 0,
                      "max_wait": max([x.wait_s or 0 for x in mine_today], default=0),
                      "service_level": round(100 * sum(1 for x in answered if (x.wait_s or 0) <= sl) / len(answered)) if answered else None,
                      "service_level_seconds": sl},
            "max_callers": q.get("max_callers") or 0, "max_wait": q.get("max_wait_seconds")})

    agents = []
    for e, u in by_ext.items():
        in_queues = []
        last_call = 0
        paused = False
        reason = u.status_reason or ""
        device = "unknown"
        for qd in queues:
            m = next((m for m in qd["members"] if m["ext"] == e), None)
            if m:
                in_queues.append({"queue": qd["name"], "label": qd["label"], "penalty": m["penalty"], "dynamic": m["dynamic"], "paused": m["paused"]})
                last_call = max(last_call, m["last_call"])
                paused = paused or m["paused"]
                reason = reason or m["reason"]
                if m["device"] != "unknown":
                    device = m["device"]
        call = next((x for x in calls if x.agent_id == u.id and x.state == "talking"), None)
        mine = [x for x in today if x.agent_id == u.id]
        idle = None
        if not call and u.status == "available":
            ends = [x.started_at + timedelta(seconds=(x.wait_s or 0) + (x.handle_s or 0)) for x in mine]
            marks = [t for t in [max(ends) if ends else None, u.status_since, datetime.utcfromtimestamp(last_call) if last_call else None] if t]
            idle = _secs(max(marks)) if marks else None
        agents.append({"id": u.id, "name": u.full_name, "ext": e, "role": u.role, "status": u.status, "reason": reason if (paused or u.status == "break") else "",
                       "since": _secs(u.status_since), "device": device, "on_call": call.uniqueid if call else None,
                       "caller": (call.caller or "") if call else "", "call_queue": (call.queue or "") if call else "",
                       "talk_seconds": _secs(call.answered_at) if call else None, "idle_seconds": idle,
                       "calls_today": len(mine), "talk_today": sum(x.handle_s or 0 for x in mine),
                       "queues": in_queues, "paused": paused or u.status in ("break", "offline")})

    tot = {"waiting": sum(q["waiting"] for q in queues), "longest_wait": max([q["longest_wait"] for q in queues], default=0),
           "active_calls": sum(1 for x in calls if x.state == "talking"), "offered": sum(q["today"]["offered"] for q in queues),
           "answered": sum(q["today"]["answered"] for q in queues), "abandoned": sum(q["today"]["abandoned"] for q in queues),
           "agents_available": sum(1 for a in agents if a["status"] == "available" and not a["on_call"]),
           "agents_on_call": sum(1 for a in agents if a["on_call"]), "agents_paused": sum(1 for a in agents if a["status"] == "break"),
           "agents_logged_in": sum(1 for a in agents if a["status"] != "offline")}
    tot["abandon_rate"] = round(100 * tot["abandoned"] / tot["offered"], 1) if tot["offered"] else 0.0
    ans = [x for x in today if x.direction == "inbound" and x.handled_by in ("human", "ai_then_human")]
    tot["avg_wait"] = round(sum(x.wait_s or 0 for x in ans) / len(ans)) if ans else 0
    sl = settings_store.get(db, "telephony").get("service_level_seconds", 30)
    tot["service_level"] = round(100 * sum(1 for x in ans if (x.wait_s or 0) <= sl) / len(ans)) if ans else None
    from . import callbacks       # 8.5: callers waiting to be called back count as customers still waiting
    cb = callbacks.counts(db)
    tot["callbacks_open"], tot["callbacks_overdue"] = cb["open"], cb["overdue"]
    return {"queues": queues, "agents": agents, "totals": tot, "source": "live" if live is not None else "records",
            "pause_reasons": pause_reasons(db), "at": int(time.time())}


# ------------------------------------------------------------------ actions
async def add_member(db: Session, queue: str, ext: str, penalty: int, name: str) -> dict:
    """A dynamic agent: joins the queue now (stays after a restart: persistentmembers)."""
    await ami.checked({"Action": "QueueAdd", "Queue": pbx.qname(queue), "Interface": f"PJSIP/{ext}", "Penalty": str(penalty),
                       "MemberName": name[:40] or ext, "StateInterface": f"PJSIP/{ext}"})
    return {"queue": queue, "ext": ext, "dynamic": True}


async def remove_member(db: Session, queue: str, ext: str, dynamic: bool, who: str = "switchboard") -> dict:
    if dynamic:
        await ami.checked({"Action": "QueueRemove", "Queue": pbx.qname(queue), "Interface": f"PJSIP/{ext}"})
        return {"removed": True, "now": True}
    # a static member (from languages or the Phone system page): take them out of the configuration (within a minute) and
    # stop their calls from this queue at once
    c = pbx.cfg(db)
    c.setdefault("queue_members", {}).setdefault(queue, {})[ext] = "off"
    settings_store.put(db, "pbx", pbx.check(db, c), who)
    try:
        await ami.checked({"Action": "QueuePause", "Queue": pbx.qname(queue), "Interface": f"PJSIP/{ext}", "Paused": "true", "Reason": "Removed by supervisor"})
        now = True
    except ami.AmiError:
        now = False
    return {"removed": True, "now": now}


async def pause(ext: str, paused: bool, reason: str = "", queue: str | None = None) -> dict:
    f = {"Action": "QueuePause", "Interface": f"PJSIP/{ext}", "Paused": "true" if paused else "false"}
    if queue:
        f["Queue"] = pbx.qname(queue)
    if paused and reason:
        f["Reason"] = reason
    await ami.checked(f)
    return {"paused": paused, "reason": reason}
