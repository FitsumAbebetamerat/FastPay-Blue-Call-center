"""Explainable customer risk scoring (Phase 3).

Points-based and fully configurable (settings 'risk'). Each assessment stores every factor with its points
and evidence. The score sets the risk level and the next review date; it never rejects a customer or files
a report on its own (spec 4.2). Compliance can override the level with a reason.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import settings_store
from .models import Alert, Customer, RiskAssessment, TransferSnapshot


def level_for(score: float, levels: dict) -> str:
    out = "Low"
    for name, floor in sorted(levels.items(), key=lambda x: x[1]):
        if score >= floor:
            out = name
    return out


def assess(db: Session, c: Customer, trigger: str = "scheduled", now: datetime | None = None) -> RiskAssessment:
    cfg = settings_store.get(db, "risk")
    P = cfg["points"]
    now = now or datetime.utcnow()
    f = []

    def add(name, pts, evidence):
        if pts:
            f.append({"factor": name, "points": pts, "evidence": evidence})

    add("Sanctions screening", {"potential_match": P["sanctions_potential"], "confirmed_match": P["sanctions_confirmed"]}.get(c.sanctions_status, 0), f"Status: {c.sanctions_status.replace('_', ' ')}")
    add("PEP screening", {"potential_match": P["pep_potential"], "confirmed_match": P["pep_confirmed"]}.get(c.pep_status, 0), f"Status: {c.pep_status.replace('_', ' ')}")
    add("Adverse media", {"potential_match": P.get("adverse_potential", 10), "confirmed_match": P.get("adverse_confirmed", 30)}.get(c.adverse_media_status or "", 0),
        f"Status: {(c.adverse_media_status or 'not_screened').replace('_', ' ')}")
    for label, code in (("Nationality", c.nationality), ("Sending country", c.country)):
        if code in cfg["high_risk_countries"]:
            add(f"{label} risk", P["country_high"], f"{code} is on the high-risk country list")
            break
        if code in cfg["medium_risk_countries"]:
            add(f"{label} risk", P["country_medium"], f"{code} is on the medium-risk country list")
            break
    if (c.occupation or "").lower() in [o.lower() for o in cfg["high_risk_occupations"]]:
        add("Occupation", P["occupation_high"], f"{c.occupation} is a higher-risk occupation")
    add("KYC status", {"expired": P["kyc_expired"], "pending": P["kyc_pending"], "review_due": P["kyc_pending"], "rejected": P["kyc_rejected"]}.get(c.kyc_status, 0), f"KYC is {c.kyc_status.replace('_', ' ')}")
    sent = db.scalar(select(func.coalesce(func.sum(TransferSnapshot.amount_usd), 0)).where(TransferSnapshot.customer_id == c.id, TransferSnapshot.created_at >= now - timedelta(days=30))) or 0
    if c.expected_monthly_usd:
        ratio = sent / c.expected_monthly_usd
        if ratio >= 3:
            add("Activity vs expected", P["volume_far_over_expected"], f"Sent {sent:,.0f} USD in 30 days, {ratio:.1f}× the expected {c.expected_monthly_usd:,.0f} USD")
        elif ratio >= 1.5:
            add("Activity vs expected", P["volume_over_expected"], f"Sent {sent:,.0f} USD in 30 days, {ratio:.1f}× the expected {c.expected_monthly_usd:,.0f} USD")
    n_alerts = db.scalar(select(func.count()).select_from(Alert).where(Alert.customer_id == c.id, Alert.status.in_(["open", "investigating", "escalated"]))) or 0
    add("Open alerts", min(P["open_alert_cap"], n_alerts * P["open_alert"]), f"{n_alerts} open AML/fraud alert(s)")
    if c.created_at and (now - c.created_at).days < 90:
        add("New customer", P["new_customer"], f"Customer for {(now - c.created_at).days} days")
    score = float(min(100, sum(x["points"] for x in f)))
    level = level_for(score, cfg["levels"])
    prev = db.scalar(select(RiskAssessment).where(RiskAssessment.customer_id == c.id).order_by(RiskAssessment.created_at.desc()).limit(1))
    ra = RiskAssessment(customer_id=c.id, score=score, level=level, factors=f, model_version=cfg["model_version"], trigger=trigger, created_at=now)
    if prev and prev.override_level:  # a person's override stays until they remove it
        ra.override_level, ra.override_by, ra.override_reason = prev.override_level, prev.override_by, prev.override_reason
    db.add(ra)
    effective = ra.override_level or level
    c.risk_score, c.risk_level, c.risk_assessed_at = score, effective, now
    if c.kyc_status == "verified":
        c.next_review_due = date.today() + timedelta(days=cfg["review_days"][effective])
    return ra


def override(db: Session, c: Customer, level: str, reason: str, user: str) -> RiskAssessment:
    if level not in ("Low", "Medium", "High", "Critical"):
        raise ValueError("Unknown level")
    if len(reason.strip()) < 10:
        raise ValueError("Give a reason (at least 10 characters)")
    ra = db.scalar(select(RiskAssessment).where(RiskAssessment.customer_id == c.id).order_by(RiskAssessment.created_at.desc()).limit(1)) or assess(db, c, "override")
    ra.override_level, ra.override_by, ra.override_reason = level, user, reason
    c.risk_level = level
    return ra
