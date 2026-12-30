"""Adverse media screening (Phase 4).

Findings come from two places:
  * a compliance officer records one by hand (an article, court record or regulator notice they found), or
  * a news-screening provider, called through a vendor-neutral contract (settings "adverse_media"):
      POST <api_url>  Authorization: Bearer $CC_ADVERSE_MEDIA_API_KEY
      {"name": ..., "aliases": [], "birth_date": "YYYY-MM-DD"|null, "nationality": "ET"|null, "country": "US", "categories": [...]}
    -> {"results": [{"id", "subject_name", "headline", "url", "publisher", "published_on", "category", "summary"}]}
    Providers differ: a few lines in the FastPay adapter (or the provider's own webhook tooling) map their format to this one.

Nothing is decided automatically: every finding is reviewed like a sanctions match. Clearing needs a reason, confirming needs
two different compliance officers, and a cleared article is never raised again for that customer.
"""
from __future__ import annotations

import os
from datetime import date, datetime, timedelta

import httpx
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from . import settings_store
from .models import AdverseMediaFinding, Customer
from .screening import name_score, normalize
from . import secrets_service as _sv

CATEGORIES = {"financial_crime": "Money laundering / financial crime", "fraud": "Fraud or scams", "terrorism": "Terrorism or its financing",
              "sanctions_evasion": "Sanctions evasion", "corruption": "Bribery or corruption", "organised_crime": "Organised crime / trafficking",
              "tax": "Tax crime", "regulatory": "Regulatory action", "other": "Other"}
HIGH = {"financial_crime", "fraud", "terrorism", "sanctions_evasion", "corruption", "organised_crime"}
OPEN = ("pending_review", "confirm_pending")


def cfg(db: Session) -> dict:
    return settings_store.get(db, "adverse_media")


def severity(category: str) -> str:
    return "high" if category in HIGH else "medium"


def refresh_status(db: Session, c: Customer) -> None:
    fs = list(db.scalars(select(AdverseMediaFinding).where(AdverseMediaFinding.customer_id == c.id)))
    if any(f.status == "confirmed" for f in fs):
        c.adverse_media_status = "confirmed_match"
    elif any(f.status in OPEN for f in fs):
        c.adverse_media_status = "potential_match"
    elif fs or c.adverse_media_checked_at:
        c.adverse_media_status = "clear"
    else:
        c.adverse_media_status = "not_screened"


def add_finding(db: Session, c: Customer, *, headline: str, url: str = "", publisher: str = "", published_on: date | None = None, category: str = "other",
                summary: str = "", subject_name: str = "", source: str = "manual", ref: str = "", created_by: str = "system") -> AdverseMediaFinding | None:
    """Returns None when the same article was already recorded for this customer (including one cleared before)."""
    if category not in CATEGORIES:
        raise ValueError("Unknown category")
    if not headline.strip():
        raise ValueError("Give the headline or title")
    ref = (ref or url or headline).strip()[:300]
    if db.scalar(select(AdverseMediaFinding.id).where(AdverseMediaFinding.customer_id == c.id, AdverseMediaFinding.ref == ref)):
        return None
    score = name_score(normalize(c.full_name), normalize(subject_name)) if subject_name else None
    f = AdverseMediaFinding(customer_id=c.id, source=source, ref=ref, headline=headline.strip()[:300], url=url.strip()[:500] or None, publisher=publisher.strip()[:120] or None,
                            published_on=published_on, category=category, severity=severity(category), summary=summary.strip()[:4000] or None,
                            subject_name=subject_name.strip()[:160] or None, name_score=round(score, 1) if score is not None else None, created_by=created_by)
    db.add(f)
    db.flush()
    refresh_status(db, c)
    return f


def search_provider(db: Session, c: Customer, client: httpx.Client | None = None) -> dict:
    """Ask the configured provider about one customer. Keeps only results whose subject's name matches the customer's."""
    conf = cfg(db)
    if conf["provider"] == "none" or not conf["api_url"]:
        return {"provider": "none", "new": 0, "note": "No adverse media provider connected: record findings by hand."}
    key = _sv.secret("screening/adverse-media-api-key", "adverse_media")
    body = {"name": c.full_name, "aliases": [], "birth_date": c.date_of_birth.isoformat() if c.date_of_birth else None,
            "nationality": c.nationality, "country": c.country, "categories": conf["categories"]}
    own = client is None
    client = client or httpx.Client(timeout=float(conf["timeout_seconds"]))
    try:
        r = client.post(conf["api_url"], json=body, headers={"Authorization": f"Bearer {key}"} if key else {})
        r.raise_for_status()
        results = r.json().get("results", [])
    except (httpx.HTTPError, ValueError) as e:
        raise RuntimeError(f"Adverse media provider error: {type(e).__name__}")
    finally:
        if own:
            client.close()
    new, skipped = 0, 0
    for x in results:
        subj = str(x.get("subject_name") or "")
        if subj and name_score(normalize(c.full_name), normalize(subj)) < float(conf["min_name_score"]):
            skipped += 1
            continue
        try:
            pub = date.fromisoformat(str(x["published_on"])[:10]) if x.get("published_on") else None
        except ValueError:
            pub = None
        cat = x.get("category") if x.get("category") in CATEGORIES else "other"
        f = add_finding(db, c, headline=str(x.get("headline") or "")[:300] or "(no headline)", url=str(x.get("url") or ""), publisher=str(x.get("publisher") or ""),
                        published_on=pub, category=cat, summary=str(x.get("summary") or ""), subject_name=subj, source=conf["provider"],
                        ref=str(x.get("id") or x.get("url") or ""), created_by="provider")
        new += f is not None
    c.adverse_media_checked_at = datetime.utcnow()
    refresh_status(db, c)
    return {"provider": conf["provider"], "results": len(results), "new": new, "name_mismatch_skipped": skipped}


def screen_due(db: Session, now: datetime | None = None, limit: int = 2000) -> dict:
    """Daily job: customers never checked, checked more than rescreen_days ago, or High/Critical risk weekly."""
    conf = cfg(db)
    if conf["provider"] == "none" or not conf["api_url"]:
        return {"provider": "none", "checked": 0}
    now = now or datetime.utcnow()
    due = select(Customer).where(or_(Customer.adverse_media_checked_at.is_(None),
                                     Customer.adverse_media_checked_at < now - timedelta(days=int(conf["rescreen_days"])),
                                     (Customer.risk_level.in_(["High", "Critical"])) & (Customer.adverse_media_checked_at < now - timedelta(days=7))),
                                 Customer.account_status != "closed").limit(limit)
    checked = new = errors = 0
    with httpx.Client(timeout=float(conf["timeout_seconds"])) as client:
        for c in db.scalars(due):
            try:
                out = search_provider(db, c, client)
                checked += 1
                new += out["new"]
            except RuntimeError:
                errors += 1
    return {"provider": conf["provider"], "checked": checked, "new_findings": new, "errors": errors}


def review(db: Session, f: AdverseMediaFinding, decision: str, user: str, note: str) -> AdverseMediaFinding:
    """Same four-eyes rule as sanctions matches. A confirmed finding opens an Enhanced Due Diligence case."""
    from .sla import create_case
    if f.status in ("false_positive", "confirmed"):
        raise ValueError("This finding has already been decided")
    if not note.strip():
        raise ValueError("Write the reason (kept as evidence)")
    now = datetime.utcnow()
    if decision == "false_positive":
        f.status, f.reviewed_by, f.reviewed_at, f.review_note = "false_positive", user, now, note
    elif decision == "confirm":
        if f.status == "pending_review":
            f.status, f.reviewed_by, f.reviewed_at, f.review_note = "confirm_pending", user, now, note
        elif f.status == "confirm_pending":
            if f.reviewed_by == user:
                raise PermissionError("A second compliance officer must confirm this finding")
            f.status, f.second_reviewer = "confirmed", user
            f.review_note = (f.review_note or "") + f"\nConfirmed by {user}: {note}"
            case = create_case(db, "Enhanced Due Diligence", customer_id=f.customer_id, created_by=user,
                               description=f"Adverse media confirmed: {f.headline} ({CATEGORIES[f.category]}). {f.url or ''}".strip())
            f.case_id = case.id
    else:
        raise ValueError("decision must be false_positive or confirm")
    refresh_status(db, db.get(Customer, f.customer_id))
    return f


def as_dict(f: AdverseMediaFinding) -> dict:
    return {"id": f.id, "customer_id": f.customer_id, "source": f.source, "headline": f.headline, "url": f.url, "publisher": f.publisher,
            "published_on": f.published_on.isoformat() if f.published_on else None, "category": f.category, "category_label": CATEGORIES.get(f.category, f.category),
            "severity": f.severity, "summary": f.summary, "subject_name": f.subject_name, "name_score": f.name_score, "status": f.status,
            "created_by": f.created_by, "created_at": f.created_at.isoformat(timespec="minutes"), "reviewed_by": f.reviewed_by, "review_note": f.review_note,
            "second_reviewer": f.second_reviewer, "case_id": f.case_id}
