"""Phase 6: staffing (Erlang C), customer segments, customers at risk of leaving, scheduled reports."""
from __future__ import annotations

import math
import statistics
from collections import defaultdict
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import Call, ReportRun, ReportSchedule, TransferSnapshot


# ------------------------------------------------------------------ Erlang C
def erlang_c(traffic: float, agents: int) -> float:
    """Probability a caller has to wait."""
    if agents <= traffic:
        return 1.0
    s = sum(traffic ** k / math.factorial(k) for k in range(agents))
    top = traffic ** agents / math.factorial(agents) * agents / (agents - traffic)
    return top / (s + top)


def agents_needed(calls_per_hour: float, aht_s: float, target_pct: float, target_s: float, max_agents: int = 200) -> dict:
    if calls_per_hour <= 0:
        return {"agents": 0, "service_level": 100.0, "occupancy": 0.0}
    traffic = calls_per_hour * aht_s / 3600
    for n in range(max(1, math.ceil(traffic)), max_agents):
        pw = erlang_c(traffic, n)
        sl = 1 - pw * math.exp(-(n - traffic) * target_s / aht_s)
        if sl * 100 >= target_pct:
            return {"agents": n, "service_level": round(sl * 100, 1), "occupancy": round(100 * traffic / n, 1)}
    return {"agents": max_agents, "service_level": None, "occupancy": None}


def staffing(db: Session, weeks: int = 4, target_pct: float = 80, target_s: float = 20, shrinkage_pct: float = 30, tz: str = "UTC") -> dict:
    zone = ZoneInfo(tz)
    since = datetime.utcnow() - timedelta(weeks=weeks)
    rows = db.execute(select(Call.started_at, Call.handled_by, Call.handle_s).where(Call.started_at >= since, Call.handled_by.in_(["human", "ai_then_human", "abandoned"]))).all()
    vol = defaultdict(int)
    aht = []
    for t, hb, h in rows:
        lt = t.replace(tzinfo=ZoneInfo("UTC")).astimezone(zone)
        vol[(lt.weekday(), lt.hour)] += 1
        if hb != "abandoned" and h:
            aht.append(h)
    a = statistics.mean(aht) if aht else 300
    grid = []
    for wd in range(7):
        for hr in range(24):
            cph = vol.get((wd, hr), 0) / weeks
            need = agents_needed(cph, a, target_pct, target_s)
            rostered = math.ceil(need["agents"] / (1 - shrinkage_pct / 100)) if need["agents"] else 0
            grid.append({"weekday": wd, "hour": hr, "calls_per_hour": round(cph, 1), **need, "rostered": rostered})
    return {"weeks": weeks, "aht_s": round(a), "target": f"{target_pct:.0f}% answered within {target_s:.0f} s", "shrinkage_pct": shrinkage_pct, "grid": grid,
            "note": "Calls that needed a person (people, AI-then-person and abandoned). Erlang C staffing; rostered = agents needed after shrinkage."}


# ------------------------------------------------------------------ segments
def segments(db: Session, days: int = 180) -> dict:
    now = datetime.utcnow()
    rows = db.execute(select(TransferSnapshot.customer_id, TransferSnapshot.created_at, TransferSnapshot.amount_usd)
                      .where(TransferSnapshot.created_at >= now - timedelta(days=days), TransferSnapshot.status == "COMPLETED")).all()
    per = defaultdict(list)
    for cid, t, a in rows:
        per[cid].append((t, a))
    values = sorted(sum(a for _, a in v) for v in per.values()) or [0]
    p75 = values[int(len(values) * 0.75)]
    out = defaultdict(lambda: {"customers": 0, "value_usd": 0.0})
    at_risk = []
    for cid, v in per.items():
        v.sort()
        times = [t for t, _ in v]
        total = sum(a for _, a in v)
        recency = (now - times[-1]).days
        gaps = [(b - a).days for a, b in zip(times, times[1:])]
        usual = statistics.median(gaps) if gaps else None
        if recency > 90:
            seg = "Dormant (no transfer for 90+ days)"
        elif usual is not None and len(v) >= 3 and recency > max(2 * usual, 21):
            seg = "At risk of leaving"
            at_risk.append({"customer": cid, "last_transfer_days": recency, "usual_gap_days": usual, "transfers": len(v), "value_usd": round(total, 2)})
        elif total >= p75 and len(v) >= 4:
            seg = "High value, regular"
        elif len(v) == 1:
            seg = "New or one-off"
        else:
            seg = "Regular"
        out[seg]["customers"] += 1
        out[seg]["value_usd"] += total
    return {"days": days, "segments": [{"segment": k, "customers": v["customers"], "value_usd": round(v["value_usd"], 2)} for k, v in sorted(out.items(), key=lambda x: -x[1]["value_usd"])],
            "at_risk": sorted(at_risk, key=lambda x: -x["value_usd"])[:200],
            "note": "Rule-based segments from completed transfers (recency, frequency, value). Not a trained prediction model."}


# ------------------------------------------------------------------ scheduled reports
def next_run(s: ReportSchedule, after: datetime, tz: str = "UTC") -> datetime:
    zone = ZoneInfo(tz)
    local = after.replace(tzinfo=ZoneInfo("UTC")).astimezone(zone)
    cand = local.replace(hour=s.hour_local, minute=0, second=0, microsecond=0)
    for _ in range(40):
        ok = cand > local and (s.frequency == "daily" or (s.frequency == "weekly" and cand.weekday() == (s.weekday or 0)) or (s.frequency == "monthly" and cand.day == 1))
        if ok:
            return cand.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)
        cand += timedelta(days=1)
    return (local + timedelta(days=1)).astimezone(ZoneInfo("UTC")).replace(tzinfo=None)


def run_due_schedules(db: Session, now: datetime | None = None) -> int:
    from .reports import REPORTS, to_csv
    now = now or datetime.utcnow()
    n = 0
    for s in db.scalars(select(ReportSchedule).where(ReportSchedule.active.is_(True), ReportSchedule.next_run_at <= now)):
        r = REPORTS.get(s.report_id)
        if not r or s.owner_role not in r.roles:
            s.active = False
            continue
        viewer = SimpleNamespace(role=s.owner_role, username=s.owner)
        from .regional import localize_result, tz_name
        zn = tz_name(db)
        res = localize_result(r.run(db, {**(s.params or {}), "_tz": zn}, viewer), zn)
        from . import mailer
        csv_text = to_csv(res)
        try:
            to = mailer.emails(s.recipients, "Recipients")
        except mailer.Invalid:
            to = []
        extra = []
        fmt = (s.params or {}).get("format") or "csv"         # 8.4.7: csv | xlsx | pdf | all (branded Excel / PDF attached)
        if fmt in ("xlsx", "pdf", "all"):
            from . import exports
            m = exports.meta_for(db, None, r.title, s.params or {})
            m["lang"] = (s.params or {}).get("lang") or m["lang"]
            if fmt in ("xlsx", "all"):
                extra.append(("xlsx", exports.to_xlsx(res, m)))
            if fmt in ("pdf", "all"):
                extra.append(("pdf", exports.to_pdf(res, m)))
        sent = bool(to) and mailer.report(db, to, r.title, csv_text, len(res["rows"]), str((s.params or {}).get("days") or "report default"), f"report:{s.id}",
                                          extra=extra)
        delivery = f"emailed to {', '.join(to)}" if sent else (f"stored; email is off (System settings > Email)" if to else "stored; no valid recipient address")
        db.add(ReportRun(schedule_id=s.id, report_id=s.report_id, at=now, rows=len(res["rows"]), csv=csv_text, delivery=delivery[:400]))
        s.last_run_at, s.next_run_at = now, next_run(s, now, zn)
        n += 1
    return n


# ------------------------------------------------------------------ call-volume forecast (Phase 6: predictive analytics)
PERSON = ("human", "ai_then_human", "abandoned")  # calls that needed (or asked for) a person


def _hourly(db: Session, since: datetime, until: datetime, zone: ZoneInfo) -> tuple[dict, dict]:
    """Calls per local (date, hour): all calls, and calls that needed a person."""
    allc, person = defaultdict(int), defaultdict(int)
    for t, hb in db.execute(select(Call.started_at, Call.handled_by).where(Call.started_at >= since, Call.started_at < until)).all():
        lt = t.replace(tzinfo=ZoneInfo("UTC")).astimezone(zone)
        allc[(lt.date(), lt.hour)] += 1
        if hb in PERSON:
            person[(lt.date(), lt.hour)] += 1
    return allc, person


def _profile(series: dict, start, days: int, weeks: int, decay: float) -> tuple[dict, float]:
    """Weighted weekday x hour profile from the `weeks` weeks before `start` (recent weeks count more),
    and a damped trend factor (last 2 weeks vs the 2 before, limited to +/-20%)."""
    prof = {}
    for wd in range(7):
        for h in range(24):
            num = den = 0.0
            for k in range(1, weeks + 1):
                d0 = start - timedelta(days=7 * k)
                for d in (d0 + timedelta(days=i) for i in range(7)):
                    if d.weekday() == wd:
                        w = decay ** (k - 1)
                        num += w * series.get((d, h), 0)
                        den += w
            prof[(wd, h)] = num / den if den else 0.0
    def total(a, b):
        return sum(v for (d, _), v in series.items() if a <= d < b)
    recent, before = total(start - timedelta(days=14), start), total(start - timedelta(days=28), start - timedelta(days=14))
    trend = min(1.2, max(0.8, recent / before)) if before else 1.0
    trend = 1 + (trend - 1) * 0.5  # damped: half of the recent change carries forward
    return prof, trend


def _predict(series: dict, start, days: int, weeks: int, decay: float) -> dict:
    prof, trend = _profile(series, start, days, weeks, decay)
    return {(start + timedelta(days=i), h): prof[((start + timedelta(days=i)).weekday(), h)] * trend for i in range(days) for h in range(24)}


def forecast(db: Session, days: int = 14, weeks: int = 6, decay: float = 0.75, aht_s: float | None = None, target_pct: float = 80, target_s: float = 20,
             shrinkage_pct: float = 30, tz: str = "UTC", now: datetime | None = None) -> dict:
    """Calls per hour for the next `days` days from the weekday/hour pattern of recent weeks with a damped trend.
    Checked against the last full week it didn't see (backtest), next to the simple 'same as last week' rule."""
    zone = ZoneInfo(tz)
    now = now or datetime.utcnow()
    today = now.replace(tzinfo=ZoneInfo("UTC")).astimezone(zone).date()
    span_start = datetime.combine(today - timedelta(days=7 * (weeks + 2)), datetime.min.time()) - timedelta(hours=14)
    allc, person = _hourly(db, span_start, datetime.combine(today, datetime.min.time()) + timedelta(days=1), zone)
    history_days = len({d for d, _ in allc})

    # Backtest: forecast the last full 7 days from the weeks before them, compare daily totals.
    bt_start = today - timedelta(days=7)
    bt = _predict(allc, bt_start, 7, weeks, decay)
    actual_d = [sum(allc.get((bt_start + timedelta(days=i), h), 0) for h in range(24)) for i in range(7)]
    model_d = [sum(bt[(bt_start + timedelta(days=i), h)] for h in range(24)) for i in range(7)]
    naive_d = [sum(allc.get((bt_start + timedelta(days=i - 7), h), 0) for h in range(24)) for i in range(7)]
    def wape(pred):
        tot = sum(actual_d)
        return round(100 * sum(abs(p - a) for p, a in zip(pred, actual_d)) / tot, 1) if tot else None
    err, err_naive = wape(model_d), wape(naive_d)
    hourly_err = None
    tot_h = sum(allc.get((bt_start + timedelta(days=i), h), 0) for i in range(7) for h in range(24))
    if tot_h:
        hourly_err = round(100 * sum(abs(bt[(bt_start + timedelta(days=i), h)] - allc.get((bt_start + timedelta(days=i), h), 0)) for i in range(7) for h in range(24)) / tot_h, 1)

    # Forecast from today
    fa = _predict(allc, today, days, weeks, decay)
    fp = _predict(person, today, days, weeks, decay)
    if aht_s is None:
        hs = [h for (h,) in db.execute(select(Call.handle_s).where(Call.started_at >= now - timedelta(weeks=4), Call.handled_by.in_(["human", "ai_then_human"]), Call.handle_s > 0)).all()]
        aht_s = statistics.mean(hs) if hs else 300
    rel = (err or 25) / 100
    out_days, grid = [], []
    for i in range(days):
        d = today + timedelta(days=i)
        hours = []
        for h in range(24):
            cph = fp[(d, h)]
            need = agents_needed(cph, aht_s, target_pct, target_s)
            rostered = math.ceil(need["agents"] / (1 - shrinkage_pct / 100)) if need["agents"] else 0
            hours.append({"hour": h, "calls": round(fa[(d, h)], 1), "person_calls": round(cph, 1), "agents": need["agents"], "rostered": rostered})
            grid.append({"date": d.isoformat(), "weekday": d.weekday(), "hour": h, "calls_per_hour": round(cph, 1), **need, "rostered": rostered})
        tot, ptot = sum(x["calls"] for x in hours), sum(x["person_calls"] for x in hours)
        sd = math.sqrt(tot + (rel * tot) ** 2)  # random (Poisson) variation plus the model's measured error
        peak = max(hours, key=lambda x: x["person_calls"])
        out_days.append({"date": d.isoformat(), "calls": round(tot), "low": max(0, round(tot - 1.28 * sd)), "high": round(tot + 1.28 * sd),
                         "person_calls": round(ptot), "peak_hour": peak["hour"], "peak_rostered": max(x["rostered"] for x in hours),
                         "agent_hours": sum(x["rostered"] for x in hours)})
    recent = [{"date": (today - timedelta(days=k)).isoformat(), "calls": sum(allc.get((today - timedelta(days=k), h), 0) for h in range(24))} for k in range(28, 0, -1)]
    return {"from": today.isoformat(), "days": out_days, "recent": recent, "grid": grid, "aht_s": round(aht_s),
            "target": f"{target_pct:.0f}% answered within {target_s:.0f} s", "shrinkage_pct": shrinkage_pct,
            "accuracy": {"backtest_week": f"{bt_start.isoformat()} to {(today - timedelta(days=1)).isoformat()}", "daily_error_pct": err,
                         "naive_daily_error_pct": err_naive, "hourly_error_pct": hourly_err, "beats_naive": (err is not None and err_naive is not None and err <= err_naive)},
            "history_days": history_days, "enough_history": history_days >= 28,
            "method": (f"Weekday-by-hour pattern of the last {weeks} weeks (each older week counts {int(decay * 100)}% of the one after it) with a damped "
                       "trend (half of the change between the last two fortnights, at most 20%). Range = 80% band from normal call randomness plus "
                       "the error measured on the last week. Public holidays and campaigns aren't known to the model: adjust those days by hand.")}
