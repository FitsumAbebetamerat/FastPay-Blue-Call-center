"""8.8: Security page: figures, alerts, audit log (search, CSV), monitoring limits, backups."""
from __future__ import annotations

import csv
import io
import os
import shutil
import subprocess
from datetime import datetime, timedelta

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from . import roles, secmon, settings_store
from .db import get_db
from .models import AuditLog, SystemIssue, User
from .security import audit, client_ip, current_user

router = APIRouter(prefix="/api")
VIEW = ("admin", "security_admin", "telephony_admin", "auditor")
EDIT = ("admin", "security_admin")


def _who(user: User, allowed=VIEW) -> User:
    if roles.profile_name(user) not in allowed:
        raise HTTPException(403, f"Your role ({roles.label(user)}) can't open the Security page.")
    return user


@router.get("/security")
def overview(user: User = Depends(current_user), db: Session = Depends(get_db)):
    _who(user)
    o = secmon.overview(db)
    from . import problems
    o["alerts"] = [{"code": i.code, "title": problems.explain(i.code).get("title", i.code), "detail": i.detail, "key": i.key, "ref": i.ref, "count": i.count,
                    "since": i.first_seen.isoformat(timespec="minutes") if i.first_seen else None, "severity": i.severity}
                   for i in db.scalars(select(SystemIssue).where(SystemIssue.status == "open", or_(SystemIssue.code.like("SEC-%"), SystemIssue.code.like("BACKUP-%"),
                                                                                                    SystemIssue.code.like("HTTPS-%"), SystemIssue.code.like("HA-%"))).order_by(SystemIssue.last_seen.desc()))]
    o["can_edit"] = roles.profile_name(user) in EDIT
    o["protect"] = _protect_status()
    o["ha"] = secmon.ha_state()                 # 9.3: two servers (None: one server)
    return o


def _protect_status() -> dict:
    """fail2ban's blocked addresses, when it runs on this server."""
    exe = shutil.which("fail2ban-client")
    if not exe:
        return {"installed": False}
    out = {"installed": True, "jails": {}}
    for j in ("fastcc-sip", "fastcc-signin"):
        try:
            r = subprocess.run([exe, "status", j], capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if r.returncode != 0:
            out["jails"][j] = None
            continue
        banned = next((ln.split(":", 1)[1].split() for ln in r.stdout.splitlines() if "Banned IP list" in ln), [])
        failed = next((ln.split(":", 1)[1].strip() for ln in r.stdout.splitlines() if "Currently failed" in ln), "0")
        out["jails"][j] = {"banned": banned[:50], "failed": int(failed) if failed.isdigit() else 0}
    return out


def _audit_query(db: Session, q: str, action: str, who: str, days: int):
    since = datetime.utcnow() - timedelta(days=max(1, min(days, 400)))
    st = select(AuditLog).where(AuditLog.at >= since)
    if action:
        st = st.where(AuditLog.action.like(f"{action}%"))
    if who:
        st = st.where(AuditLog.username == who)
    if q:
        like = f"%{q}%"
        st = st.where(or_(AuditLog.target.like(like), AuditLog.detail.like(like), AuditLog.ip.like(like), AuditLog.username.like(like)))
    return st.where(~AuditLog.action.like("job_%")).order_by(AuditLog.at.desc())


@router.get("/security/audit")
def audit_log(q: str = "", action: str = "", who: str = "", days: int = 7, page: int = 1, user: User = Depends(current_user), db: Session = Depends(get_db)):
    _who(user)
    rows = list(db.scalars(_audit_query(db, q.strip()[:80], action.strip()[:40], who.strip()[:80], days).offset((max(page, 1) - 1) * 100).limit(101)))
    return {"rows": [{"at": a.at.isoformat(timespec="seconds"), "who": a.username, "role": a.role, "action": a.action, "target": a.target, "detail": a.detail, "ip": a.ip}
                     for a in rows[:100]], "more": len(rows) > 100, "page": page}


@router.get("/security/audit.csv")
def audit_csv(request: Request, q: str = "", action: str = "", who: str = "", days: int = 7, user: User = Depends(current_user), db: Session = Depends(get_db)):
    _who(user)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["time_utc", "username", "role", "action", "target", "detail", "ip"])
    n = 0
    for a in db.scalars(_audit_query(db, q.strip()[:80], action.strip()[:40], who.strip()[:80], days).limit(50000)):
        w.writerow([a.at.isoformat(timespec="seconds"), a.username, a.role, a.action, a.target or "", (a.detail or "").replace("\n", " "), a.ip or ""])
        n += 1
    audit(db, user, "security_audit_export", None, f"{n} rows, {days} days, q={q[:40]} action={action[:30]} who={who[:30]}", client_ip(request))
    db.commit()
    return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="fastcc-audit-{datetime.utcnow():%Y%m%d}.csv"'})


@router.post("/security/monitor")
def save_monitor(request: Request, value: dict = Body(..., embed=True), user: User = Depends(current_user), db: Session = Depends(get_db)):
    _who(user, EDIT)
    try:
        v = secmon.validate(value)
    except ValueError as e:
        raise HTTPException(422, str(e))
    settings_store.put(db, "security_monitor", v, user.username)
    audit(db, user, "security_monitor_changed", None, str(v)[:300], client_ip(request))
    db.commit()
    return {"value": v}


@router.get("/backups")
def backups(user: User = Depends(current_user), db: Session = Depends(get_db)):
    _who(user)
    st = secmon.backup_state()
    return {"status": st, "can_run": roles.profile_name(user) in EDIT and _fastpay_blue() is not None,
            "installed": st is not None or _fastpay_blue() is not None}


def _fastpay_blue() -> str | None:
    exe = os.environ.get("CC_FASTPAY_BLUE", "/usr/local/bin/fastpay-blue")
    return exe if os.path.isfile(exe) and os.access(exe, os.X_OK) else None


@router.post("/backups/run")
def run_backup(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    _who(user, EDIT)
    exe = _fastpay_blue()
    if not exe:
        raise HTTPException(409, "Backups are made by the installer on the server (sudo fastpay-blue backup); it isn't on this machine.")
    if os.geteuid() != 0:
        raise HTTPException(409, "FastCC isn't running as root here, so it can't start a backup: run sudo fastpay-blue backup on the server.")
    subprocess.Popen([exe, "backup", "--quiet"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    audit(db, user, "backup_run", None, "started from the Security page", client_ip(request))
    db.commit()
    return {"message": "Backup started. It takes from a few seconds to several minutes with recordings; this page shows the result."}
