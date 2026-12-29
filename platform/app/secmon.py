"""8.8: security monitoring (jobs service, every 5 minutes) and the figures on the Security page.

Raised as System issues for administrators and security administrators, closed by themselves when it stops:
  SEC-SIGNIN-ATTACK  many failed sign-ins from one address
  SEC-SIP-ATTACK     many failed SIP sign-ins (phones, carriers) from one address (Asterisk's security log)
  SEC-BULK-EXPORT    one person exporting or downloading a lot in an hour
  SEC-MASS-VIEWING   one person opening an unusual number of customer records in an hour
  BACKUP-FAILED / BACKUP-OLD   the last backup failed, or none for too long (installer: fastpay-blue backup)
Thresholds: Security page › Monitoring (settings key security_monitor).
"""
from __future__ import annotations

import json
import os
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import problems, settings_store
from .models import AuditLog, User

DEFAULT = {"window_minutes": 15, "signin_failures_per_ip": 10, "sip_failures_per_ip": 20, "exports_per_hour": 20,
           "customer_views_per_hour": 150, "backup_max_age_hours": 26}
EXPORTS = ("campaign_export", "chat_export", "report_export", "report_exported", "recording_downloaded", "security_audit_export", "crm_export")
PRIVILEGED = ("role_changed", "user_created", "user_enabled", "security_settings_changed", "sso_settings_changed", "mfa_reset", "mfa_disabled",
              "integration_changed", "trunk_changed", "pbx_changed", "ai_safety_changed", "tenant_changed", "setting_changed", "emergency_changed",
              "dialing_changed", "calling_policy_changed", "security_monitor_changed", "backup_run", "extension_changed", "extension_restored")
SIP_FAIL = ("InvalidPassword", "ChallengeResponseFailed", "InvalidAccountID", "FailedACL", "ChallengeSent_X", "UnexpectedAddress", "AuthMethodNotAllowed")
_EV = re.compile(r'SecurityEvent="(?P<ev>[A-Za-z_]+)".*?EventTV="(?P<tv>[^"]+)".*?RemoteAddress="IPV[46]/[A-Z]+/(?P<ip>[0-9a-fA-F.:]+)/\d+"')


def cfg(db: Session) -> dict:
    return {**DEFAULT, **(settings_store.get(db, "security_monitor") or {})}


def validate(v: dict) -> dict:
    out = {}
    lim = {"window_minutes": (5, 1440), "signin_failures_per_ip": (3, 10000), "sip_failures_per_ip": (3, 100000), "exports_per_hour": (1, 10000),
           "customer_views_per_hour": (10, 100000), "backup_max_age_hours": (2, 24 * 31)}
    for k, (lo, hi) in lim.items():
        x = v.get(k, DEFAULT[k])
        try:
            x = int(x)
        except (TypeError, ValueError):
            raise ValueError(f"{k.replace('_', ' ')}: a whole number")
        if not lo <= x <= hi:
            raise ValueError(f"{k.replace('_', ' ')}: between {lo} and {hi}")
        out[k] = x
    return out


def sip_failures(since: datetime, path: str | None = None, max_bytes: int = 4_000_000) -> Counter:
    """Failed SIP sign-ins per address since a time (end of Asterisk's security log; last 4 MB at most)."""
    p = Path(path or os.environ.get("CC_ASTERISK_SECURITY_LOG", "/var/log/asterisk/security.log"))
    c: Counter = Counter()
    try:
        with p.open("rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            data = f.read().decode("utf-8", "replace")
    except OSError:
        return c
    for line in data.splitlines():
        m = _EV.search(line)
        if not m or m["ev"] not in SIP_FAIL:
            continue
        try:
            t = datetime.fromisoformat(m["tv"].replace("Z", "+00:00"))
            if t.tzinfo:
                t = t.astimezone(timezone.utc).replace(tzinfo=None)
        except ValueError:
            continue
        if t >= since:
            c[m["ip"]] += 1
    return c


def backup_state() -> dict | None:
    f = Path(os.environ.get("CC_BACKUP_STATUS", "/var/lib/fastpay-blue/backup-status.json"))
    try:
        return json.loads(f.read_text())
    except (OSError, ValueError):
        return None


def check(db: Session) -> dict:
    """Every 5 minutes (jobs). Returns what it found, for the log."""
    c = cfg(db)
    now = datetime.utcnow()
    since = now - timedelta(minutes=c["window_minutes"])
    out: dict = {}
    # failed sign-ins per address
    rows = db.execute(select(AuditLog.ip, func.count()).where(AuditLog.action.in_(("login_failed", "mfa_failed", "sso_login_failed")),
                                                             AuditLog.at >= since, AuditLog.ip.is_not(None)).group_by(AuditLog.ip)).all()
    bad = {ip: n for ip, n in rows if n >= c["signin_failures_per_ip"]}
    for ip, n in bad.items():
        problems.record(db, "SEC-SIGNIN-ATTACK", f"{n} failed sign-ins from {ip} in {c['window_minutes']} minutes", key=ip)
    _close_others(db, "SEC-SIGNIN-ATTACK", set(bad))
    out["signin"] = bad
    # failed SIP sign-ins per address
    sip = {ip: n for ip, n in sip_failures(since).items() if n >= c["sip_failures_per_ip"]}
    for ip, n in sip.items():
        problems.record(db, "SEC-SIP-ATTACK", f"{n} failed SIP sign-ins from {ip} in {c['window_minutes']} minutes", key=ip)
    _close_others(db, "SEC-SIP-ATTACK", set(sip))
    out["sip"] = sip
    hour = now - timedelta(hours=1)
    for code, actions, limit, what in (("SEC-BULK-EXPORT", EXPORTS, c["exports_per_hour"], "exports and downloads"),
                                       ("SEC-MASS-VIEWING", ("customer_viewed",), c["customer_views_per_hour"], "customer records opened")):
        rows = db.execute(select(AuditLog.username, func.count()).where(AuditLog.action.in_(actions), AuditLog.at >= hour)
                          .group_by(AuditLog.username)).all()
        hit = {u: n for u, n in rows if n >= limit}
        for u, n in hit.items():
            problems.record(db, code, f"{u}: {n} {what} in the last hour (limit {limit})", key=u)
        _close_others(db, code, set(hit))
        out[code] = hit
    # backups
    b = backup_state()
    if b is not None:
        if b.get("state") == "failed":
            problems.record(db, "BACKUP-FAILED", (b.get("message") or "")[:200])
        else:
            problems.resolve(db, "BACKUP-FAILED")
        last = b.get("last_ok_at")
        age = (now - datetime.fromisoformat(last.rstrip("Z"))).total_seconds() / 3600 if last else None
        if age is None or age > c["backup_max_age_hours"]:
            problems.record(db, "BACKUP-OLD", f"last good backup {('%.0f hours ago' % age) if age is not None else 'never'}")
        else:
            problems.resolve(db, "BACKUP-OLD")
        out["backup"] = b.get("state")
    out["ha"] = ha_check(db, now)
    return out


def ha_state() -> dict | None:
    """9.3: the high-availability status the installer writes every minute (None: a single server)."""
    import json
    import os
    p = os.environ.get("CC_HA_STATUS", "/var/lib/fastpay-blue/ha-status.json")
    try:
        with open(p) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def ha_check(db: Session, now: datetime) -> str | None:
    s = ha_state()
    if not s or not s.get("enabled"):
        return None
    try:
        fresh = (now - datetime.fromisoformat(s["at"].rstrip("Z"))).total_seconds() < 300
    except (KeyError, ValueError):
        fresh = False
    if s.get("role") != "active" or not fresh:
        return s.get("role")                     # the standby has no running platform; a stale file means the timer stopped
    if s.get("peer_reachable"):
        problems.resolve(db, "HA-PEER-DOWN")
    else:
        problems.record(db, "HA-PEER-DOWN", f"other server {s.get('peer')}")
    reps = s.get("replication") or []
    lagging = not reps or any((r.get("state") != "streaming") or (r.get("replay_lag_s") or 0) > (s.get("max_lag_s") or 30) for r in reps)
    if lagging:
        problems.record(db, "HA-STANDBY-LAG", "standby not connected" if not reps else f"standby {reps[0].get('state')}, {round(reps[0].get('replay_lag_s') or 0)} s behind")
    else:
        problems.resolve(db, "HA-STANDBY-LAG")
    ls = s.get("last_sync") or {}
    if ls and not ls.get("ok"):
        problems.record(db, "HA-SYNC-FAILED", f"last copy {ls.get('at')}")
    elif ls:
        problems.resolve(db, "HA-SYNC-FAILED")
    if s.get("rejoin_needed"):
        problems.record(db, "HA-REJOIN", s.get("host", ""))
    else:
        problems.resolve(db, "HA-REJOIN")
    return "active"


def _close_others(db: Session, code: str, keep: set) -> None:
    from .models import SystemIssue
    for row in db.scalars(select(SystemIssue).where(SystemIssue.code == code, SystemIssue.status == "open")):
        if row.key not in keep:
            problems.resolve(db, code, key=row.key)


def overview(db: Session) -> dict:
    """Figures for the Security page."""
    c = cfg(db)
    now = datetime.utcnow()
    day, week = now - timedelta(days=1), now - timedelta(days=7)
    cnt = lambda acts, since: db.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action.in_(acts), AuditLog.at >= since)) or 0  # noqa: E731
    from . import access, roles
    users = list(db.scalars(select(User).where(User.active.is_(True))))
    req = set(access.cfg(db)["mfa_required_roles"])
    priv = [u for u in users if u.role == "admin"]
    top_ips = db.execute(select(AuditLog.ip, func.count()).where(AuditLog.action.in_(("login_failed", "mfa_failed", "sso_login_failed")), AuditLog.at >= day,
                                                                 AuditLog.ip.is_not(None)).group_by(AuditLog.ip).order_by(func.count().desc()).limit(8)).all()
    changes = db.scalars(select(AuditLog).where(AuditLog.action.in_(PRIVILEGED), AuditLog.at >= week).order_by(AuditLog.at.desc()).limit(25))
    sip = sip_failures(day)
    return {
        "kpis": {"failed_signins_24h": cnt(("login_failed", "mfa_failed", "sso_login_failed"), day),
                 "locked_now": sum(1 for u in users if access.is_locked(u)),
                 "mfa_missing": sum(1 for u in users if u.role in req and not u.mfa_enabled and not u.sso_subject),
                 "privileged_accounts": len(priv), "sso_linked": sum(1 for u in users if u.sso_subject), "active_accounts": len(users),
                 "exports_24h": cnt(EXPORTS, day), "config_changes_7d": cnt(PRIVILEGED, week), "sip_failures_24h": sum(sip.values())},
        "privileged": [{"username": u.username, "name": u.full_name, "role": roles.label(u), "mfa": u.mfa_enabled, "sso": bool(u.sso_subject),
                        "last_login": u.last_login_at.isoformat(timespec="minutes") if u.last_login_at else None} for u in priv],
        "signin_ips": [{"ip": ip, "count": n} for ip, n in top_ips],
        "sip_ips": [{"ip": ip, "count": n} for ip, n in sip.most_common(8)],
        "changes": [{"at": a.at.isoformat(timespec="minutes"), "who": a.username, "role": a.role, "action": a.action, "target": a.target, "detail": (a.detail or "")[:160]}
                    for a in changes],
        "backup": backup_state(), "monitor": c,
    }
