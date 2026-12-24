"""AML transaction monitoring (Phase 4) and fraud detection (Phase 5).

Rules are transparent and configurable per sending country (settings 'aml' and 'fraud'). Statistical
checks use robust z-scores (median/MAD) on each customer's own history. Every alert carries its evidence;
people decide the outcome. Re-running is safe: alerts are de-duplicated by a key.
"""
from __future__ import annotations

import secrets
import statistics
from collections import defaultdict
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import settings_store
from .models import Alert, Customer, TransferSnapshot
from .sla import create_case, open_case_exists

SEV_SCORE = {"low": 30, "medium": 55, "high": 75, "critical": 90}


def _alert(db: Session, kind: str, rule: str, key: str, customer_id: str | None, refs: list[str], severity: str, summary: str, evidence: dict,
           created: list, actor: str = "system"):
    dk = f"{kind}:{rule}:{key}"
    if db.scalar(select(Alert.id).where(Alert.dedupe_key == dk)):
        return
    a = Alert(id=f"{kind.upper()}-{secrets.token_hex(3).upper()}", kind=kind, rule=rule, customer_id=customer_id, transfer_refs=refs[:50],
              score=SEV_SCORE[severity], severity=severity, summary=summary[:300], evidence=evidence, dedupe_key=dk)
    db.add(a)
    db.flush()
    if severity in ("high", "critical"):
        cat = "AML alerts" if kind == "aml" else "Fraud investigations"
        case = (open_case_exists(db, cat, customer_id) if customer_id else None) or create_case(db, cat, customer_id=customer_id, created_by=actor,
                                                                                               description=f"{a.id}: {summary}", transfer_ref=refs[0] if refs else None)
        a.case_id = case.id
    created.append(a)
    if severity in ("high", "critical"):
        from . import mailer
        mailer.alert(db, f"{'AML' if kind == 'aml' else 'Fraud'} alert {a.id}: {rule}", severity, summary, "/compliance", ref=f"alert:{a.id}")


def _by_customer(db: Session, since: datetime):
    rows = db.scalars(select(TransferSnapshot).where(TransferSnapshot.created_at >= since).order_by(TransferSnapshot.created_at)).all()
    g = defaultdict(list)
    for t in rows:
        g[t.customer_id].append(t)
    return rows, g


def run_aml(db: Session, days: int = 60, now: datetime | None = None) -> list[Alert]:
    now = now or datetime.utcnow()
    base = settings_store.get(db, "aml")
    rows, by_cust = _by_customer(db, now - timedelta(days=days))
    customers = {c.id: c for c in db.scalars(select(Customer).where(Customer.id.in_(list(by_cust))))}
    created: list[Alert] = []
    for cid, ts in by_cust.items():
        c = customers.get(cid)
        if not c:
            continue
        seen_benef: set[str] = set()
        for t in db.scalars(select(TransferSnapshot.beneficiary_ref).where(TransferSnapshot.customer_id == cid, TransferSnapshot.created_at < now - timedelta(days=days))):
            seen_benef.add(t)
        for t in ts:
            cfg = settings_store.for_country(base, t.origin_country)
            if t.amount_usd >= cfg["large_single_usd"]:
                _alert(db, "aml", "large_single", t.ref, cid, [t.ref], "medium", f"Single transfer of {t.amount_usd:,.2f} USD (threshold {cfg['large_single_usd']:,} USD for {t.origin_country}).",
                       {"amount_usd": t.amount_usd, "threshold_usd": cfg["large_single_usd"], "country": t.origin_country}, created)
            if t.origin_country in cfg["high_risk_countries"]:
                _alert(db, "aml", "high_risk_country", t.ref, cid, [t.ref], "medium", f"Transfer from a country on the high-risk list ({t.origin_country}).", {"country": t.origin_country}, created)
            if t.beneficiary_ref and t.beneficiary_ref not in seen_benef and t.amount_usd >= cfg["new_beneficiary_large_usd"]:
                _alert(db, "aml", "new_beneficiary_large", t.ref, cid, [t.ref], "medium", f"First transfer to a new beneficiary was {t.amount_usd:,.2f} USD.",
                       {"amount_usd": t.amount_usd, "beneficiary": t.beneficiary_ref[-4:].rjust(len(t.beneficiary_ref), "*"), "threshold_usd": cfg["new_beneficiary_large_usd"]}, created)
            if t.beneficiary_ref:
                seen_benef.add(t.beneficiary_ref)
        # structuring: several transfers just under the reporting threshold within a short window
        cfg = settings_store.for_country(base, ts[0].origin_country)
        lo, hi = cfg["structuring_threshold_usd"] * (1 - cfg["structuring_band_pct"] / 100), cfg["structuring_threshold_usd"]
        near = [t for t in ts if lo <= t.amount_usd < hi]
        for i, t in enumerate(near):
            win = [u for u in near[i:] if u.created_at - t.created_at <= timedelta(hours=cfg["structuring_window_hours"])]
            if len(win) >= cfg["structuring_min_count"]:
                total = sum(u.amount_usd for u in win)
                _alert(db, "aml", "structuring", f"{cid}:{t.ref}", cid, [u.ref for u in win], "high",
                       f"{len(win)} transfers just under {hi:,.0f} USD within {cfg['structuring_window_hours']} h (total {total:,.2f} USD).",
                       {"count": len(win), "total_usd": round(total, 2), "band_usd": [round(lo, 2), hi], "window_hours": cfg["structuring_window_hours"]}, created)
                break
        # velocity against what the customer said they would send
        recent = [t for t in ts if t.created_at >= now - timedelta(days=cfg["velocity_days"])]
        total = sum(t.amount_usd for t in recent)
        expected = (c.expected_monthly_usd or 0) * cfg["velocity_days"] / 30
        limit = max(cfg["velocity_min_usd"], cfg["velocity_multiple_of_expected"] * expected)
        if recent and total > limit:
            _alert(db, "aml", "velocity", f"{cid}:{now.isocalendar()[0]}-{now.isocalendar()[1]}", cid, [t.ref for t in recent], "medium",
                   f"Sent {total:,.2f} USD in {cfg['velocity_days']} days; expected about {expected:,.0f} USD.",
                   {"total_usd": round(total, 2), "expected_usd": round(expected, 2), "limit_usd": round(limit, 2), "transfers": len(recent)}, created)
    # many different senders paying one beneficiary (possible money mule or collection account)
    win = now - timedelta(days=base["many_senders_days"])
    senders = defaultdict(set)
    refs = defaultdict(list)
    for t in rows:
        if t.beneficiary_ref and t.created_at >= win:
            senders[t.beneficiary_ref].add(t.customer_id)
            refs[t.beneficiary_ref].append(t.ref)
    for b, cs in senders.items():
        if len(cs) >= base["many_senders_min"]:
            _alert(db, "aml", "many_senders_one_beneficiary", f"{b}:{now:%Y-%m}", None, refs[b], "high",
                   f"{len(cs)} different customers sent money to the same beneficiary account in {base['many_senders_days']} days.",
                   {"beneficiary": "*" * (len(b) - 4) + b[-4:], "senders": sorted(cs), "transfers": len(refs[b])}, created)
    return created


def robust_z(x: float, history: list[float]) -> float:
    med = statistics.median(history)
    mad = statistics.median([abs(h - med) for h in history]) or 1.0
    return 0.6745 * (x - med) / mad


def run_fraud(db: Session, days: int = 60, now: datetime | None = None) -> list[Alert]:
    now = now or datetime.utcnow()
    cfg = settings_store.get(db, "fraud")
    rows, by_cust = _by_customer(db, now - timedelta(days=days))
    created: list[Alert] = []
    # 1. one device used by several customers
    dev = defaultdict(set)
    dev_refs = defaultdict(list)
    for t in rows:
        if t.device_id:
            dev[t.device_id].add(t.customer_id)
            dev_refs[t.device_id].append(t.ref)
    for d, cs in dev.items():
        if len(cs) >= cfg["shared_device_min_customers"]:
            _alert(db, "fraud", "shared_device", d, None, dev_refs[d], "critical" if len(cs) >= 5 else "high",
                   f"One device was used by {len(cs)} different customer accounts.", {"device": d, "customers": sorted(cs)}, created)
    for cid, ts in by_cust.items():
        # 2. amount far outside the customer's own pattern
        amounts = [t.amount_usd for t in ts]
        for i, t in enumerate(ts):
            hist = amounts[:i]
            if len(hist) >= cfg["anomaly_min_history"] and t.amount_usd >= 500:
                z = robust_z(t.amount_usd, hist)
                if z >= cfg["anomaly_z"]:
                    _alert(db, "fraud", "amount_anomaly", t.ref, cid, [t.ref], "high" if z >= 2 * cfg["anomaly_z"] else "medium",
                           f"{t.amount_usd:,.2f} USD is far above this customer's usual transfers (typical {statistics.median(hist):,.2f} USD).",
                           {"amount_usd": t.amount_usd, "median_usd": round(statistics.median(hist), 2), "robust_z": round(z, 1), "history": len(hist)}, created)
        # 3. many new beneficiaries in a short time
        firsts = {}
        for t in ts:
            if t.beneficiary_ref and t.beneficiary_ref not in firsts:
                firsts[t.beneficiary_ref] = t
        fl = sorted(firsts.values(), key=lambda t: t.created_at)
        for i, t in enumerate(fl):
            w = [u for u in fl[i:] if u.created_at - t.created_at <= timedelta(hours=cfg["rapid_beneficiaries_hours"])]
            if len(w) >= cfg["rapid_beneficiaries_count"]:
                _alert(db, "fraud", "rapid_new_beneficiaries", f"{cid}:{t.ref}", cid, [u.ref for u in w], "high",
                       f"{len(w)} new beneficiaries added within {cfg['rapid_beneficiaries_hours']} hours.", {"count": len(w)}, created)
                break
        # 4. unusual share of reversed or cancelled transfers
        if len(ts) >= cfg["reversal_min_transfers"]:
            bad = [t for t in ts if t.status in ("REVERSED", "CANCELLED")]
            rate = 100 * len(bad) / len(ts)
            if rate >= cfg["reversal_rate_pct"]:
                _alert(db, "fraud", "reversal_pattern", f"{cid}:{now:%Y-%m}", cid, [t.ref for t in bad], "medium",
                       f"{len(bad)} of {len(ts)} transfers were reversed or cancelled ({rate:.0f}%).", {"rate_pct": round(rate, 1), "transfers": len(ts)}, created)
    return created


def network(db: Session, customer_id: str, days: int = 180) -> dict:
    """Customers linked to this one through shared devices, IP addresses or beneficiaries (two hops)."""
    since = datetime.utcnow() - timedelta(days=days)
    rows = db.scalars(select(TransferSnapshot).where(TransferSnapshot.created_at >= since)).all()
    links = defaultdict(set)  # node -> customers
    cust_nodes = defaultdict(set)
    for t in rows:
        for kind, v in (("device", t.device_id), ("ip", t.ip_address), ("beneficiary", t.beneficiary_ref)):
            if v:
                n = f"{kind}:{v}"
                links[n].add(t.customer_id)
                cust_nodes[t.customer_id].add(n)
    frontier, seen_c = {customer_id}, {customer_id}
    edges, nodes = set(), set()
    for _ in range(2):
        nxt = set()
        for c in frontier:
            for n in cust_nodes.get(c, ()):
                if len(links[n]) < 2:
                    continue  # only shared things are interesting
                nodes.add(n)
                for c2 in links[n]:
                    edges.add((c2, n))
                    if c2 not in seen_c:
                        seen_c.add(c2)
                        nxt.add(c2)
        frontier = nxt
    mask = lambda n: n.split(":", 1)[0] + ":" + ("*" * max(0, len(n.split(':', 1)[1]) - 4) + n.split(':', 1)[1][-4:] if not n.startswith("device") else n.split(":", 1)[1])  # noqa: E731
    return {"customer": customer_id, "customers": sorted(seen_c), "shared": [{"id": n, "label": mask(n), "kind": n.split(":")[0], "customers": sorted(links[n])} for n in sorted(nodes)],
            "edges": [{"customer": c, "node": n} for c, n in sorted(edges)]}
