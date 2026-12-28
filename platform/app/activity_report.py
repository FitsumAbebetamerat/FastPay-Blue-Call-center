"""Call centre activity report (8.4.8): everything that happened in the contact center over a period, in one report.

Sections: summary figures, queues, agents (calls, talk, pauses, chats), hour of day, day by day, call log, outside calls,
messaging (WhatsApp, Telegram, email), cases and supervisor actions (listen, whisper, barge, pauses, queue changes).
Periods are whole days in the organisation's time zone; every time is shown in that zone. Exported as Excel (a sheet per
section), PDF, CSV or JSON, emailed with the files attached, or shared as a link that opens the same report for signed-in
supervisors, managers and administrators of the same organisation.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import pbx, regional
from .models import AgentChat, AuditLog, Call, Case, ChannelMessage, Conversation, OutboundCall, User

SECTIONS = {"queues": "Queues", "agents": "Agents", "callbacks": "Call-backs", "hourly": "Hour of day", "daily": "Day by day", "calls": "Call log",
            "outbound": "Outside calls and spend", "messaging": "Messaging", "cases": "Cases", "supervision": "Supervisor actions"}
SUP_ACTIONS = ("call_listen", "call_coach", "call_join", "agent_pause", "agent_resume", "queue_add", "queue_remove", "agent_status", "chat_export")
STATUS = {"available": "Available", "break": "Paused", "on_call": "On a call", "wrap_up": "Wrap-up", "offline": "Signed out", "ringing": "Ringing"}
SL_NOTE = ("Service level counts calls answered by a person within the queue's target. Calls the AI finished on its own are not "
           "counted in it; abandoned calls are shown separately (abandon rate).")
PDF_CALL_LOG_ROWS = 0     # 8.5: the PDF leaves out the call log (it made a one-day PDF 183 pages long); Excel and CSV keep it


def pause_reason(detail: str | None) -> str | None:
    """'available -> break (Lunch)' -> 'Lunch'; 'available -> break' -> 'No reason given'; other changes -> None.
    agent_pause details (from the Switchboard) are the reason itself, with ' in <queue>' after it."""
    d = (detail or "").strip()
    if "->" in d:
        if "-> break" not in d:
            return None
        return d.split("(", 1)[1].rstrip(")").strip()[:30] if "(" in d else "No reason given"
    return (d.split(" in ")[0].strip() or "No reason given")[:30]
ANSWERED = ("human", "ai_then_human")


def _c(key, label, typ="text"):
    return {"key": key, "label": label, "type": typ}


def _pct(a, b):
    return round(100 * a / b, 1) if b else None


def _mmss(s):
    s = int(s or 0)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def params(raw: dict, zone) -> dict:
    today = regional.local_today(zone)
    try:
        to = date.fromisoformat(str(raw.get("to") or today))
        fr = date.fromisoformat(str(raw.get("from") or to))
    except ValueError:
        raise ValueError("Dates must look like 2026-12-24")
    if fr > to:
        fr, to = to, fr
    if (to - fr).days > 366:
        raise ValueError("At most one year at a time")
    sections = [s for s in (raw.get("sections") or list(SECTIONS)) if s in SECTIONS] or list(SECTIONS)
    include_tests = str(raw.get("include_tests") or "").lower() in ("1", "true", "yes")
    pdf_log = str(raw.get("pdf_call_log") or "").lower() in ("1", "true", "yes")
    queues = [q for q in (raw.get("queues") or []) if isinstance(q, str)][:50]
    agents = [int(a) for a in (raw.get("agents") or []) if str(a).isdigit()][:200]
    return {"from": fr.isoformat(), "to": to.isoformat(), "sections": sections, "queues": queues, "agents": agents,
            "include_tests": include_tests, "pdf_call_log": pdf_log}


def build(db: Session, raw: dict) -> dict:
    zone = regional.tz(db)
    p = params(raw, zone)
    fr_d, to_d = date.fromisoformat(p["from"]), date.fromisoformat(p["to"])
    t0, t1 = regional.utc_bounds(fr_d, to_d, zone)
    local = lambda t: regional.to_local(t, zone)                                     # noqa: E731
    users = {u.id: u for u in db.scalars(select(User))}
    qnames = {pbx.qname(q["name"]): q["name"] for q in pbx.cfg(db)["queues"]} | {q["name"]: q["name"] for q in pbx.cfg(db)["queues"]}
    qlabel = {q["name"]: q.get("label") or q["name"] for q in pbx.cfg(db)["queues"]}
    qsl = {q["name"]: int(q.get("service_level_seconds") or 30) for q in pbx.cfg(db)["queues"]}

    calls = list(db.scalars(select(Call).where(Call.started_at.between(t0, t1)).order_by(Call.started_at)))
    tests = [c for c in calls if c.is_test]
    if not p["include_tests"]:
        calls = [c for c in calls if not c.is_test]       # 8.5: colleagues' test calls don't count in the figures
    from . import settings_store
    from .trunks import stored as _trunks
    disp = {d["code"]: d["label"] for d in settings_store.get(db, "workspace").get("dispositions", [])} | {
        "abandoned": "Abandoned", "answered": "Answered", "no_answer": "No answer", "callback_scheduled": "Call-back booked", "transferred": "Transferred"}
    carriers = {}
    for t in _trunks(db):
        for k in ("id", "name", "label"):
            if t.get(k):
                carriers[str(t[k]).lower()] = t.get("label") or t.get("name") or t.get("id")
    def carrier_name(ch: str | None) -> str:                                              # noqa: E306
        """'PJSIP/trunk_carrierbudp-00000001' -> the carrier's name on the Phone system page."""
        if not ch:
            return ""
        x = ch.split("/", 1)[-1].rsplit("-", 1)[0]
        x = x[6:] if x.lower().startswith("trunk_") else x
        return carriers.get(x.lower(), x)
    by_user = {u.username: u for u in users.values()}
    who = lambda name: by_user[name].full_name if name in by_user else (name or "")  # noqa: E731
    if p["queues"]:
        calls = [c for c in calls if qnames.get(c.queue, c.queue) in p["queues"]]
    if p["agents"]:
        calls = [c for c in calls if c.agent_id in p["agents"]]
    inbound = [c for c in calls if c.direction == "inbound"]
    answered = [c for c in inbound if c.handled_by in ANSWERED]
    by_ai = [c for c in inbound if c.handled_by == "ai"]
    abandoned = [c for c in inbound if c.handled_by == "abandoned"]
    outb = list(db.scalars(select(OutboundCall).where(OutboundCall.started_at.between(t0, t1))))
    if p["agents"]:
        names = {users[a].username for a in p["agents"] if a in users}
        outb = [o for o in outb if o.username in names]
    msgs = list(db.execute(select(ChannelMessage, Conversation.channel).join(Conversation, Conversation.id == ChannelMessage.conversation_id)
                           .where(ChannelMessage.created_at.between(t0, t1))))
    cases = list(db.scalars(select(Case).where(Case.opened_at.between(t0, t1))))
    resolved_cases = list(db.scalars(select(Case).where(Case.resolved_at.between(t0, t1))))
    audit = list(db.scalars(select(AuditLog).where(AuditLog.at.between(t0, t1), AuditLog.action.in_(SUP_ACTIONS)).order_by(AuditLog.at)))
    chats = list(db.scalars(select(AgentChat).where(AgentChat.at.between(t0, t1))))
    sl_ok = sum(1 for c in answered if (c.wait_s or 0) <= qsl.get(qnames.get(c.queue, c.queue), 30))
    csats = [c.csat for c in calls if c.csat]
    cur = next((o.currency for o in outb), regional_currency(db))

    summary = {
        "Calls offered": len(inbound), "Answered by people": len(answered), "Handled by AI": len(by_ai), "Abandoned": len(abandoned),
        "Abandon rate %": _pct(len(abandoned), len(inbound)) or 0.0, "Service level %": _pct(sl_ok, len(answered)) if answered else "–",
        "Avg wait": _mmss(sum(c.wait_s or 0 for c in answered) / len(answered)) if answered else "0:00",
        "Longest wait": _mmss(max([c.wait_s or 0 for c in inbound], default=0)),
        "Avg talk": _mmss(sum(c.handle_s or 0 for c in answered) / len(answered)) if answered else "0:00",
        "Total talk": _mmss(sum(c.handle_s or 0 for c in calls)), "Outside calls": len([o for o in outb if o.status != "refused"]),
        f"Outside spend ({cur})": round(sum(o.cost or 0 for o in outb), 2), "Messages in": sum(1 for m, _ in msgs if m.direction == "in"),
        "Messages out": sum(1 for m, _ in msgs if m.direction == "out"), "Cases opened": len(cases), "Cases resolved": len(resolved_cases),
        "CSAT (1-5)": round(sum(csats) / len(csats), 2) if csats else "–", "Test calls left out": 0 if p["include_tests"] else len(tests)}
    from .models import Callback
    cbs = list(db.scalars(select(Callback).where(Callback.created_at.between(t0, t1))))
    cb_done = [c for c in cbs if c.status == "done" and c.done_at]
    summary["Call-backs booked"] = len(cbs)
    summary["Call-backs made"] = len(cb_done)
    summary["Avg time to call back"] = _mmss(sum((c.done_at - c.created_at).total_seconds() for c in cb_done) / len(cb_done)) if cb_done else "–"
    summary["Customers left without an answer"] = sum(1 for c in abandoned if c.external_id not in {x.call_external_id for x in cbs}) + \
        sum(1 for c in cbs if c.status in ("no_answer", "cancelled"))
    out: list[dict] = []

    if "queues" in p["sections"]:
        rows = []
        g = defaultdict(list)
        for c in inbound:
            g[qnames.get(c.queue, c.queue or "(no queue)")].append(c)
        for q, cs in sorted(g.items(), key=lambda x: -len(x[1])):
            a = [c for c in cs if c.handled_by in ANSWERED]
            ab = [c for c in cs if c.handled_by == "abandoned"]
            rows.append({"queue": qlabel.get(q, q), "offered": len(cs), "answered": len(a), "ai": sum(1 for c in cs if c.handled_by == "ai"),
                         "abandoned": len(ab), "abandon_rate": _pct(len(ab), len(cs)), "sl": _pct(sum(1 for c in a if (c.wait_s or 0) <= qsl.get(q, 30)), len(a)),
                         "avg_wait": _mmss(sum(c.wait_s or 0 for c in a) / len(a)) if a else "0:00", "max_wait": _mmss(max([c.wait_s or 0 for c in cs], default=0)),
                         "avg_abandon_wait": _mmss(sum(c.wait_s or 0 for c in ab) / len(ab)) if ab else "0:00",
                         "avg_talk": _mmss(sum(c.handle_s or 0 for c in a) / len(a)) if a else "0:00"})
        out.append({"id": "queues", "title": SECTIONS["queues"], "columns": [
            _c("queue", "Queue"), _c("offered", "Offered", "int"), _c("answered", "Answered", "int"), _c("ai", "By AI", "int"), _c("abandoned", "Abandoned", "int"),
            _c("abandon_rate", "Abandon %", "pct"), _c("sl", "Service level %", "pct"), _c("avg_wait", "Avg wait"), _c("max_wait", "Longest wait"),
            _c("avg_abandon_wait", "Avg wait before hanging up"), _c("avg_talk", "Avg talk")], "rows": rows, "note": SL_NOTE})

    if "callbacks" in p["sections"]:
        src = {"abandoned": "Hung up while waiting", "keep_place": "Pressed 1: keep my place", "ai": "Booked by the AI", "ivr": "Phone menu", "requested": "Asked"}
        st = {"due": "Waiting", "calling": "Calling now", "done": "Called back", "no_answer": "No answer (gave up)", "cancelled": "Cancelled"}
        out.append({"id": "callbacks", "title": SECTIONS["callbacks"], "note": "Every caller who hung up while waiting, or pressed 1 to keep their place, "
                    "is called back. Numbers are masked.", "columns": [
            _c("time", f"Booked ({zone.key})"), _c("why", "Why"), _c("queue", "Queue"), _c("number", "Number"), _c("waited", "Had waited"),
            _c("status", "Status"), _c("attempts", "Attempts", "int"), _c("after", "Called back after"), _c("by", "By")],
            "rows": [{"time": regional.fmt_dt(c.created_at, zone, seconds=False), "why": src.get(c.source, c.source), "queue": qlabel.get(qnames.get(c.queue, c.queue), c.queue or ""),
                      "number": (c.phone[:4] + "…" + c.phone[-3:]) if c.phone else "", "waited": _mmss(c.waited_s), "status": st.get(c.status, c.status),
                      "attempts": c.attempts or 0, "after": _mmss((c.done_at - c.created_at).total_seconds()) if c.done_at and c.status == "done" else "",
                      "by": users[c.claimed_by].full_name if c.claimed_by in users else ""} for c in cbs]})

    if "agents" in p["sections"]:
        pauses = defaultdict(lambda: [0, defaultdict(int)])
        for a in db.scalars(select(AuditLog).where(AuditLog.at.between(t0, t1), AuditLog.action.in_(("agent_status", "agent_pause")))):
            why = pause_reason(a.detail)
            if why is not None:
                key = a.target or a.username
                pauses[key][0] += 1
                pauses[key][1][why] += 1
        rows = []
        ids = sorted({c.agent_id for c in calls if c.agent_id} | {u.id for u in users.values() if u.username in {o.username for o in outb}}
                     | ({u.id for u in users.values() if u.role == "agent" and u.active} if not p["agents"] else set(p["agents"])))
        for uid in ids:
            u = users.get(uid)
            if not u:
                continue
            mine = [c for c in calls if c.agent_id == uid]
            mi = [c for c in mine if c.direction == "inbound"]
            cs = [c.csat for c in mine if c.csat]
            fcr = [c.first_contact_resolved for c in mine if c.first_contact_resolved is not None]
            pz = pauses.get(u.username, [0, {}])
            rows.append({"agent": u.full_name, "ext": "", "inbound": len(mi), "outbound": len(mine) - len(mi) + sum(1 for o in outb if o.username == u.username and o.status != "refused"),
                         "talk": _mmss(sum(c.handle_s or 0 for c in mine)), "aht": _mmss(sum(c.handle_s or 0 for c in mine) / len(mine)) if mine else "0:00",
                         "fcr": _pct(sum(1 for x in fcr if x), len(fcr)), "csat": round(sum(cs) / len(cs), 2) if cs else None,
                         "pauses": pz[0], "pause_reasons": ", ".join(f"{k} ×{v}" for k, v in sorted(pz[1].items(), key=lambda x: -x[1])),
                         "chats": sum(1 for m in chats if m.agent_id == uid),
                         "spend": round(sum(o.cost or 0 for o in outb if o.username == u.username), 2)})
        from .phone import extension
        for r, uid in zip(rows, [i for i in ids if users.get(i)]):
            r["ext"] = extension(db, users[uid])
        out.append({"id": "agents", "title": SECTIONS["agents"], "columns": [
            _c("agent", "Agent"), _c("ext", "Ext"), _c("inbound", "Inbound calls", "int"), _c("outbound", "Outbound calls", "int"), _c("talk", "Talk time"),
            _c("aht", "Avg handle"), _c("fcr", "First-time resolution %", "pct"), _c("csat", "CSAT", "num"), _c("pauses", "Pauses", "int"),
            _c("pause_reasons", "Pause reasons"), _c("chats", "Supervisor chat messages", "int"), _c("spend", f"Outside spend ({cur})", "money")], "rows": rows})

    if "hourly" in p["sections"]:
        h = {i: [0, 0, 0, 0] for i in range(24)}
        for c in inbound:
            x = h[local(c.started_at).hour]
            x[0] += 1
            x[1] += c.handled_by in ANSWERED
            x[2] += c.handled_by == "ai"
            x[3] += c.handled_by == "abandoned"
        out.append({"id": "hourly", "title": SECTIONS["hourly"], "note": f"Hours in {zone.key}.", "columns": [
            _c("hour", "Hour"), _c("offered", "Offered", "int"), _c("answered", "Answered", "int"), _c("ai", "By AI", "int"), _c("abandoned", "Abandoned", "int"),
            _c("abandon_rate", "Abandon %", "pct")], "rows": [{"hour": f"{i:02d}:00-{i:02d}:59", "offered": v[0], "answered": v[1], "ai": v[2], "abandoned": v[3],
                                                                "abandon_rate": _pct(v[3], v[0])} for i, v in h.items()]})

    if "daily" in p["sections"]:
        d = {}
        day = fr_d
        while day <= to_d:
            d[day] = [0, 0, 0, 0, 0, 0]
            day += timedelta(days=1)
        for c in inbound:
            x = d.setdefault(local(c.started_at).date(), [0, 0, 0, 0, 0, 0])
            x[0] += 1
            x[1] += c.handled_by in ANSWERED
            x[2] += c.handled_by == "ai"
            x[3] += c.handled_by == "abandoned"
            x[4] += (c.wait_s or 0) if c.handled_by in ANSWERED else 0
        for o in outb:
            d.setdefault(local(o.started_at).date(), [0, 0, 0, 0, 0, 0])[5] += o.status != "refused"
        out.append({"id": "daily", "title": SECTIONS["daily"], "columns": [
            _c("day", "Date", "date"), _c("offered", "Offered", "int"), _c("answered", "Answered", "int"), _c("ai", "By AI", "int"), _c("abandoned", "Abandoned", "int"),
            _c("abandon_rate", "Abandon %", "pct"), _c("avg_wait", "Avg wait"), _c("outbound", "Outside calls", "int")],
            "rows": [{"day": k.isoformat(), "offered": v[0], "answered": v[1], "ai": v[2], "abandoned": v[3], "abandon_rate": _pct(v[3], v[0]),
                      "avg_wait": _mmss(v[4] / v[1]) if v[1] else "0:00", "outbound": v[5]} for k, v in sorted(d.items())]})

    if "calls" in p["sections"]:
        out.append({"id": "calls", "title": SECTIONS["calls"], "columns": [
            _c("time", f"Time ({zone.key})"), _c("direction", "Direction"), _c("service", "Service line"), _c("queue", "Queue"), _c("language", "Language"),
            _c("reason", "Reason"), _c("agent", "Agent"), _c("outcome", "Outcome"), _c("wait", "Wait"), _c("talk", "Talk"), _c("disposition", "Wrap-up"),
            _c("csat", "CSAT", "int")],
            "rows": [{"time": regional.fmt_dt(c.started_at, zone, seconds=True), "direction": c.direction, "service": c.service_line or "",
                      "queue": qlabel.get(qnames.get(c.queue, c.queue), c.queue or ""), "language": c.language, "reason": c.intent,
                      "agent": users[c.agent_id].full_name if c.agent_id in users else "", "outcome": {"human": "Answered", "ai": "AI", "ai_then_human": "AI then person",
                                                                                                     "abandoned": "Abandoned"}.get(c.handled_by, c.handled_by),
                      "wait": _mmss(c.wait_s), "talk": _mmss(c.handle_s), "disposition": disp.get(c.disposition or "", (c.disposition or "").replace("_", " ").capitalize()),
                      "csat": c.csat} for c in calls]})

    if "outbound" in p["sections"]:
        out.append({"id": "outbound", "title": SECTIONS["outbound"], "columns": [
            _c("time", f"Time ({zone.key})"), _c("who", "Who"), _c("number", "Number"), _c("country", "Country"), _c("carrier", "Carrier"), _c("status", "Status"),
            _c("billed", "Billed"), _c("cost", f"Cost ({cur})", "money"), _c("reason", "Note")],
            "rows": [{"time": regional.fmt_dt(o.started_at, zone, seconds=True), "who": who(o.username), "number": o.number, "country": o.country or "",
                      "carrier": carrier_name(o.carrier), "status": ("emergency" if o.emergency else o.status), "billed": _mmss(o.billsec), "cost": round(o.cost or 0, 2),
                      "reason": o.reason or ""} for o in sorted(outb, key=lambda o: o.started_at)]})

    if "messaging" in p["sections"]:
        g = defaultdict(lambda: [0, 0, 0, set()])
        for m, ch in msgs:
            x = g[ch]
            x[0] += m.direction == "in"
            x[1] += m.direction == "out"
            x[2] += m.status == "failed"
            x[3].add(m.conversation_id)
        out.append({"id": "messaging", "title": SECTIONS["messaging"], "columns": [
            _c("channel", "Channel"), _c("conversations", "Conversations", "int"), _c("in", "Messages in", "int"), _c("out", "Messages out", "int"), _c("failed", "Failed", "int")],
            "rows": [{"channel": {"whatsapp": "WhatsApp", "telegram": "Telegram", "email": "Email"}.get(k, k), "conversations": len(v[3]), "in": v[0], "out": v[1],
                      "failed": v[2]} for k, v in sorted(g.items())]})

    if "cases" in p["sections"]:
        g = defaultdict(lambda: [0, 0, 0])
        for c in cases:
            x = g[(c.category, c.priority)]
            x[0] += 1
            x[1] += c.resolved_at is not None
            x[2] += c.resolved_at is not None and c.resolved_at <= c.due_at
        out.append({"id": "cases", "title": SECTIONS["cases"], "columns": [
            _c("category", "Case type"), _c("priority", "Priority"), _c("opened", "Opened", "int"), _c("resolved", "Resolved", "int"), _c("in_sla", "Within SLA %", "pct")],
            "rows": [{"category": k[0], "priority": k[1], "opened": v[0], "resolved": v[1], "in_sla": _pct(v[2], v[1])} for k, v in sorted(g.items())]})

    if "supervision" in p["sections"]:
        label = {"call_listen": "Listened", "call_coach": "Whispered", "call_join": "Barged in", "agent_pause": "Paused an agent", "agent_resume": "Resumed an agent",
                 "queue_add": "Added to a queue", "queue_remove": "Removed from a queue", "agent_status": "Changed an agent's status", "chat_export": "Saved chats"}
        # 8.5: an agent changing their own status is not a supervisor action (it is in Agents › Pauses)
        sup = [a for a in audit if not (a.action == "agent_status" and (a.target or a.username) == a.username)]
        def nice(a):                                                                          # noqa: E306
            d = a.detail or ""
            if a.action == "agent_status" and "->" in d:
                x, y = [s.strip() for s in d.split("(")[0].split("->", 1)]
                return f"{STATUS.get(x, x)} → {STATUS.get(y, y)}" + (f" ({pause_reason(d)})" if "(" in d else "")
            return d[:200]
        out.append({"id": "supervision", "title": SECTIONS["supervision"], "note": "Actions by supervisors and managers on other people's calls and status. "
                    "Agents' own status changes are counted under Agents › Pauses.", "columns": [
            _c("time", f"Time ({zone.key})"), _c("who", "Who"), _c("action", "Action"), _c("target", "On"), _c("detail", "Detail")],
            "rows": [{"time": regional.fmt_dt(a.at, zone, seconds=True), "who": who(a.username), "action": label.get(a.action, a.action), "target": who(a.target) if a.target else "",
                      "detail": nice(a)} for a in sup]})

    period = p["from"] if p["from"] == p["to"] else f"{p['from']} to {p['to']}"
    return {"title": "Call centre activity", "period": period, "zone": zone.key, "params": p, "summary": summary, "sections": out,
            "filters": {"queues": ", ".join(qlabel.get(q, q) for q in p["queues"]) or "All queues",
                        "agents": ", ".join(users[a].full_name for a in p["agents"] if a in users) or "All agents"}}


def regional_currency(db: Session) -> str:
    from . import settings_store
    return settings_store.get(db, "regional").get("currency") or "USD"
