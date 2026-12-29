"""Outbound calling policy, rates and spend control (8.4.7).

Every outside call an agent places is decided here, in real time, by the phone system asking the platform (AGI
fastpay-outbound) before it dials. The decision, in this order:

  1. the number in E.164 (home country rules for short numbers, 00 prefixes)
  2. the tenant's destinations (Phone system > Outbound dialing; or "all countries") and blocked prefixes (never dialled)
  3. allow / block rules for the caller's role, department, queues and the person themselves (Admin & API setup >
     Calling policy). Block always wins; a scope with an allow list only lets those prefixes through
  4. limits: longest call, calls at once and daily / monthly spend, each for the whole tenant, a department, a role,
     a person or a destination country. Spend = finished calls' cost + the running cost of calls still live
  5. the rate (per minute, by longest prefix; tenant currency) and therefore the longest this call may last before a budget
     runs out; the dialplan passes it to Dial(L()) so the call is cut on time, with a one-minute warning
  6. the carriers for that destination, in failover order, with the number in each carrier's format and its caller ID

Emergency numbers never come here: the dialplan sends them straight to the emergency route (app/emergency.py) before any of
this, so no rule, budget, limit or platform outage can stop them.

If the platform can't be reached the phone system refuses the call (fails closed); only emergency calls go through.
Supervisors, managers and administrators get a notice (and an email if alerts are on) when a budget reaches its warning level
and when it is used up; the spend watchdog (job "spend", every 15 s) cuts live calls that would overrun a budget.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import dialing, settings_store
from .models import Notice, OutboundCall, User

SCOPES = ("tenant", "role", "department", "queue", "user", "country")
LIMIT_FIELDS = ("max_call_minutes", "max_concurrent", "daily_budget", "monthly_budget")
PREFIX_RE = re.compile(r"^\+[0-9]{1,15}$")
ROLES = ("agent", "supervisor", "manager", "compliance", "admin", "office")


class Refused(ValueError):
    pass


# ------------------------------------------------------------------ settings
def policy(db: Session) -> dict:
    return settings_store.get(db, "dial_policy")


def rates(db: Session) -> dict:
    return settings_store.get(db, "rates")


def _prefixes(v, where: str) -> list[str]:
    out = []
    for p in v or []:
        p = str(p).replace(" ", "")
        p = p if p.startswith("+") else "+" + p
        if not PREFIX_RE.match(p):
            raise ValueError(f"{where}: {p!r} isn't a prefix such as +251 or +2519")
        out.append(p)
    return sorted(set(out))


def validate_policy(v: dict) -> dict:
    rules = {}
    for scope in ("role", "department", "queue", "user"):
        rs = {}
        for name, r in ((v.get("rules") or {}).get(scope) or {}).items():
            name = str(name).strip()[:80]
            if not name:
                continue
            if scope == "role" and name not in ROLES:
                raise ValueError(f"Unknown role {name!r}")
            rs[name] = {"allow": _prefixes(r.get("allow"), f"{scope} {name} allow"), "block": _prefixes(r.get("block"), f"{scope} {name} block")}
        rules[scope] = rs
    limits = []
    for i, lim in enumerate(v.get("limits") or []):
        scope = lim.get("scope")
        if scope not in SCOPES:
            raise ValueError(f"Limit {i + 1}: scope must be one of {', '.join(SCOPES)}")
        target = "*" if scope == "tenant" else str(lim.get("target") or "").strip()[:80]
        if scope == "country":
            target = target.upper()
            if target not in dialing.COUNTRIES:
                raise ValueError(f"Limit {i + 1}: country must be a two-letter code such as ET")
        if not target:
            raise ValueError(f"Limit {i + 1}: say who or what it is for")
        row = {"scope": scope, "target": target}
        for f in LIMIT_FIELDS:
            try:
                x = float(lim.get(f) or 0)
            except (TypeError, ValueError):
                raise ValueError(f"Limit {i + 1}: {f} must be a number")
            if x < 0 or x > 10_000_000:
                raise ValueError(f"Limit {i + 1}: {f} out of range")
            row[f] = int(x) if f in ("max_call_minutes", "max_concurrent") else round(x, 2)
        limits.append(row)
    pct = int(v.get("alert_pct", 80))
    if not 10 <= pct <= 99:
        raise ValueError("Warning level: between 10 and 99 percent of a budget")
    return {"rules": rules, "limits": limits, "alert_pct": pct, "email_alerts": bool(v.get("email_alerts", True))}


def validate_rates(v: dict) -> dict:
    out = []
    for r in v.get("list") or []:
        p = _prefixes([r.get("prefix")], "Rate")[0]
        try:
            pm = round(float(r.get("per_min")), 5)
        except (TypeError, ValueError):
            raise ValueError(f"Rate for {p}: a price per minute such as 0.08")
        if not 0 <= pm <= 100:
            raise ValueError(f"Rate for {p}: 0 to 100 per minute")
        out.append({"prefix": p, "per_min": pm, "name": str(r.get("name") or "")[:60]})
    try:
        d = round(float(v.get("default_per_min", 0)), 5)
        inc = int(v.get("increment_s", 1))
    except (TypeError, ValueError):
        raise ValueError("Default rate and billing increment must be numbers")
    if not 0 <= d <= 100 or inc not in (1, 6, 30, 60):
        raise ValueError("Default rate 0-100 per minute; billing increment 1, 6, 30 or 60 seconds")
    return {"default_per_min": d, "increment_s": inc, "list": sorted(out, key=lambda r: r["prefix"])}


def rate_for(r: dict, number: str) -> float:
    best = max((x for x in r.get("list") or [] if number.startswith(x["prefix"])), key=lambda x: len(x["prefix"]), default=None)
    return float(best["per_min"] if best else r.get("default_per_min") or 0)


def cost_of(seconds: int, per_min: float, increment: int) -> float:
    if seconds <= 0 or per_min <= 0:
        return 0.0
    billed = -(-seconds // increment) * increment
    return round(billed * per_min / 60, 4)


# ------------------------------------------------------------------ who is calling
@dataclass
class Caller:
    username: str
    role: str
    department: str
    queues: list[str] = field(default_factory=list)


def caller_for_ext(db: Session, ext: str) -> tuple[User | None, Caller | None]:
    from .phone import extension, has_phone, queues_for_db
    for u in db.scalars(select(User).where(User.active.is_(True))):
        if has_phone(u) and extension(db, u) == ext:
            try:
                qs = queues_for_db(db, u)
            except Exception:  # noqa: BLE001 - queue membership is a nice-to-have for rules; never block a decision on it
                qs = []
            return u, Caller(u.username, u.role, (u.team or "").strip(), qs)
    return None, None


def applies(lim: dict, c: Caller, country: str | None) -> bool:
    s, t = lim["scope"], lim["target"]
    return (s == "tenant" or (s == "role" and t == c.role) or (s == "department" and t.lower() == c.department.lower())
            or (s == "user" and t == c.username) or (s == "queue" and t in c.queues) or (s == "country" and t == country))


def _rule_check(pol: dict, c: Caller, number: str) -> None:
    rules = pol.get("rules") or {}
    scopes = [("role", c.role), ("department", c.department), ("user", c.username)] + [("queue", q) for q in c.queues]
    allow_sets = []
    for scope, name in scopes:
        r = (rules.get(scope) or {}).get(name)
        if not r:
            continue
        hit = next((p for p in r.get("block") or [] if number.startswith(p)), None)
        if hit:
            raise Refused(f"{hit} numbers are blocked for {scope} {name}.")
        if r.get("allow"):
            allow_sets.append((scope, name, r["allow"]))
    queue_allows = [a for a in allow_sets if a[0] == "queue"]
    for scope, name, allow in [a for a in allow_sets if a[0] != "queue"]:
        if not any(number.startswith(p) for p in allow):
            raise Refused(f"Only {', '.join(allow)} numbers are allowed for {scope} {name}.")
    if queue_allows and not any(number.startswith(p) for _, _, allow in queue_allows for p in allow):
        raise Refused("None of your queues allows calls to this destination.")


def _period_start(kind: str, zone: ZoneInfo, now: datetime) -> datetime:
    local = now.replace(tzinfo=ZoneInfo("UTC")).astimezone(zone)
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    if kind == "month":
        start = start.replace(day=1)
    return start.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)


def _scope_filter(q, lim: dict):
    s, t = lim["scope"], lim["target"]
    if s == "role":
        return q.where(OutboundCall.role == t)
    if s == "department":
        return q.where(func.lower(OutboundCall.department) == t.lower())
    if s == "user":
        return q.where(OutboundCall.username == t)
    if s == "queue":
        return q.where(OutboundCall.queues.like(f"%|{t}|%"))
    if s == "country":
        return q.where(OutboundCall.country == t)
    return q


def spent(db: Session, lim: dict, since: datetime, now: datetime, inc: int) -> float:
    """Finished calls' cost plus the running cost of live calls in this limit's scope since `since`."""
    q = _scope_filter(select(func.coalesce(func.sum(OutboundCall.cost), 0)).where(
        OutboundCall.status.in_(("ended", "cut")), OutboundCall.started_at >= since, OutboundCall.emergency.is_(False)), lim)
    total = float(db.scalar(q) or 0)
    for oc in db.scalars(_scope_filter(select(OutboundCall).where(OutboundCall.status == "live", OutboundCall.started_at >= since,
                                                                     OutboundCall.emergency.is_(False)), lim)):
        total += cost_of(int((now - oc.started_at).total_seconds()), oc.rate_per_min, inc)
    return round(total, 4)


def live_count(db: Session, lim: dict, now: datetime) -> int:
    q = _scope_filter(select(func.count()).select_from(OutboundCall).where(
        OutboundCall.status == "live", OutboundCall.started_at >= now - timedelta(hours=6)), lim)
    return int(db.scalar(q) or 0)


def label(lim: dict) -> str:
    return "the whole organisation" if lim["scope"] == "tenant" else f"{lim['scope']} {lim['target']}"


# ------------------------------------------------------------------ the decision
def decide(db: Session, ext: str, raw: str, uniqueid: str = "", channel: str = "", now: datetime | None = None) -> dict:
    """Called by the phone system for every outside call. Returns the dialplan variables (CC_OUT_*)."""
    from . import trunks
    from .regional import tz
    now = now or datetime.utcnow()
    tel = settings_store.get(db, "telephony")
    if ext == "forward":            # forwarding / follow-me / ring-group members outside: the tenant's own rules and budgets
        user, c = None, Caller("forwarding", "forward", "", [])
    else:
        user, c = caller_for_ext(db, ext)
    try:
        if c is None:
            raise Refused("This phone isn't a staff phone.")
        if user is not None:                      # 8.10: the extension's own permission for outside calls
            from . import extmgr
            xe = extmgr.for_user(db, user, create=False)
            xs, xl, _ = extmgr.effective(xe)
            if not xs["voice_external"] or xl["outside_calls"] == "none":
                raise Refused("Your extension can't call outside numbers. Ask a telephony administrator.")
            if xl["outside_calls"] == "national":
                home = (tel.get("home_country") or "US").upper()
                try:
                    hc = dialing.country_of(dialing.e164(raw, home))
                except ValueError:
                    hc = None
                if hc and hc[0] != home:
                    raise Refused("Your extension can only call numbers in this country.")
        if not raw or len(raw) > 24:
            raise Refused("Not a phone number.")
        try:
            number = dialing.e164(raw, tel.get("home_country") or "US")
            prefix = dialing.check_outbound(number, tel)
        except ValueError as e:
            raise Refused(str(e))
        cty = dialing.country_of(number)
        country = cty[0] if cty else None
        pol, rt = policy(db), rates(db)
        _rule_check(pol, c, number)
        from .campaigns import dnc_entry          # 8.6: a customer who asked never to be called is not called
        if dnc_entry(db, number, None):
            raise Refused("This number is on the do-not-call list: the customer asked not to be called.")
        per_min = rate_for(rt, number)
        inc = int(rt.get("increment_s") or 1)
        zone = tz(db)
        max_s = 0
        cap_why = ""
        mx = int(tel.get("max_outbound_calls") or 0)
        if mx and live_count(db, {"scope": "tenant", "target": "*"}, now) >= mx:
            raise Refused(f"All {mx} outside lines are in use. Try again shortly.")
        for lim in pol.get("limits") or []:
            if not applies(lim, c, country):
                continue
            if lim.get("max_concurrent") and live_count(db, lim, now) >= lim["max_concurrent"]:
                raise Refused(f"{lim['max_concurrent']} outside calls are already going for {label(lim)}. Try again shortly.")
            if lim.get("max_call_minutes"):
                s = int(lim["max_call_minutes"]) * 60
                if not max_s or s < max_s:
                    max_s, cap_why = s, f"longest call for {label(lim)}"
            for kind, budget in (("day", lim.get("daily_budget")), ("month", lim.get("monthly_budget"))):
                if not budget:
                    continue
                used = spent(db, lim, _period_start(kind, zone, now), now, inc)
                left = float(budget) - used
                if left <= 0:
                    notify_budget(db, lim, kind, used, float(budget), 100, now)
                    raise Refused(f"The {'daily' if kind == 'day' else 'monthly'} calling budget for {label(lim)} is used up.")
                if per_min > 0:
                    s = int(left / per_min * 60)
                    if s < 30:
                        raise Refused(f"Less than half a minute of {'daily' if kind == 'day' else 'monthly'} budget is left for {label(lim)}.")
                    if not max_s or s < max_s:
                        max_s, cap_why = s, f"{'daily' if kind == 'day' else 'monthly'} budget for {label(lim)}"
        dest_trunks = [t for t in trunks.active(db) if t["outbound"] and trunks.carries(t, number)]
        dest = next((d for d in dialing.destinations(tel) if d["prefix"] == prefix), None)
        group = next((g for g in tel.get("trunk_groups") or [] if dest and g["id"] == dest.get("group")), None)
        if group:                                            # 8.6.3: the destination's trunk group, shared by its strategy
            dest_trunks = order_group(db, group, dest_trunks)
            if not dest_trunks:
                raise Refused(f"No carrier in the trunk group '{group['name']}' is enabled and carries this destination (Phone system > Outbound dialing).")
        if not dest_trunks:
            raise Refused("No carrier is set up for this destination (Phone system > SIP carriers).")
    except Refused as e:
        db.add(OutboundCall(uniqueid=uniqueid or "-", channel=channel[:120] or None, username=c.username if c else None, role=c.role if c else None,
                            department=c.department if c else None, number=(raw or "")[:20], status="refused", reason=str(e)[:200],
                            ended_at=now, started_at=now))
        return {"CC_OUT_OK": "0", "CC_OUT_REASON": str(e)[:200]}
    cur = (settings_store.get(db, "regional").get("currency") or "USD")[:3]
    oc = OutboundCall(uniqueid=uniqueid or "-", channel=channel[:120] or None, username=c.username, role=c.role, department=c.department or None,
                      queues="|" + "|".join(c.queues) + "|" if c.queues else None, number=number, country=country, prefix=prefix,
                      carrier=dest_trunks[0]["name"][:80], rate_per_min=per_min, currency=cur, max_seconds=max_s, status="live", started_at=now)
    db.add(oc)
    db.flush()
    out = {"CC_OUT_OK": "1", "CC_OUT_ID": str(oc.id), "CC_OUT_NUMBER": number, "CC_OUT_LIMIT": str(max_s * 1000 if max_s else 0),
           "CC_OUT_WHY": cap_why[:80], "CC_OUT_N": str(len(dest_trunks))}
    for i, t in enumerate(dest_trunks, 1):
        out[f"CC_OUT_DIAL_{i}"] = f"PJSIP/{trunks.render_number(t, number)}@{trunks.endpoint(t)}"
        out[f"CC_OUT_CID_{i}"] = t["caller_id"] or ""
        out[f"CC_OUT_TRUNK_{i}"] = trunks.endpoint(t)
    return out


def order_group(db: Session, group: dict, carrying: list[dict]) -> list[dict]:
    """The group's carriers that carry this number, in the order this call tries them (8.6.3)."""
    by_id = {t["id"]: t for t in carrying}
    ts = [by_id[i] for i in group["trunks"] if i in by_id]
    if len(ts) < 2:
        return ts
    if group["strategy"] == "round_robin":
        rr = dict(settings_store.get(db, "trunk_rr") or {})
        n = int(rr.get(group["id"], 0))
        rr[group["id"]] = (n + 1) % 1000000
        settings_store.put(db, "trunk_rr", rr, "system")
        k = n % len(ts)
        return ts[k:] + ts[:k]
    if group["strategy"] == "least_busy":
        live = {}
        for (carrier,) in db.execute(select(OutboundCall.carrier).where(OutboundCall.status == "live",
                                                                      OutboundCall.started_at >= datetime.utcnow() - timedelta(hours=4))):
            live[carrier] = live.get(carrier, 0) + 1
        return sorted(ts, key=lambda t: (live.get(t["name"], 0), ts.index(t)))
    return ts


def ended(db: Session, uniqueid: str, billsec: int, carrier: str = "", now: datetime | None = None) -> OutboundCall | None:
    """Hang-up report: the call's cost from its billed seconds."""
    now = now or datetime.utcnow()
    oc = db.scalar(select(OutboundCall).where(OutboundCall.uniqueid == uniqueid, OutboundCall.status.in_(("live", "cut")))
                   .order_by(OutboundCall.id.desc()))
    if oc is None:
        return None
    inc = int(rates(db).get("increment_s") or 1)
    oc.billsec = max(0, int(billsec or 0))
    oc.cost = cost_of(oc.billsec, oc.rate_per_min, inc)
    oc.ended_at = now
    if oc.status == "live":
        oc.status = "ended"
    if carrier:
        oc.carrier = carrier[:80]
    check_budgets(db, now)
    return oc


# ------------------------------------------------------------------ watchdog and alerts
def check_budgets(db: Session, now: datetime | None = None, cut=None) -> dict:
    """Job "spend" (every 15 s) and after every call: warning notices; live calls of a used-up budget are cut (AMI hangup)."""
    from .regional import tz
    now = now or datetime.utcnow()
    pol, rt = policy(db), rates(db)
    inc = int(rt.get("increment_s") or 1)
    zone = tz(db)
    warned, cutn = 0, 0
    for lim in pol.get("limits") or []:
        for kind, budget in (("day", lim.get("daily_budget")), ("month", lim.get("monthly_budget"))):
            if not budget:
                continue
            used = spent(db, lim, _period_start(kind, zone, now), now, inc)
            pct = used / float(budget) * 100
            if pct >= 100:
                warned += notify_budget(db, lim, kind, used, float(budget), 100, now)
                for oc in db.scalars(_scope_filter(select(OutboundCall).where(OutboundCall.status == "live", OutboundCall.emergency.is_(False),
                                                                               OutboundCall.started_at >= _period_start(kind, zone, now)), lim)):
                    if (cut or _ami_cut)(oc.channel):
                        oc.status, oc.reason = "cut", f"{'Daily' if kind == 'day' else 'Monthly'} budget for {label(lim)} used up"
                        cutn += 1
            elif pct >= int(pol.get("alert_pct") or 80):
                warned += notify_budget(db, lim, kind, used, float(budget), int(pol.get("alert_pct") or 80), now)
    return {"notices": warned, "calls_cut": cutn}


def _ami_cut(channel: str | None) -> bool:
    if not channel:
        return False
    from . import ami
    if not ami.configured():
        return False
    try:
        ami.action({"Action": "Hangup", "Channel": channel, "Cause": "17"})
        return True
    except ami.AmiError:
        return False


def notify_budget(db: Session, lim: dict, kind: str, used: float, budget: float, level: int, now: datetime) -> int:
    from .regional import tz
    day = now.replace(tzinfo=ZoneInfo("UTC")).astimezone(tz(db)).strftime("%Y-%m-%d" if kind == "day" else "%Y-%m")
    ref = f"budget:{lim['scope']}:{lim['target']}:{kind}:{day}:{level}"
    cur = settings_store.get(db, "regional").get("currency") or "USD"
    what = f"{'Daily' if kind == 'day' else 'Monthly'} calling budget for {label(lim)}"
    title = f"{what} used up: outside calls stopped" if level >= 100 else f"{what} at {level}%"
    return notice(db, "budget", "critical" if level >= 100 else "warning", title,
                  f"{used:,.2f} of {budget:,.2f} {cur} spent ({day}). Change limits on Admin & API setup > Calling policy.", ref)


def notice(db: Session, kind: str, severity: str, title: str, body: str, ref: str | None = None, email: bool = True) -> int:
    """One notice per ref; emailed to the alert addresses (System settings > Email) when email alerts are on."""
    if ref and db.scalar(select(Notice.id).where(Notice.ref == ref)):
        return 0
    db.add(Notice(kind=kind, severity=severity, title=title[:200], body=body, ref=ref, created_at=datetime.utcnow()))
    if email and policy(db).get("email_alerts", True):
        from . import mailer
        mailer.alert(db, title, severity, body, "/workspace", ref=(ref or "")[:120])
    db.flush()
    return 1


def burn(db: Session, now: datetime | None = None) -> dict:
    """Spend now, for the manager's Workspace: today and this month, last hour's rate, live calls, and each budget's use."""
    from .regional import tz
    now = now or datetime.utcnow()
    rt, pol = rates(db), policy(db)
    inc = int(rt.get("increment_s") or 1)
    zone = tz(db)
    all_ = {"scope": "tenant", "target": "*"}
    today, month = spent(db, all_, _period_start("day", zone, now), now, inc), spent(db, all_, _period_start("month", zone, now), now, inc)
    hour = spent(db, all_, now - timedelta(hours=1), now, inc)
    budgets = []
    for lim in pol.get("limits") or []:
        for kind, b in (("day", lim.get("daily_budget")), ("month", lim.get("monthly_budget"))):
            if b:
                u = spent(db, lim, _period_start(kind, zone, now), now, inc)
                budgets.append({"label": label(lim), "period": kind, "budget": b, "used": round(u, 2), "pct": round(u / b * 100, 1)})
    live = list(db.scalars(select(OutboundCall).where(OutboundCall.status == "live", OutboundCall.started_at >= now - timedelta(hours=6))))
    by_country: dict[str, float] = {}
    for oc in db.scalars(select(OutboundCall).where(OutboundCall.started_at >= _period_start("day", zone, now),
                                                    OutboundCall.status.in_(("ended", "cut", "live")))):
        c = oc.cost if oc.status != "live" else cost_of(int((now - oc.started_at).total_seconds()), oc.rate_per_min, inc)
        by_country[oc.country or "?"] = round(by_country.get(oc.country or "?", 0) + c, 4)
    refused = db.scalar(select(func.count()).select_from(OutboundCall).where(OutboundCall.status == "refused",
                                                                               OutboundCall.started_at >= _period_start("day", zone, now))) or 0
    return {"currency": settings_store.get(db, "regional").get("currency") or "USD", "today": round(today, 2), "month": round(month, 2),
            "per_hour": round(hour, 2), "live_calls": len(live), "budgets": sorted(budgets, key=lambda b: -b["pct"]),
            "by_country": dict(sorted(by_country.items(), key=lambda x: -x[1])), "refused_today": refused}
