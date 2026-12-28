"""Staff planning (8.6): how many people are needed every 15 minutes, who works when, and whether they keep to it.

Forecast   Calls that need a person (answered by staff or abandoned; calls the AI finished alone are left out), per
           15-minute interval, from the same weekday of the last weeks (recent weeks count more), with the handle time
           of those intervals. Erlang C turns calls and handle time into the agents needed for the service level
           target (e.g. 80% answered within 30 s) without passing the maximum occupancy; shrinkage (breaks, training,
           absence) gives the number of people to schedule.
Schedules  Shift types (start, length, breaks), a week grid of shifts per person, breaks placed automatically where
           the most people are free, and a "fill the week" that gives each person up to five shifts where the forecast
           needs them most.
Adherence  The schedule against what each person's status really was (from the audit log of status changes):
           adherence %, late starts, early finishes, long and unplanned breaks, and a live view for supervisors.
All times are stored in UTC and shown in the organisation's time zone.
"""
from __future__ import annotations

import math
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import regional, settings_store
from .models import AuditLog, Call, Shift, ShiftTemplate, User

SLOT = 15
SLOTS = 24 * 60 // SLOT
WORKING = {"available", "on_call", "wrap_up", "ringing"}
PLANNED_ROLES = ("agent", "supervisor")
DEFAULT_TEMPLATES = [
    ("Early 06:00", "06:00", 510, [{"after": 120, "minutes": 15, "kind": "break"}, {"after": 240, "minutes": 30, "kind": "lunch"}, {"after": 390, "minutes": 15, "kind": "break"}], "#0e7490"),
    ("Morning 08:00", "08:00", 510, [{"after": 120, "minutes": 15, "kind": "break"}, {"after": 240, "minutes": 30, "kind": "lunch"}, {"after": 390, "minutes": 15, "kind": "break"}], "#1d4ed8"),
    ("Day 10:00", "10:00", 510, [{"after": 120, "minutes": 15, "kind": "break"}, {"after": 240, "minutes": 30, "kind": "lunch"}, {"after": 390, "minutes": 15, "kind": "break"}], "#7c3aed"),
    ("Late 13:00", "13:00", 510, [{"after": 120, "minutes": 15, "kind": "break"}, {"after": 240, "minutes": 30, "kind": "lunch"}, {"after": 390, "minutes": 15, "kind": "break"}], "#c2410c"),
    ("Night 22:00", "22:00", 510, [{"after": 150, "minutes": 30, "kind": "lunch"}, {"after": 330, "minutes": 15, "kind": "break"}], "#334155"),
]


def cfg(db: Session) -> dict:
    return settings_store.get(db, "wfm")


# ------------------------------------------------------------------ Erlang C
def erlang_c(n: int, a: float) -> float:
    """Probability that a call waits, with n agents and a erlangs of traffic."""
    if a <= 0:
        return 0.0
    if n <= a:
        return 1.0
    b = 1.0
    for k in range(1, n + 1):
        b = a * b / (k + a * b)
    return n * b / (n - a * (1 - b))


def service_level(n: int, a: float, aht: float, target_s: float) -> float:
    if a <= 0:
        return 1.0
    if n <= a:
        return 0.0
    return max(0.0, 1 - erlang_c(n, a) * math.exp(-(n - a) * target_s / aht))


def agents_needed(calls: float, aht: float, slot_min: int, sl_target: float, sl_seconds: float, max_occ: float) -> tuple[int, float, float]:
    """(agents, expected service level, occupancy) for one interval."""
    if calls <= 0:
        return 0, 1.0, 0.0
    a = calls * aht / (slot_min * 60)
    n = max(1, math.ceil(a))
    while n < 500:
        sl = service_level(n, a, aht, sl_seconds)
        if sl >= sl_target and a / n <= max_occ:
            return n, sl, a / n
        n += 1
    return n, service_level(n, a, aht, sl_seconds), a / n


# ------------------------------------------------------------------ forecast
def _slot_of(dt_local: datetime) -> int:
    return (dt_local.hour * 60 + dt_local.minute) // SLOT


def forecast(db: Session, day: date, queue: str | None = None) -> dict:
    c = cfg(db)
    zone = regional.tz(db)
    weeks = int(c.get("weeks_history", 8))
    counts = [[0.0] * SLOTS for _ in range(weeks)]
    handle = defaultdict(list)
    ai_alone = 0
    for w in range(1, weeks + 1):
        d = day - timedelta(days=7 * w)
        t0, t1 = regional.utc_bounds(d, d, zone)
        q = select(Call).where(Call.started_at.between(t0, t1), Call.direction == "inbound", Call.is_test.is_not(True))
        if queue:
            q = q.where(Call.queue == queue)
        for call in db.scalars(q):
            if call.handled_by == "ai":
                ai_alone += 1
                continue
            s = _slot_of(regional.to_local(call.started_at, zone))
            counts[w - 1][s] += 1
            if call.handled_by in ("human", "ai_then_human") and call.handle_s:
                handle[s].append(call.handle_s)
    weights = [weeks - i for i in range(weeks)]               # last week counts most
    wsum = sum(weights)
    growth = 1 + float(c.get("growth_pct", 0)) / 100
    all_handle = [x for v in handle.values() for x in v]
    default_aht = (sum(all_handle) / len(all_handle)) if all_handle else float(c.get("default_aht_seconds", 300))
    sl_t, sl_s, occ, shr = c["sl_target_pct"] / 100, c["sl_seconds"], c["max_occupancy_pct"] / 100, c["shrinkage_pct"] / 100
    rows, total_calls = [], 0.0
    for s in range(SLOTS):
        calls = sum(counts[i][s] * weights[i] for i in range(weeks)) / wsum * growth
        hs = handle.get(s, [])
        aht = (sum(hs) / len(hs)) if len(hs) >= 3 else default_aht
        n, sl, oc = agents_needed(calls, aht, SLOT, sl_t, sl_s, occ)
        total_calls += calls
        rows.append({"slot": s, "time": f"{s * SLOT // 60:02d}:{s * SLOT % 60:02d}", "calls": round(calls, 1), "aht": round(aht),
                     "erlangs": round(calls * aht / (SLOT * 60), 2), "agents": n, "staff": math.ceil(n / (1 - shr)) if n else 0,
                     "service_level": round(sl * 100), "occupancy": round(oc * 100)})
    peak = max(rows, key=lambda r: r["staff"])
    return {"day": day.isoformat(), "queue": queue, "zone": zone.key, "intervals": rows, "total_calls": round(total_calls),
            "peak": {"time": peak["time"], "staff": peak["staff"]}, "agent_hours": round(sum(r["agents"] for r in rows) * SLOT / 60, 1),
            "staff_hours": round(sum(r["staff"] for r in rows) * SLOT / 60, 1), "aht": round(default_aht),
            "ai_alone_per_day": round(ai_alone / weeks, 1), "weeks": weeks,
            "settings": {k: c[k] for k in ("sl_target_pct", "sl_seconds", "max_occupancy_pct", "shrinkage_pct", "growth_pct")}}


# ------------------------------------------------------------------ shift types and shifts
def templates(db: Session) -> list[ShiftTemplate]:
    rows = list(db.scalars(select(ShiftTemplate).order_by(ShiftTemplate.start)))
    if not rows:
        for name, start, minutes, breaks, color in DEFAULT_TEMPLATES:
            db.add(ShiftTemplate(name=name, start=start, minutes=minutes, breaks=breaks, color=color))
        db.flush()
        rows = list(db.scalars(select(ShiftTemplate).order_by(ShiftTemplate.start)))
    return rows


def template_json(t: ShiftTemplate) -> dict:
    return {"id": t.id, "name": t.name, "start": t.start, "minutes": t.minutes, "breaks": t.breaks or [], "color": t.color, "active": t.active,
            "end": _hhmm((int(t.start[:2]) * 60 + int(t.start[3:]) + t.minutes) % 1440)}


def _hhmm(m: int) -> str:
    return f"{m // 60:02d}:{m % 60:02d}"


def check_template(v: dict) -> dict:
    name = str(v.get("name") or "").strip()[:40]
    start = str(v.get("start") or "")
    if not name:
        raise ValueError("Give the shift type a name")
    if len(start) != 5 or start[2] != ":" or not start.replace(":", "").isdigit() or int(start[:2]) > 23 or int(start[3:]) > 59:
        raise ValueError("Start: a time like 08:00")
    minutes = int(v.get("minutes") or 0)
    if not 60 <= minutes <= 720:
        raise ValueError("Length: 1 to 12 hours")
    breaks = []
    for b in v.get("breaks") or []:
        after, mins, kind = int(b.get("after") or 0), int(b.get("minutes") or 0), b.get("kind") or "break"
        if kind not in ("break", "lunch") or not 5 <= mins <= 90 or not 15 <= after <= minutes - mins:
            raise ValueError("Each break: 5-90 minutes, inside the shift")
        breaks.append({"after": after, "minutes": mins, "kind": kind})
    color = str(v.get("color") or "#1d4ed8")
    if not (len(color) == 7 and color.startswith("#")):
        color = "#1d4ed8"
    return {"name": name, "start": start, "minutes": minutes, "breaks": sorted(breaks, key=lambda b: b["after"]), "color": color, "active": bool(v.get("active", True))}


def _utc(day: date, hhmm: str, zone: ZoneInfo) -> datetime:
    local = datetime.combine(day, time(int(hhmm[:2]), int(hhmm[3:])), tzinfo=zone)
    return local.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)


def shift_from_template(db: Session, user_id: int, day: date, t: ShiftTemplate, by: str) -> Shift:
    zone = regional.tz(db)
    start = _utc(day, t.start, zone)
    s = db.scalar(select(Shift).where(Shift.user_id == user_id, Shift.day == day)) or Shift(user_id=user_id, day=day)
    s.start_at, s.end_at, s.template_id, s.kind = start, start + timedelta(minutes=t.minutes), t.id, "work"
    s.breaks = [{"start": (start + timedelta(minutes=b["after"])).isoformat(timespec="minutes"), "minutes": b["minutes"], "kind": b["kind"]} for b in (t.breaks or [])]
    s.updated_by, s.updated_at = by, datetime.utcnow()
    if s.id is None:
        db.add(s)
    db.flush()
    return s


def shift_json(s: Shift, zone: ZoneInfo, tmap: dict | None = None) -> dict:
    loc = lambda d: regional.to_local(d, zone)  # noqa: E731
    t = (tmap or {}).get(s.template_id)
    return {"id": s.id, "user_id": s.user_id, "day": s.day.isoformat(), "kind": s.kind, "template_id": s.template_id, "name": t.name if t else None,
            "color": t.color if t else ("#64748b" if s.kind != "work" else "#1d4ed8"),
            "start": loc(s.start_at).strftime("%H:%M"), "end": loc(s.end_at).strftime("%H:%M"), "hours": round((s.end_at - s.start_at).total_seconds() / 3600, 2),
            "breaks": [{"start": loc(datetime.fromisoformat(b["start"])).strftime("%H:%M"), "minutes": b["minutes"], "kind": b["kind"]} for b in (s.breaks or [])],
            "note": s.note}


def planned_people(db: Session) -> list[User]:
    return list(db.scalars(select(User).where(User.active.is_(True), User.role.in_(PLANNED_ROLES)).order_by(User.full_name)))


def week(db: Session, monday: date) -> dict:
    zone = regional.tz(db)
    tl = templates(db)
    tmap = {t.id: t for t in tl}
    days = [monday + timedelta(days=i) for i in range(7)]
    shifts = list(db.scalars(select(Shift).where(Shift.day.between(days[0], days[-1]))))
    people = planned_people(db)
    by = defaultdict(dict)
    for s in shifts:
        by[s.user_id][s.day.isoformat()] = shift_json(s, zone, tmap)
    rows = [{"id": u.id, "name": u.full_name, "role": u.role, "languages": u.languages or "", "shifts": by.get(u.id, {}),
             "hours": round(sum(x["hours"] for x in by.get(u.id, {}).values() if x["kind"] == "work"), 1)} for u in people]
    return {"monday": monday.isoformat(), "days": [d.isoformat() for d in days], "people": rows, "templates": [template_json(t) for t in tl], "zone": zone.key}


# ------------------------------------------------------------------ coverage: scheduled against required, per interval
def _local_minutes(dt_utc: datetime, day: date, zone: ZoneInfo) -> int:
    loc = regional.to_local(dt_utc, zone)
    return int((datetime.combine(loc.date(), loc.time()) - datetime.combine(day, time())).total_seconds() // 60)


def scheduled_by_slot(db: Session, day: date) -> list[int]:
    zone = regional.tz(db)
    out = [0] * SLOTS
    for s in db.scalars(select(Shift).where(Shift.day.between(day - timedelta(days=1), day), Shift.kind == "work")):
        a, b = _local_minutes(s.start_at, day, zone), _local_minutes(s.end_at, day, zone)
        off = [(_local_minutes(datetime.fromisoformat(x["start"]), day, zone), x["minutes"]) for x in (s.breaks or [])]
        for slot in range(SLOTS):
            m0 = slot * SLOT
            if a <= m0 < b and not any(o <= m0 < o + mins for o, mins in off):
                out[slot] += 1
    return out


def coverage(db: Session, day: date, queue: str | None = None) -> dict:
    f = forecast(db, day, queue)
    have = scheduled_by_slot(db, day)
    rows = []
    for r, h in zip(f["intervals"], have):
        rows.append({"time": r["time"], "required": r["staff"], "agents": r["agents"], "scheduled": h, "gap": h - r["staff"], "calls": r["calls"]})
    short = [r for r in rows if r["gap"] < 0]
    return {"day": day.isoformat(), "intervals": rows, "short_intervals": len(short), "short_hours": round(-sum(r["gap"] for r in short) * SLOT / 60, 1),
            "over_hours": round(sum(r["gap"] for r in rows if r["gap"] > 0) * SLOT / 60, 1), "forecast": {k: f[k] for k in ("total_calls", "peak", "aht", "staff_hours")}}


# ------------------------------------------------------------------ automatic planning
def plan_breaks(db: Session, day: date, by: str) -> int:
    """Move each break (within an hour of where the shift type puts it) to where the most people are free."""
    zone = regional.tz(db)
    req = [r["staff"] for r in forecast(db, day)["intervals"]]
    shifts = list(db.scalars(select(Shift).where(Shift.day == day, Shift.kind == "work")))
    for s in shifts:                                   # count everyone as working first, then take breaks out one by one
        s._tmp = list(s.breaks or [])
    have = [0] * SLOTS
    for s in shifts:
        a, b = _local_minutes(s.start_at, day, zone), _local_minutes(s.end_at, day, zone)
        for slot in range(SLOTS):
            if a <= slot * SLOT < b:
                have[slot] += 1
    moved = 0
    for s in shifts:
        new = []
        for br in s._tmp:
            planned = _local_minutes(datetime.fromisoformat(br["start"]), day, zone)
            n = max(1, br["minutes"] // SLOT)
            best, best_score = planned, None
            for delta in range(-60, 61, SLOT):
                st = planned + delta
                if st < _local_minutes(s.start_at, day, zone) + 60 or st + br["minutes"] > _local_minutes(s.end_at, day, zone) - 30:
                    continue
                slots = [(st // SLOT) + k for k in range(n) if 0 <= (st // SLOT) + k < SLOTS]
                score = min((have[x] - 1 - req[x]) for x in slots) if slots else -99
                if best_score is None or score > best_score or (score == best_score and abs(delta) < abs(best - planned)):
                    best, best_score = st, score
            for k in range(n):
                x = best // SLOT + k
                if 0 <= x < SLOTS:
                    have[x] -= 1
            start_utc = s.start_at + timedelta(minutes=best - _local_minutes(s.start_at, day, zone))
            if best != planned:
                moved += 1
            new.append({"start": start_utc.isoformat(timespec="minutes"), "minutes": br["minutes"], "kind": br["kind"]})
        s.breaks, s.updated_by, s.updated_at = new, by, datetime.utcnow()
    db.flush()
    return moved


def fill_week(db: Session, monday: date, by: str, max_days: int = 5) -> dict:
    """Give each person up to max_days shifts in the week, choosing for each day the shift type that covers the most
    of what the forecast still needs. Existing shifts are kept."""
    zone = regional.tz(db)
    tl = [t for t in templates(db) if t.active]
    people = planned_people(db)
    days = [monday + timedelta(days=i) for i in range(7)]
    have = {p.id: {s.day for s in db.scalars(select(Shift).where(Shift.user_id == p.id, Shift.day.between(days[0], days[-1])))} for p in people}
    added = 0
    for d in days:
        need = [r["staff"] for r in forecast(db, d)["intervals"]]
        cov = scheduled_by_slot(db, d)
        deficit = [max(0, n - c) for n, c in zip(need, cov)]
        if sum(deficit) == 0:
            continue
        for p in sorted(people, key=lambda p: len(have[p.id])):
            if d in have[p.id] or len(have[p.id]) >= max_days or sum(deficit) == 0:
                continue
            best, best_gain = None, 0
            for t in tl:
                st = int(t.start[:2]) * 60 + int(t.start[3:])
                gain = sum(1 for m in range(st, min(st + t.minutes, 1440), SLOT) if deficit[m // SLOT] > 0)
                if gain > best_gain:
                    best, best_gain = t, gain
            if not best:
                continue
            shift_from_template(db, p.id, d, best, by)
            have[p.id].add(d)
            added += 1
            st = int(best.start[:2]) * 60 + int(best.start[3:])
            for m in range(st, min(st + best.minutes, 1440), SLOT):
                deficit[m // SLOT] = max(0, deficit[m // SLOT] - 1)
    db.flush()
    return {"added": added}


# ------------------------------------------------------------------ adherence
def _expected(s: Shift | None, minute_utc: datetime) -> str:
    if not s or s.kind != "work" or not (s.start_at <= minute_utc < s.end_at):
        return "off"
    for b in s.breaks or []:
        st = datetime.fromisoformat(b["start"])
        if st <= minute_utc < st + timedelta(minutes=b["minutes"]):
            return "break"
    return "work"


def _timeline(db: Session, u: User, t0: datetime, t1: datetime) -> list[tuple[datetime, str, str]]:
    """[(from, status, reason)] for one person between t0 and t1, from the audit log of status changes."""
    ev = list(db.scalars(select(AuditLog).where(AuditLog.target == u.username, AuditLog.action.in_(("agent_status", "agent_pause", "agent_resume")),
                                                AuditLog.at < t1, AuditLog.at >= t0 - timedelta(days=2)).order_by(AuditLog.at)))
    state, reason, out = "offline", "", []
    for a in ev:
        d = a.detail or ""
        if a.action == "agent_status" and "->" in d:
            new = d.split("->", 1)[1].split("(")[0].strip()
            why = d.split("(", 1)[1].rstrip(")") if "(" in d else ""
        elif a.action == "agent_pause":
            new, why = "break", d.split(" in ")[0]
        else:
            new, why = "available", ""
        if a.at < t0:
            state, reason = new, why
        else:
            out.append((a.at, new, why))
    return [(t0, state, reason)] + out


def adherence(db: Session, day: date) -> dict:
    zone = regional.tz(db)
    grace = int(cfg(db).get("grace_minutes", 5))
    t0, t1 = regional.utc_bounds(day, day, zone)
    now = datetime.utcnow()
    end = min(t1, now)
    shifts = {s.user_id: s for s in db.scalars(select(Shift).where(Shift.day == day))}
    people = [u for u in planned_people(db) if u.id in shifts]
    rows, tot_in, tot_sched = [], 0, 0
    for u in people:
        s = shifts[u.id]
        tl = _timeline(db, u, t0, t1)
        if u.status and end == now and (u.status_since or len(tl) == 1):
            # the current status, from when it was set (or from the start of the day when nothing earlier was recorded)
            tl.append((max(t0, u.status_since) if u.status_since else t0, u.status, u.status_reason or ""))
        tl.sort(key=lambda x: x[0])
        sched = inside = worked = 0
        exceptions = []
        idx, cur = 0, tl[0][1]
        first_work = last_work = None
        m = max(t0, s.start_at - timedelta(minutes=60))
        stop = min(end, s.end_at + timedelta(minutes=60))
        while m < stop:
            while idx + 1 < len(tl) and tl[idx + 1][0] <= m:
                idx += 1
                cur = tl[idx][1]
            exp = _expected(s, m)
            actual = "work" if cur in WORKING else ("break" if cur == "break" else "off")
            if actual == "work":
                worked += 1
                first_work = first_work or m
                last_work = m
            if exp != "off":
                sched += 1
                inside += exp == actual
            m += timedelta(minutes=1)
        if s.kind == "work" and s.start_at <= end:
            if first_work is None and end > s.start_at + timedelta(minutes=grace):
                exceptions.append({"kind": "absent", "text": "Not signed in for the shift"})
            elif first_work and first_work > s.start_at + timedelta(minutes=grace):
                exceptions.append({"kind": "late", "text": f"Started {int((first_work - s.start_at).total_seconds() // 60)} min late"})
            if end >= s.end_at and last_work and last_work < s.end_at - timedelta(minutes=grace):
                exceptions.append({"kind": "early", "text": f"Finished {int((s.end_at - last_work).total_seconds() // 60)} min early"})
            for (a_t, st, why), nxt in zip(tl, tl[1:] + [(end, None, None)]):
                if st == "break" and a_t >= s.start_at and a_t < s.end_at:
                    mins = int((min(nxt[0], end) - a_t).total_seconds() // 60)
                    planned = next((b for b in (s.breaks or []) if abs((datetime.fromisoformat(b["start"]) - a_t).total_seconds()) <= 45 * 60), None)
                    if not planned and mins >= grace:
                        exceptions.append({"kind": "unplanned", "text": f"Unplanned break {mins} min" + (f" ({why})" if why else "")})
                    elif planned and mins > planned["minutes"] + grace:
                        exceptions.append({"kind": "long", "text": f"Break {mins} min (planned {planned['minutes']})"})
        tot_in += inside
        tot_sched += sched
        rows.append({"user_id": u.id, "name": u.full_name, "shift": shift_json(s, zone), "scheduled_minutes": sched, "in_adherence_minutes": inside,
                     "adherence": round(100 * inside / sched) if sched else None, "worked_minutes": worked,
                     "conformance": round(100 * min(worked, sched) / sched) if sched else None,
                     "exceptions": exceptions})
    rows.sort(key=lambda r: (r["adherence"] if r["adherence"] is not None else 101))
    return {"day": day.isoformat(), "zone": zone.key, "people": rows, "adherence": round(100 * tot_in / tot_sched) if tot_sched else None,
            "target": int(cfg(db).get("adherence_target_pct", 90)), "grace_minutes": grace}


def live(db: Session) -> dict:
    """Who should be doing what right now, and who isn't."""
    zone = regional.tz(db)
    now = datetime.utcnow()
    today = regional.local_today(zone)
    shifts = {s.user_id: s for s in db.scalars(select(Shift).where(Shift.day.in_((today, today - timedelta(days=1))))) if s.start_at <= now < s.end_at + timedelta(minutes=30)}
    grace = int(cfg(db).get("grace_minutes", 5))
    out = []
    for u in planned_people(db):
        s = shifts.get(u.id)
        exp = _expected(s, now)
        actual = "work" if (u.status or "offline") in WORKING else ("break" if u.status == "break" else "off")
        if exp == "off" and actual == "off":
            continue
        since = u.status_since or now
        mins = int((now - since).total_seconds() // 60)
        ok = exp == actual
        nxt = None
        if s:
            ups = sorted([datetime.fromisoformat(b["start"]) for b in (s.breaks or []) if datetime.fromisoformat(b["start"]) > now])
            nxt = regional.to_local(ups[0], zone).strftime("%H:%M") if ups else None
        out.append({"user_id": u.id, "name": u.full_name, "expected": exp, "status": u.status or "offline", "reason": u.status_reason or "",
                    "in_adherence": ok, "minutes": mins, "alert": (not ok) and mins >= grace,
                    "shift": shift_json(s, zone) if s else None, "next_break": nxt})
    out.sort(key=lambda r: (r["in_adherence"], -r["minutes"]))
    n = [r for r in out if r["expected"] != "off"]
    return {"at": regional.to_local(now, zone).strftime("%H:%M"), "people": out, "scheduled_now": len(n),
            "in_adherence": sum(1 for r in n if r["in_adherence"]), "alerts": sum(1 for r in out if r["alert"])}


def my_schedule(db: Session, u: User) -> dict:
    zone = regional.tz(db)
    today = regional.local_today(zone)
    tmap = {t.id: t for t in templates(db)}
    rows = [shift_json(s, zone, tmap) for s in db.scalars(select(Shift).where(Shift.user_id == u.id, Shift.day.between(today, today + timedelta(days=6))).order_by(Shift.day))]
    return {"today": today.isoformat(), "shifts": rows}
