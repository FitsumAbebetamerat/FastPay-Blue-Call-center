"""Report catalogue. Each report declares who may run it and masks data for the viewer's role.

Add a report: write a function (db, params, user) -> dict(columns, rows, [summary], [chart]) and register it in REPORTS.
"""
from __future__ import annotations

import csv
from zoneinfo import ZoneInfo
import io
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Callable

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.orm import Session

from .models import AuditLog, Call, Case, Customer, IvrSession, TransferSnapshot, User
from .regional import local_day_sql, local_today, to_local, utc_bounds
from .security import mask_name, mask_phone, sees_compliance_detail, sees_full_pii

FACE = {"AUTHORIZED": "In progress", "COMPLETED": "Paid", "REVERSED": "Reversed", "FAILED": "Unsuccessful", "CANCELLED": "Cancelled",
        "SUSPENDED": "Under review", "TIMEOUT": "In progress", "UNKNOWN": "In progress"}
FINAL = {"COMPLETED", "REVERSED", "FAILED", "CANCELLED"}
REASON_LABEL = {"kyc_expired": "ID document expired", "kyc_rejected": "KYC rejected", "doc_mismatch": "Document details don't match",
                "pending_edd": "Enhanced due diligence pending", "sanctions_review": "Screening match under review", "fraud_hold": "Fraud investigation"}
RESTRICTED_REASONS = {"sanctions_review", "fraud_hold"}
COUNTRY = {"US": "United States", "AE": "United Arab Emirates", "SA": "Saudi Arabia", "GB": "United Kingdom", "CA": "Canada", "DE": "Germany"}


@dataclass
class Report:
    id: str
    title: str
    group: str
    description: str
    roles: set[str]
    run: Callable
    params: list[str] = field(default_factory=lambda: ["from", "to"])


def _zone(p: dict) -> ZoneInfo:
    return ZoneInfo(p.get("_tz") or "UTC")


def _range(p: dict) -> tuple[datetime, datetime]:
    """from/to are days in the system time zone; returned as stored-UTC bounds."""
    zone = _zone(p)
    to = p.get("to") or local_today(zone)
    fr = p.get("from") or (to - timedelta(days=29))
    return utc_bounds(fr, to, zone)


def pct(a, b):
    return round(100 * a / b, 1) if b else None


def col(key, label, type_="text"):
    return {"key": key, "label": label, "type": type_}


def reason_for(c: Customer, user: User) -> str:
    if c.disabled_reason in RESTRICTED_REASONS and not sees_compliance_detail(user):
        return "Compliance hold (details restricted)"
    return REASON_LABEL.get(c.disabled_reason or "", c.disabled_reason or "")


def who(c: Customer, user: User) -> tuple[str, str]:
    return (c.full_name, c.phone) if sees_full_pii(user) else (mask_name(c.full_name), mask_phone(c.phone))


# ------------------------------------------------------------------ contact center
def cc_daily(db: Session, p: dict, user: User):
    fr, to = _range(p)
    d = local_day_sql(db, Call.started_at, p.get("_tz") or "UTC")
    q = (select(d.label("day"), func.count(), func.sum(case((Call.handled_by == "human", 1), else_=0)), func.sum(case((Call.handled_by == "ai", 1), else_=0)),
                func.sum(case((Call.handled_by == "ai_then_human", 1), else_=0)), func.sum(case((Call.handled_by == "abandoned", 1), else_=0)),
                func.avg(case((Call.handled_by == "human", Call.wait_s))), func.avg(case((Call.handled_by != "abandoned", Call.handle_s))), func.avg(Call.csat))
         .where(Call.started_at.between(fr, to), Call.direction != "outbound", Call.is_test.is_not(True)).group_by(d).order_by(d))
    rows = []
    for day, n, h, ai, aih, ab, wait, aht, csat in db.execute(q):
        answered = n - ab
        rows.append({"day": str(day), "calls": n, "human": h, "ai": ai, "ai_then_human": aih, "abandoned": ab,
                     "containment": pct(ai, answered), "abandon_rate": pct(ab, n), "avg_wait_s": round(wait or 0), "aht_s": round(aht or 0),
                     "csat": round(csat, 2) if csat else None})
    tot = sum(r["calls"] for r in rows)
    ab = sum(r["abandoned"] for r in rows)
    ai = sum(r["ai"] for r in rows)
    return {"columns": [col("day", "Date", "date"), col("calls", "Calls", "int"), col("human", "Handled by people", "int"), col("ai", "Handled by AI", "int"),
                        col("ai_then_human", "AI then person", "int"), col("abandoned", "Abandoned", "int"), col("containment", "AI containment %", "pct"),
                        col("abandon_rate", "Abandon %", "pct"), col("avg_wait_s", "Avg wait for a person (s)", "int"), col("aht_s", "Avg handle time (s)", "int"),
                        col("csat", "CSAT (1-5)", "num")],
            "rows": rows, "summary": {"Calls": tot, "AI containment %": pct(ai, tot - ab), "Abandon %": pct(ab, tot)},
            "chart": {"type": "line", "x": "day", "series": [["human", "People"], ["ai", "AI"], ["ai_then_human", "AI then person"], ["abandoned", "Abandoned"]]}}


def _queue_sl(db: Session) -> dict:
    from .pbx import cfg
    try:
        return {q["name"]: int(q.get("service_level_seconds") or 30) for q in cfg(db).get("queues") or []}
    except Exception:  # noqa: BLE001
        return {}


def _inbound(db: Session, fr, to):
    return db.scalars(select(Call).where(Call.started_at.between(fr, to), Call.direction != "outbound", Call.is_test.is_not(True)).limit(200000))


def _stats(cs: list, sl_s) -> dict:
    n = len(cs)
    ab = sum(1 for c in cs if c.handled_by == "abandoned")
    ppl = [c for c in cs if c.handled_by in ("human", "ai_then_human")]
    ai = sum(1 for c in cs if c.handled_by == "ai")
    in_sl = sum(1 for c in ppl if (c.wait_s or 0) <= sl_s(c))
    talk = [c.handle_s or 0 for c in cs if c.handled_by != "abandoned"]
    waits = [c.wait_s or 0 for c in ppl]
    return {"offered": n, "answered": len(ppl), "ai": ai, "abandoned": ab, "abandon_rate": pct(ab, n),
            "sl": pct(in_sl, len(ppl) + ab), "avg_wait_s": round(sum(waits) / len(waits)) if waits else 0, "max_wait_s": max([c.wait_s or 0 for c in cs], default=0),
            "aht_s": round(sum(talk) / len(talk)) if talk else 0}


QCOLS = [col("offered", "Calls offered", "int"), col("answered", "Answered by people", "int"), col("ai", "Handled by AI", "int"), col("abandoned", "Abandoned", "int"),
         col("abandon_rate", "Abandon %", "pct"), col("sl", "Service level %", "pct"), col("avg_wait_s", "Avg wait (s)", "int"),
         col("max_wait_s", "Longest wait (s)", "int"), col("aht_s", "Avg handle (s)", "int")]


def cc_queues(db: Session, p: dict, user: User):
    """8.6.3: each queue's offered, answered, abandoned and service level (answered by a person within the queue's target,
    out of calls answered by people or abandoned)."""
    fr, to = _range(p)
    sls = _queue_sl(db)
    by = {}
    for c in _inbound(db, fr, to):
        by.setdefault(c.queue or "-", []).append(c)
    sl_of = lambda c: sls.get(c.queue, 30)  # noqa: E731
    rows = [{"queue": q, "target_s": sls.get(q, 30), **_stats(cs, sl_of)} for q, cs in sorted(by.items())]
    allc = [c for cs in by.values() for c in cs]
    tot = _stats(allc, sl_of) if allc else {}
    return {"columns": [col("queue", "Queue"), col("target_s", "Target (s)", "int")] + QCOLS, "rows": rows,
            "summary": {"Calls offered": tot.get("offered", 0), "Service level %": tot.get("sl"), "Abandon %": tot.get("abandon_rate")},
            "chart": {"type": "bar", "x": "queue", "series": [["answered", "Answered by people"], ["ai", "AI"], ["abandoned", "Abandoned"]]}}


def cc_hourly(db: Session, p: dict, user: User):
    """8.6.3: calls by hour of the day (system time zone) over the period: when customers call and when service suffers."""
    fr, to = _range(p)
    zone = _zone(p)
    sls = _queue_sl(db)
    by = {h: [] for h in range(24)}
    for c in _inbound(db, fr, to):
        by[to_local(c.started_at, zone).hour].append(c)
    sl_of = lambda c: sls.get(c.queue, 30)  # noqa: E731
    rows = [{"hour": f"{h:02d}:00-{h:02d}:59", **_stats(cs, sl_of)} for h, cs in by.items() if cs]
    return {"columns": [col("hour", "Hour")] + QCOLS, "rows": rows, "summary": {"Busiest hour": max(rows, key=lambda r: r["offered"])["hour"] if rows else "-"},
            "chart": {"type": "bar", "x": "hour", "series": [["offered", "Calls offered"], ["abandoned", "Abandoned"]]}}


def cc_agents(db: Session, p: dict, user: User):
    fr, to = _range(p)
    q = (select(User.full_name, User.team, User.languages, func.count(Call.id), func.avg(Call.handle_s),
                func.avg(case((Call.first_contact_resolved.is_(True), 1.0), else_=0.0)), func.avg(Call.csat),
                func.sum(case((Call.disposition.in_(["case_created", "escalated"]), 1), else_=0)))
         .join(Call, Call.agent_id == User.id).where(Call.started_at.between(fr, to)).group_by(User.id).order_by(func.count(Call.id).desc()))
    rows = [{"agent": n, "team": t, "languages": l, "calls": c, "aht_s": round(a or 0), "fcr": round(100 * (f or 0), 1), "csat": round(s, 2) if s else None, "cases": k}
            for n, t, l, c, a, f, s, k in db.execute(q)]
    return {"columns": [col("agent", "Agent"), col("team", "Team"), col("languages", "Languages"), col("calls", "Calls", "int"), col("aht_s", "Avg handle (s)", "int"),
                        col("fcr", "Resolved first time %", "pct"), col("csat", "CSAT", "num"), col("cases", "Cases raised", "int")], "rows": rows}


def cc_language(db: Session, p: dict, user: User):
    fr, to = _range(p)
    q = (select(Call.language, func.count(), func.sum(case((Call.handled_by.in_(["ai", "ai_then_human"]), 1), else_=0)),
                func.sum(case((Call.handled_by == "abandoned", 1), else_=0)), func.avg(case((Call.handled_by == "human", Call.wait_s))), func.avg(Call.csat))
         .where(Call.started_at.between(fr, to)).group_by(Call.language).order_by(func.count().desc()))
    rows = [{"language": l, "calls": n, "ai_share": pct(ai, n), "abandon_rate": pct(ab, n), "avg_wait_s": round(w or 0), "csat": round(c, 2) if c else None}
            for l, n, ai, ab, w, c in db.execute(q)]
    return {"columns": [col("language", "Language"), col("calls", "Calls", "int"), col("ai_share", "AI involved %", "pct"), col("abandon_rate", "Abandon %", "pct"),
                        col("avg_wait_s", "Avg wait for a person (s)", "int"), col("csat", "CSAT", "num")], "rows": rows,
            "chart": {"type": "bar", "x": "language", "series": [["calls", "Calls"]]}}


def cc_intents(db: Session, p: dict, user: User):
    fr, to = _range(p)
    total = db.scalar(select(func.count()).where(Call.started_at.between(fr, to))) or 0
    q = (select(Call.intent, func.count(), func.avg(case((Call.first_contact_resolved.is_(True), 1.0), else_=0.0)),
                func.sum(case((Call.handled_by == "ai", 1), else_=0)))
         .where(Call.started_at.between(fr, to), Call.handled_by != "abandoned").group_by(Call.intent).order_by(func.count().desc()))
    rows = [{"intent": i, "calls": n, "share": pct(n, total), "fcr": round(100 * (f or 0), 1), "ai_only": pct(ai, n)} for i, n, f, ai in db.execute(q)]
    return {"columns": [col("intent", "Reason for calling"), col("calls", "Calls", "int"), col("share", "% of all calls", "pct"),
                        col("fcr", "Resolved first time %", "pct"), col("ai_only", "Handled by AI alone %", "pct")], "rows": rows,
            "chart": {"type": "bar", "x": "intent", "series": [["calls", "Calls"]]}}


def cc_ai_review(db: Session, p: dict, user: User):
    fr, to = _range(p)
    q = (select(Call).where(Call.started_at.between(fr, to), Call.handled_by.in_(["ai", "ai_then_human"]), Call.ai_reviewed.is_(False))
         .order_by(Call.started_at.desc()).limit(500))
    rows = [{"id": c.id, "time": c.started_at.isoformat(timespec="minutes"), "language": c.language, "intent": c.intent,
             "handled_by": "AI" if c.handled_by == "ai" else "AI then person", "outcome": (c.disposition or "").replace("_", " "), "csat": c.csat} for c in db.scalars(q)]
    return {"columns": [col("id", "Call", "int"), col("time", "Time (UTC)", "datetime"), col("language", "Language"), col("intent", "Reason"),
                        col("handled_by", "Handled by"), col("outcome", "Outcome"), col("csat", "CSAT", "num")], "rows": rows,
            "summary": {"Waiting for review": len(rows)}}


# ------------------------------------------------------------------ cases
def cases_sla(db: Session, p: dict, user: User):
    fr, to = _range(p)
    now = datetime.utcnow()
    q = (select(Case.category, Case.priority, func.count(), func.sum(case((Case.resolved_at.is_not(None), 1), else_=0)),
                func.sum(case((and_(Case.resolved_at.is_not(None), Case.resolved_at <= Case.due_at), 1), else_=0)),
                func.sum(case((and_(Case.resolved_at.is_(None), Case.due_at < now), 1), else_=0)))
         .where(Case.opened_at.between(fr, to)).group_by(Case.category, Case.priority).order_by(Case.priority, func.count().desc()))
    rows = []
    for cat, pri, n, res, met, breached in db.execute(q):
        rows.append({"category": cat, "priority": pri, "opened": n, "resolved": res, "met": pct(met, res), "open_overdue": breached})
    met_all = sum((r["met"] or 0) * r["resolved"] for r in rows) / max(1, sum(r["resolved"] for r in rows))
    return {"columns": [col("category", "Case type"), col("priority", "Priority"), col("opened", "Opened", "int"), col("resolved", "Resolved", "int"),
                        col("met", "Resolved within SLA %", "pct"), col("open_overdue", "Open and overdue", "int")], "rows": rows,
            "summary": {"Resolved within SLA %": round(met_all, 1), "Open and overdue": sum(r["open_overdue"] for r in rows)}}


def cases_backlog(db: Session, p: dict, user: User):
    now = datetime.utcnow()
    open_cases = db.scalars(select(Case).where(Case.resolved_at.is_(None))).all()
    buckets = [("d0", "Under 1 day", 1), ("d1", "1-3 days", 3), ("d3", "3-7 days", 7), ("d7", "7-14 days", 14), ("d14", "Over 14 days", 10**6)]
    agg = defaultdict(lambda: defaultdict(int))
    for c in open_cases:
        age = (now - c.opened_at).total_seconds() / 86400
        key = (c.department, c.priority)
        for k, _, lim in buckets:
            if age < lim:
                agg[key][k] += 1
                break
        agg[key]["total"] += 1
        agg[key]["overdue"] += int(c.due_at < now)
    rows = [{"department": d, "priority": pr, **{k: v[k] for k, _, _ in buckets}, "total": v["total"], "overdue": v["overdue"]} for (d, pr), v in sorted(agg.items())]
    return {"columns": [col("department", "Department"), col("priority", "Priority")] + [col(k, l, "int") for k, l, _ in buckets] +
                       [col("total", "Open", "int"), col("overdue", "Overdue", "int")], "rows": rows, "params": [],
            "summary": {"Open cases": len(open_cases), "Overdue": sum(r["overdue"] for r in rows)}}


# ------------------------------------------------------------------ KYC & compliance
def kyc_disabled(db: Session, p: dict, user: User):
    now = datetime.utcnow()
    q = select(Customer).where(Customer.account_status.in_(["disabled", "restricted"])).order_by(Customer.disabled_at)
    if p.get("reason"):
        q = q.where(Customer.disabled_reason == p["reason"])
    if p.get("status"):
        q = q.where(Customer.account_status == p["status"])
    rows = []
    for c in db.scalars(q):
        days = (now - c.disabled_at).days if c.disabled_at else None
        if p.get("min_days") and (days or 0) < int(p["min_days"]):
            continue
        name, phone = who(c, user)
        rows.append({"customer": c.id, "name": name, "phone": phone, "country": COUNTRY.get(c.country, c.country), "language": c.language,
                     "status": c.account_status.title(), "reason": reason_for(c, user), "since": to_local(c.disabled_at, _zone(p)).date().isoformat() if c.disabled_at else "",
                     "days": days, "kyc": c.kyc_status.replace("_", " "), "next_action": c.next_action if (c.disabled_reason not in RESTRICTED_REASONS or sees_compliance_detail(user)) else "Handled by Compliance",
                     "owner": c.owner_team})
    by = defaultdict(int)
    for r in rows:
        by[r["reason"]] += 1
    return {"columns": [col("customer", "Customer ID"), col("name", "Name"), col("phone", "Phone"), col("country", "Sends from"), col("language", "Language"),
                        col("status", "Account"), col("reason", "Reason"), col("since", "Since", "date"), col("days", "Days", "int"), col("kyc", "KYC status"),
                        col("next_action", "Next action"), col("owner", "Owner team")],
            "rows": rows, "params": ["status", "reason", "min_days"],
            "summary": {"Accounts": len(rows), "Disabled": sum(r["status"] == "Disabled" for r in rows), "Restricted": sum(r["status"] == "Restricted" for r in rows),
                        "Over 30 days": sum((r["days"] or 0) > 30 for r in rows)},
            "chart": {"type": "bar", "x": "reason", "series": [["count", "Accounts"]], "data": [{"reason": k, "count": v} for k, v in sorted(by.items(), key=lambda x: -x[1])]}}


def kyc_expiring(db: Session, p: dict, user: User):
    days = int(p.get("days") or 30)
    today = local_today(_zone(p))
    q = (select(Customer).where(Customer.kyc_expiry.between(today, today + timedelta(days=days)), Customer.account_status == "active")
         .order_by(Customer.kyc_expiry))
    rows = []
    for c in db.scalars(q):
        name, phone = who(c, user)
        row = {"customer": c.id, "name": name, "phone": phone, "language": c.language, "expires": c.kyc_expiry.isoformat(), "days_left": (c.kyc_expiry - today).days}
        if sees_compliance_detail(user):
            row["risk"] = c.risk_level
        rows.append(row)
    cols = [col("customer", "Customer ID"), col("name", "Name"), col("phone", "Phone"), col("language", "Language"), col("expires", "ID expires", "date"), col("days_left", "Days left", "int")]
    if sees_compliance_detail(user):
        cols.append(col("risk", "Risk"))
    return {"columns": cols, "rows": rows, "params": ["days"], "summary": {"Expiring": len(rows), "Within 7 days": sum(r["days_left"] <= 7 for r in rows)}}


def kyc_pending(db: Session, p: dict, user: User):
    now = datetime.utcnow()
    rows = []
    for c in db.scalars(select(Customer).where(Customer.kyc_status.in_(["pending", "review_due"])).order_by(Customer.kyc_submitted_at)):
        name, _ = who(c, user)
        waited = round((now - c.kyc_submitted_at).total_seconds() / 3600) if c.kyc_submitted_at else None
        rows.append({"customer": c.id, "name": name, "type": "New verification" if c.kyc_status == "pending" else "Periodic review due",
                     "submitted": c.kyc_submitted_at.isoformat(timespec="minutes") if c.kyc_submitted_at else "", "waiting_h": waited, "language": c.language})
    return {"columns": [col("customer", "Customer ID"), col("name", "Name"), col("type", "Type"), col("submitted", "Submitted (UTC)", "datetime"),
                        col("waiting_h", "Waiting (hours)", "int"), col("language", "Language")], "rows": rows, "params": [],
            "summary": {"Waiting": len(rows), "Waiting over 48 h": sum((r["waiting_h"] or 0) > 48 for r in rows)}}


def kyc_summary(db: Session, p: dict, user: User):
    q = (select(Customer.country, func.count(), *[func.sum(case((Customer.kyc_status == s, 1), else_=0)) for s in ("verified", "pending", "review_due", "expired", "rejected")],
                func.sum(case((Customer.account_status.in_(["disabled", "restricted"]), 1), else_=0)))
         .group_by(Customer.country).order_by(func.count().desc()))
    rows = [{"country": COUNTRY.get(c, c), "customers": n, "verified": pct(v, n), "pending": pe, "review_due": rd, "expired": ex, "rejected": rj, "blocked": bl}
            for c, n, v, pe, rd, ex, rj, bl in db.execute(q)]
    return {"columns": [col("country", "Sends from"), col("customers", "Customers", "int"), col("verified", "Verified %", "pct"), col("pending", "Pending", "int"),
                        col("review_due", "Review due", "int"), col("expired", "Expired", "int"), col("rejected", "Rejected", "int"), col("blocked", "Disabled or restricted", "int")],
            "rows": rows, "params": []}


def risk_high(db: Session, p: dict, user: User):
    rows = [{"customer": c.id, "name": c.full_name, "country": COUNTRY.get(c.country, c.country), "risk": c.risk_level, "kyc": c.kyc_status.replace("_", " "),
             "account": c.account_status, "reason": REASON_LABEL.get(c.disabled_reason or "", "")}
            for c in db.scalars(select(Customer).where(Customer.risk_level.in_(["High", "Critical"])).order_by(Customer.risk_level.desc(), Customer.id))]
    return {"columns": [col("customer", "Customer ID"), col("name", "Name"), col("country", "Sends from"), col("risk", "Risk"), col("kyc", "KYC status"),
                        col("account", "Account"), col("reason", "Restriction")], "rows": rows, "params": [],
            "summary": {"High": sum(r["risk"] == "High" for r in rows), "Critical": sum(r["risk"] == "Critical" for r in rows)}}


# ------------------------------------------------------------------ transfers
def tx_status(db: Session, p: dict, user: User):
    fr, to = _range(p)
    q = (select(TransferSnapshot.status, func.count(), func.sum(TransferSnapshot.amount_usd)).where(TransferSnapshot.created_at.between(fr, to))
         .group_by(TransferSnapshot.status).order_by(func.count().desc()))
    data = list(db.execute(q))
    total = sum(n for _, n, _ in data)
    raw = user.role in ("manager", "compliance")
    agg = defaultdict(lambda: [0, 0.0])
    for s, n, v in data:
        k = s if raw else FACE.get(s, s)
        agg[k][0] += n
        agg[k][1] += v or 0
    rows = [{"status": k, "label": FACE.get(k, k), "transfers": n, "share": pct(n, total), "value_usd": round(v, 2)} for k, (n, v) in sorted(agg.items(), key=lambda x: -x[1][0])]
    cols = [col("status", "Fastpay Connect status" if raw else "Status")] + ([col("label", "Customer sees")] if raw else []) + \
           [col("transfers", "Transfers", "int"), col("share", "%", "pct"), col("value_usd", "Value (USD)", "money")]
    return {"columns": cols, "rows": rows, "summary": {"Transfers": total, "Value (USD)": round(sum(r["value_usd"] for r in rows), 2)}}


def tx_stuck(db: Session, p: dict, user: User):
    hours = int(p.get("hours") or 24)
    now = datetime.utcnow()
    q = (select(TransferSnapshot).where(TransferSnapshot.status.not_in(FINAL), TransferSnapshot.created_at < now - timedelta(hours=hours))
         .order_by(TransferSnapshot.created_at))
    raw = user.role in ("manager", "compliance")
    rows = [{"ref": t.ref, "created": t.created_at.isoformat(timespec="minutes"), "hours": round((now - t.created_at).total_seconds() / 3600),
             "status": t.status if raw else FACE.get(t.status, t.status), "channel": "Wallet" if t.payout_channel == "MOBILE_MONEY" else "Bank",
             "provider": t.provider, "amount_usd": t.amount_usd} for t in db.scalars(q)]
    return {"columns": [col("ref", "Transfer"), col("created", "Created (UTC)", "datetime"), col("hours", "Hours waiting", "int"), col("status", "Status"),
                        col("channel", "Payout"), col("provider", "Provider"), col("amount_usd", "Amount (USD)", "money")], "rows": rows, "params": ["hours"],
            "summary": {"Not final": len(rows), "Value (USD)": round(sum(r["amount_usd"] for r in rows), 2)}}


def tx_corridor(db: Session, p: dict, user: User):
    fr, to = _range(p)
    q = (select(TransferSnapshot.origin_country, TransferSnapshot.payout_channel, TransferSnapshot.provider, func.count(), func.sum(TransferSnapshot.amount_usd),
                func.sum(case((TransferSnapshot.status == "COMPLETED", 1), else_=0)))
         .where(TransferSnapshot.created_at.between(fr, to)).group_by(TransferSnapshot.origin_country, TransferSnapshot.payout_channel, TransferSnapshot.provider)
         .order_by(func.sum(TransferSnapshot.amount_usd).desc()))
    rows = [{"corridor": f"{COUNTRY.get(o, o)} → Ethiopia", "payout": "Wallet" if ch == "MOBILE_MONEY" else "Bank", "provider": pr, "transfers": n,
             "value_usd": round(v or 0, 2), "avg_usd": round((v or 0) / n, 2), "paid": pct(ok, n)} for o, ch, pr, n, v, ok in db.execute(q)]
    return {"columns": [col("corridor", "Corridor"), col("payout", "Payout"), col("provider", "Provider"), col("transfers", "Transfers", "int"),
                        col("value_usd", "Value (USD)", "money"), col("avg_usd", "Average (USD)", "money"), col("paid", "Paid %", "pct")], "rows": rows}


def audit_report(db: Session, p: dict, user: User):
    fr, to = _range(p)
    q = select(AuditLog).where(AuditLog.at.between(fr, to)).order_by(AuditLog.at.desc()).limit(2000)
    rows = [{"at": a.at.isoformat(timespec="seconds"), "user": a.username, "role": a.role, "action": a.action, "target": a.target or "", "detail": a.detail or ""} for a in db.scalars(q)]
    return {"columns": [col("at", "Time (UTC)", "datetime"), col("user", "User"), col("role", "Role"), col("action", "Action"), col("target", "Target"), col("detail", "Detail")], "rows": rows}


def ivr_performance(db: Session, p: dict, user: User):
    fr, to = _range(p)
    rows = defaultdict(lambda: defaultdict(float))
    for sx in db.scalars(select(IvrSession).where(IvrSession.started_at.between(fr, to), IvrSession.test.is_(False))):
        d = rows[to_local(sx.started_at, _zone(p)).date().isoformat()]
        d["sessions"] += 1
        d[sx.outcome or "active"] += 1
        if sx.ended_at:
            d["secs"] += (sx.ended_at - sx.started_at).total_seconds()
            d["ended"] += 1
    out = []
    for day, d in sorted(rows.items()):
        n = d["sessions"]
        out.append({"day": day, "sessions": int(n), "self_served": int(d["self_served"]), "to_agent": int(d["to_agent"]), "to_ai": int(d["to_ai"]), "callback": int(d["callback"]),
                    "hung_up": int(d["hung_up"]), "abandoned": int(d["abandoned"]), "containment": pct(d["self_served"], n), "avg_s": round(d["secs"] / d["ended"]) if d["ended"] else None})
    tot = sum(r["sessions"] for r in out)
    return {"columns": [col("day", "Date", "date"), col("sessions", "Calls in IVR", "int"), col("self_served", "Self-served", "int"), col("to_agent", "To a person", "int"),
                        col("to_ai", "To AI agent", "int"), col("callback", "Callback booked", "int"), col("hung_up", "Ended without help", "int"), col("abandoned", "Hung up mid-menu", "int"),
                        col("containment", "Self-service %", "pct"), col("avg_s", "Avg time in IVR (s)", "int")], "rows": out,
            "summary": {"Calls in IVR": tot, "Self-service %": pct(sum(r["self_served"] for r in out), tot), "Hung up mid-menu %": pct(sum(r["abandoned"] for r in out), tot)},
            "chart": {"type": "line", "x": "day", "series": [["to_agent", "To a person"], ["self_served", "Self-served"], ["to_ai", "To AI agent"], ["abandoned", "Hung up mid-menu"]]}}


def ivr_menu_usage(db: Session, p: dict, user: User):
    fr, to = _range(p)
    choices, drops = defaultdict(int), defaultdict(int)
    total = 0
    for sx in db.scalars(select(IvrSession).where(IvrSession.started_at.between(fr, to), IvrSession.test.is_(False))):
        total += 1
        for e in sx.path or []:
            if e.get("input") and e.get("next") and e.get("note") is None and len(str(e["input"])) == 1:
                choices[(e["node"], e["input"], e["next"])] += 1
        if sx.outcome == "abandoned":
            drops[sx.node] += 1
    rows = [{"menu": n, "key": k, "goes_to": nx, "times": c, "share": pct(c, total), "hung_up_here": drops.get(nx, 0)} for (n, k, nx), c in sorted(choices.items(), key=lambda x: -x[1])]
    rows += [{"menu": n, "key": "", "goes_to": "(caller hung up here)", "times": c, "share": pct(c, total), "hung_up_here": c} for n, c in drops.items() if not any(r["goes_to"] == n for r in rows)]
    return {"columns": [col("menu", "Menu"), col("key", "Key"), col("goes_to", "Goes to"), col("times", "Times chosen", "int"), col("share", "% of calls", "pct"), col("hung_up_here", "Hung up there", "int")],
            "rows": rows, "summary": {"Calls in IVR": total}}


def cdr(db: Session, p: dict, user: User):
    """8.4.7: call detail records, one row per call (CDR export)."""
    fr, to = _range(p)
    agents = {u.id: u.full_name for u in db.scalars(select(User))}
    rows = []
    for c in db.scalars(select(Call).where(Call.started_at.between(fr, to)).order_by(Call.started_at).limit(100000)):
        rows.append({"started": c.started_at.isoformat(timespec="seconds"), "direction": c.direction, "service": c.service_line or "", "queue": c.queue,
                     "language": c.language, "handled_by": c.handled_by, "agent": agents.get(c.agent_id, ""), "customer": c.customer_id or "",
                     "wait_s": c.wait_s, "handle_s": c.handle_s, "disposition": c.disposition or "", "csat": c.csat, "id": c.external_id or str(c.id)})
    answered = [r for r in rows if r["handled_by"] != "abandoned"]
    return {"columns": [col("started", "Started (UTC)", "datetime"), col("direction", "Direction"), col("service", "Service line"), col("queue", "Queue"),
                        col("language", "Language"), col("handled_by", "Handled by"), col("agent", "Agent"), col("customer", "Customer"),
                        col("wait_s", "Wait (s)", "int"), col("handle_s", "Talk (s)", "int"), col("disposition", "Wrap-up"), col("csat", "CSAT (1-5)", "num"),
                        col("id", "Call id")],
            "rows": rows, "summary": {"Calls": len(rows), "Answered": len(answered), "Avg handle time (s)": round(sum(r["handle_s"] for r in answered) / len(answered)) if answered else 0}}


def tickets(db: Session, p: dict, user: User):
    """8.4.7: cases (tickets) opened in the period, with their SLA."""
    fr, to = _range(p)
    names = {u.id: u.full_name for u in db.scalars(select(User))}
    now = datetime.utcnow()
    rows = []
    for c in db.scalars(select(Case).where(Case.opened_at.between(fr, to)).order_by(Case.opened_at).limit(100000)):
        done = c.resolved_at or now
        rows.append({"id": c.id, "opened": c.opened_at.isoformat(timespec="seconds"), "category": c.category, "priority": c.priority, "status": c.status,
                     "department": c.department, "assignee": names.get(c.assignee_id, ""), "due": c.due_at.isoformat(timespec="seconds"),
                     "resolved": c.resolved_at.isoformat(timespec="seconds") if c.resolved_at else "", "sla": "Met" if done <= c.due_at else "Breached"})
    met = sum(1 for r in rows if r["sla"] == "Met")
    return {"columns": [col("id", "Case"), col("opened", "Opened (UTC)", "datetime"), col("category", "Category"), col("priority", "Priority"), col("status", "Status"),
                        col("department", "Department"), col("assignee", "Assigned to"), col("due", "Due (UTC)", "datetime"),
                        col("resolved", "Resolved (UTC)", "datetime"), col("sla", "SLA")],
            "rows": rows, "summary": {"Cases": len(rows), "SLA met %": pct(met, len(rows)), "Open": sum(1 for r in rows if not r["resolved"])}}


def outside_calls(db: Session, p: dict, user: User):
    """8.4.7: outside calls with their cost (spend), refusals and emergency calls."""
    from .models import OutboundCall
    fr, to = _range(p)
    rows = [{"started": o.started_at.isoformat(timespec="seconds"), "who": o.username or "", "department": o.department or "", "number": o.number,
             "country": o.country or "", "carrier": o.carrier or "", "status": o.status, "reason": o.reason or "", "billsec": o.billsec, "cost": o.cost,
             "emergency": "Yes" if o.emergency else ""}
            for o in db.scalars(select(OutboundCall).where(OutboundCall.started_at.between(fr, to)).order_by(OutboundCall.started_at).limit(100000))]
    return {"columns": [col("started", "Started (UTC)", "datetime"), col("who", "Who"), col("department", "Department"), col("number", "Number"),
                        col("country", "Country"), col("carrier", "Carrier"), col("status", "Result"), col("reason", "Reason"), col("billsec", "Billed (s)", "int"),
                        col("cost", "Cost", "money"), col("emergency", "Emergency")],
            "rows": rows, "summary": {"Calls": sum(1 for r in rows if r["status"] != "refused"), "Refused": sum(1 for r in rows if r["status"] == "refused"),
                                      "Spend": round(sum(r["cost"] for r in rows), 2), "Emergency calls": sum(1 for r in rows if r["emergency"])}}


MGMT = {"manager", "supervisor", "admin"}
REPORTS: dict[str, Report] = {r.id: r for r in [
    Report("cdr", "Call detail records (CDR)", "Contact center", "Every call in the period: direction, service line, queue, agent, wait, talk time, wrap-up.", MGMT, cdr),
    Report("tickets", "Cases (tickets) and SLA", "Contact center", "Every case opened in the period, with its due time and whether the SLA was met.", MGMT | {"compliance"}, tickets),
    Report("outside_calls", "Outside calls and spend", "Contact center", "Outside calls with carrier, billed time and cost; refused and emergency calls.", {"manager", "admin"}, outside_calls),
    Report("cc_daily", "Daily calls and handling", "Contact center", "Calls per day: who handled them, AI containment, waiting, handle time, satisfaction.", MGMT, cc_daily),
    Report("cc_queues", "Queues and service level", "Contact center", "Each queue: calls offered, answered, abandoned, service level against its target, waits and handle time.", MGMT, cc_queues),
    Report("cc_hourly", "Calls by hour of day", "Contact center", "When customers call: calls, abandons, service level and waits for each hour of the day.", MGMT, cc_hourly),
    Report("cc_agents", "Agent performance", "Contact center", "Calls, handle time, first-time resolution and satisfaction per agent.", {"manager", "supervisor"}, cc_agents),
    Report("cc_language", "Calls by language", "Contact center", "Volume, AI share, waiting and abandonment per language.", MGMT, cc_language),
    Report("cc_intents", "Why customers call", "Contact center", "Call reasons, first-time resolution and how many the AI handled alone.", MGMT, cc_intents),
    Report("cc_ai_review", "AI calls waiting for review", "Contact center", "AI-handled calls a supervisor hasn't reviewed yet.", {"supervisor", "manager"}, cc_ai_review),
    Report("ivr_performance", "IVR performance", "Contact center", "Calls through the IVR each day: self-served, sent to people or the AI agent, callbacks, hang-ups.", MGMT, ivr_performance),
    Report("ivr_menu_usage", "IVR menu choices", "Contact center", "Which keys callers press in each menu, and where they hang up.", MGMT, ivr_menu_usage),
    Report("cases_sla", "Case SLA compliance", "Cases", "How many cases were resolved within their SLA, by type and priority.", {"manager", "supervisor", "compliance"}, cases_sla),
    Report("cases_backlog", "Open case backlog by age", "Cases", "Open cases per department and priority, grouped by age.", {"manager", "supervisor", "compliance"}, cases_backlog, []),
    Report("kyc_disabled", "KYC disabled and restricted accounts", "KYC & compliance", "Customers who can't send money because of KYC or compliance, with reason, age and next action.",
           {"manager", "supervisor", "compliance"}, kyc_disabled, ["status", "reason", "min_days"]),
    Report("kyc_expiring", "ID documents expiring soon", "KYC & compliance", "Active customers whose ID expires soon, for reminders before their account is blocked.",
           {"manager", "supervisor", "compliance"}, kyc_expiring, ["days"]),
    Report("kyc_pending", "KYC verifications waiting", "KYC & compliance", "New verifications and periodic reviews in the queue, oldest first.", {"manager", "compliance"}, kyc_pending, []),
    Report("kyc_summary", "KYC status by country", "KYC & compliance", "Verification status of customers per sending country.", {"manager", "compliance"}, kyc_summary, []),
    Report("risk_high", "High and critical risk customers", "KYC & compliance", "Restricted to Compliance.", {"compliance"}, risk_high, []),
    Report("tx_status", "Transfer status overview", "Transfers", "Transfers by Fastpay Connect status and value.", {"manager", "supervisor", "compliance"}, tx_status),
    Report("tx_stuck", "Transfers not final", "Transfers", "Transfers still not final after a number of hours.", {"manager", "supervisor", "compliance"}, tx_stuck, ["hours"]),
    Report("tx_corridor", "Corridors and payout channels", "Transfers", "Volume, value and paid rate per sending country and payout channel.", {"manager", "compliance"}, tx_corridor),
    Report("audit", "Audit log", "Administration", "Who did what, and when.", {"admin", "compliance"}, audit_report),
]}


def to_csv(result: dict) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    cols = result["columns"]
    w.writerow([c["label"] for c in cols])
    for r in result["rows"]:
        vals = []
        for c in cols:
            v = r.get(c["key"])
            s = "" if v is None else str(v)
            if s[:1] in ("=", "+", "-", "@") and c["type"] == "text":
                s = "'" + s  # stop spreadsheet formula injection
            vals.append(s)
        w.writerow(vals)
    return buf.getvalue()
