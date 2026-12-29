"""Analytics (8.7): the contact centre's performance for any period, compared with the period before.

Calls: offered, answered, abandoned, service level against each queue's own target, speed of answer, handle time,
first-contact resolution, satisfaction, AI containment, call-backs; when customers call (weekday x hour); how long they
wait before they're answered or give up; where calls end up (journey); each queue and each person; time in each state
(occupancy) from the status log; messaging channels (first response, resolution); why customers call.
Outgoing calls and staff test calls are kept apart from customer calls. Every figure is computed from stored records,
in the system time zone, so the same filters give the same numbers in Reports and in Calls & recordings.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from statistics import median

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import regional, settings_store
from .models import Call, Callback, ChannelMessage, Conversation, User

WAIT_BUCKETS = [(0, 10, "0-10 s"), (10, 20, "10-20 s"), (20, 30, "20-30 s"), (30, 60, "30-60 s"), (60, 120, "1-2 min"), (120, 300, "2-5 min"), (300, 10 ** 9, "5 min +")]
DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def _pct(a, b):
    return round(100 * a / b, 1) if b else None


def _avg(xs):
    xs = [x for x in xs if x is not None]
    return round(sum(xs) / len(xs)) if xs else None


def _sl_targets(db: Session) -> dict:
    from .pbx import cfg
    try:
        return {q["name"]: int(q.get("service_level_seconds") or 30) for q in cfg(db).get("queues") or []}
    except Exception:  # noqa: BLE001
        return {}


def _calls(db: Session, fr: datetime, to: datetime, f: dict) -> list[Call]:
    w = [Call.started_at >= fr, Call.started_at <= to, Call.is_test.is_not(True)]
    if f.get("queue"):
        w.append(Call.queue == f["queue"])
    if f.get("language"):
        w.append(Call.language == f["language"])
    if f.get("team"):
        w.append(Call.agent_id.in_(select(User.id).where(User.team == f["team"])))
    return list(db.scalars(select(Call).where(*w).limit(300000)))


def kpis(calls: list[Call], sl: dict, callbacks: list[Callback] | None = None) -> dict:
    inb = [c for c in calls if c.direction != "outbound"]
    out = [c for c in calls if c.direction == "outbound"]
    ab = [c for c in inb if c.handled_by == "abandoned"]
    ppl = [c for c in inb if c.handled_by in ("human", "ai_then_human")]
    ai = [c for c in inb if c.handled_by == "ai"]
    in_sl = sum(1 for c in ppl if (c.wait_s or 0) <= sl.get(c.queue, 30))
    short_ab = sum(1 for c in ab if (c.wait_s or 0) < 5)               # hung up within 5 s: not counted against service level
    fcr = [c for c in ppl + ai if c.first_contact_resolved is not None]
    cs = [c.csat for c in inb if c.csat]
    cb = callbacks or []
    return {"offered": len(inb), "answered": len(ppl), "ai": len(ai), "abandoned": len(ab),
            "abandon_rate": _pct(len(ab), len(inb)), "sl": _pct(in_sl, len(ppl) + len(ab) - short_ab),
            "asa_s": _avg([c.wait_s for c in ppl]), "aht_s": _avg([c.handle_s for c in ppl + ai]),
            "avg_abandon_s": _avg([c.wait_s for c in ab]), "longest_wait_s": max([c.wait_s or 0 for c in inb], default=0),
            "fcr": _pct(sum(1 for c in fcr if c.first_contact_resolved), len(fcr)), "csat": round(sum(cs) / len(cs), 2) if cs else None,
            "csat_n": len(cs), "containment": _pct(len(ai), len(ppl) + len(ai)),
            "callbacks": len(cb), "callbacks_done": sum(1 for x in cb if x.status == "done"),
            "outbound": len(out), "outbound_connected": sum(1 for c in out if (c.handle_s or 0) > 0)}


def _bucket(span_days: int) -> str:
    return "hour" if span_days <= 2 else "day" if span_days <= 62 else "week"


def _key(dt_local: datetime, unit: str) -> str:
    if unit == "hour":
        return dt_local.strftime("%Y-%m-%d %H:00")
    if unit == "day":
        return dt_local.date().isoformat()
    monday = dt_local.date() - timedelta(days=dt_local.weekday())
    return monday.isoformat()


def _keys(d0: date, d1: date, unit: str) -> list[str]:
    out = []
    if unit == "hour":
        d = d0
        while d <= d1:
            out += [f"{d.isoformat()} {h:02d}:00" for h in range(24)]
            d += timedelta(days=1)
    elif unit == "day":
        out = [(d0 + timedelta(days=i)).isoformat() for i in range((d1 - d0).days + 1)]
    else:
        m = d0 - timedelta(days=d0.weekday())
        while m <= d1:
            out.append(m.isoformat())
            m += timedelta(days=7)
    return out


def _timeline_totals(db: Session, users: list[User], fr: datetime, to: datetime) -> dict:
    """Seconds in each state per person, from the status log (8.6 adherence uses the same log)."""
    from .wfm import _timeline
    now = min(to, datetime.utcnow())
    out = {}
    for u in users:
        tl = _timeline(db, u, fr, now)
        tot = Counter()
        for i, (t, st, _why) in enumerate(tl):
            end = tl[i + 1][0] if i + 1 < len(tl) else now
            tot[st] += max(0.0, (end - t).total_seconds())
        out[u.id] = tot
    return out


def build(db: Session, d0: date, d1: date, f: dict | None = None) -> dict:
    f = f or {}
    zone = regional.tz(db)
    fr, to = regional.utc_bounds(d0, d1, zone)
    span = (d1 - d0).days + 1
    pfr, pto = regional.utc_bounds(d0 - timedelta(days=span), d0 - timedelta(days=1), zone)
    sl = _sl_targets(db)
    cur, prev = _calls(db, fr, to, f), _calls(db, pfr, pto, f)
    cbs = list(db.scalars(select(Callback).where(Callback.created_at.between(fr, to))))
    pcbs = list(db.scalars(select(Callback).where(Callback.created_at.between(pfr, pto))))
    k, pk = kpis(cur, sl, cbs), kpis(prev, sl, pcbs)
    inb = [c for c in cur if c.direction != "outbound"]
    loc = {c.id: regional.to_local(c.started_at, zone) for c in inb}

    # trend
    unit = _bucket(span)
    keys = _keys(d0, d1, unit)
    tb = {kk: [] for kk in keys}
    for c in inb:
        kk = _key(loc[c.id], unit)
        if kk in tb:
            tb[kk].append(c)
    trend = []
    for kk in keys:
        x = kpis(tb[kk], sl)
        trend.append({"t": kk, "answered": x["answered"], "ai": x["ai"], "abandoned": x["abandoned"], "offered": x["offered"],
                      "sl": x["sl"], "abandon_rate": x["abandon_rate"], "asa_s": x["asa_s"], "aht_s": x["aht_s"]})

    # weekday x hour
    heat = defaultdict(list)
    for c in inb:
        heat[(loc[c.id].weekday(), loc[c.id].hour)].append(c)
    weeks = max(1, span / 7)
    heatmap = [{"day": DAYS[d], "hour": h, "calls": len(heat[(d, h)]), "per_week": round(len(heat[(d, h)]) / weeks, 1),
                "sl": kpis(heat[(d, h)], sl)["sl"] if heat[(d, h)] else None} for d in range(7) for h in range(24)]

    # waits: answered vs gave up
    def wb(cs):
        return [sum(1 for c in cs if lo <= (c.wait_s or 0) < hi) for lo, hi, _ in WAIT_BUCKETS]
    ppl = [c for c in inb if c.handled_by in ("human", "ai_then_human")]
    ab = [c for c in inb if c.handled_by == "abandoned"]
    waits = {"buckets": [b[2] for b in WAIT_BUCKETS], "answered": wb(ppl), "abandoned": wb(ab)}

    # journey
    journey = [{"step": "Customer calls", "n": len(inb)},
               {"step": "Resolved by the AI or the phone menu", "n": k["ai"]},
               {"step": "Answered by a person", "n": k["answered"]},
               {"step": "  of them within the service level", "n": sum(1 for c in ppl if (c.wait_s or 0) <= sl.get(c.queue, 30))},
               {"step": "Hung up before an answer", "n": k["abandoned"]},
               {"step": "  of them given a call-back", "n": sum(1 for x in cbs if x.source == "abandoned")}]

    # queues (with a daily sparkline)
    days = _keys(d0, d1, "day")
    qs = defaultdict(list)
    for c in inb:
        qs[c.queue or "-"].append(c)
    queues = []
    for q, cs in sorted(qs.items(), key=lambda kv: -len(kv[1])):
        x = kpis(cs, sl)
        per = Counter(loc[c.id].date().isoformat() for c in cs)
        queues.append({"queue": q, "target_s": sl.get(q, 30), **{kk: x[kk] for kk in ("offered", "answered", "ai", "abandoned", "abandon_rate", "sl", "asa_s", "aht_s", "longest_wait_s")},
                       "spark": [per.get(d, 0) for d in days][-31:]})

    # people
    agent_ids = {c.agent_id for c in cur if c.agent_id}
    users = list(db.scalars(select(User).where(User.id.in_(agent_ids)))) if agent_ids else []
    states = _timeline_totals(db, users, fr, to) if span <= 31 else {}
    people = []
    for u in users:
        mine = [c for c in cur if c.agent_id == u.id]
        mi = [c for c in mine if c.direction != "outbound"]
        talk = sum(c.handle_s or 0 for c in mine)
        st = states.get(u.id, Counter())
        logged = st.get("available", 0) + st.get("busy", 0) + st.get("on_call", 0) + st.get("wrap", 0) + st.get("after_call", 0)
        fcr = [c for c in mi if c.first_contact_resolved is not None]
        cs = [c.csat for c in mi if c.csat]
        people.append({"id": u.id, "name": u.full_name, "team": u.team or "", "calls": len(mi), "outbound": len(mine) - len(mi),
                       "aht_s": _avg([c.handle_s for c in mi]), "talk_h": round(talk / 3600, 1),
                       "fcr": _pct(sum(1 for c in fcr if c.first_contact_resolved), len(fcr)), "csat": round(sum(cs) / len(cs), 2) if cs else None,
                       "occupancy": min(100.0, _pct(talk, logged)) if logged else None, "available_h": round(st.get("available", 0) / 3600, 1) if logged else None,
                       "break_h": round((st.get("break", 0) + st.get("lunch", 0) + st.get("meeting", 0) + st.get("training", 0)) / 3600, 1) if logged else None})
    people.sort(key=lambda p: -p["calls"])

    # reasons, with the change from the period before
    rc, pr = Counter(c.intent for c in inb if c.intent), Counter(c.intent for c in prev if c.direction != "outbound" and c.intent)
    reasons = [{"reason": r, "calls": n, "prev": pr.get(r, 0), "change": _pct(n - pr.get(r, 0), pr.get(r, 0)) if pr.get(r) else None}
               for r, n in rc.most_common(10)]
    wrap = [{"wrap_up": r, "calls": n} for r, n in Counter(c.disposition for c in inb if c.disposition).most_common(8)]

    # messaging channels
    convs = list(db.scalars(select(Conversation).where(Conversation.created_at.between(fr, to)).limit(100000)))
    ch = defaultdict(list)
    for cv in convs:
        ch[cv.channel].append(cv)
    first_out = {}
    if convs:
        ids = [cv.id for cv in convs]
        for i in range(0, len(ids), 900):
            for m in db.scalars(select(ChannelMessage).where(ChannelMessage.conversation_id.in_(ids[i:i + 900]), ChannelMessage.direction == "out")
                                .order_by(ChannelMessage.created_at)):
                first_out.setdefault(m.conversation_id, m)
    channels = []
    for name, cs in sorted(ch.items(), key=lambda kv: -len(kv[1])):
        frt = [(first_out[cv.id].created_at - cv.created_at).total_seconds() for cv in cs if cv.id in first_out]
        res = [(cv.closed_at - cv.created_at).total_seconds() for cv in cs if cv.closed_at]
        channels.append({"channel": name, "conversations": len(cs), "closed": sum(1 for cv in cs if cv.status == "closed"),
                         "ai_handled": sum(1 for cv in cs if cv.ai_state == "active" and cv.status == "closed"),
                         "first_response_min": round(median(frt) / 60, 1) if frt else None,
                         "resolution_h": round(median(res) / 3600, 1) if res else None})

    return {"from": d0.isoformat(), "to": d1.isoformat(), "prev_from": (d0 - timedelta(days=span)).isoformat(), "prev_to": (d0 - timedelta(days=1)).isoformat(),
            "unit": unit, "kpis": k, "prev": pk, "trend": trend, "heatmap": heatmap, "waits": waits, "journey": journey, "queues": queues,
            "people": people, "states_from_log": bool(states), "reasons": reasons, "wrap_ups": wrap, "channels": channels,
            "targets": {"sl": settings_store.get(db, "wfm").get("sl_target_pct", 80), "abandon_rate": 5,
                        "occupancy": settings_store.get(db, "wfm").get("max_occupancy_pct", 85)}, "filters": f}
