"""Admin control centre (8.4.8): one screen that shows the health of the whole system and leads to every setting."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import ami, emergency, mailer, pbx, phone, regional, settings_store, switchboard, trunks
from .db import get_db
from .models import AuditLog, EmailOutbox, Tenant, User
from .security import require

router = APIRouter(prefix="/api/admin")


def _chk(state: str, text: str, href: str) -> dict:
    return {"state": state, "text": text, "href": href}


def _integration_checks(db: Session) -> list[dict]:
    """8.5: the outside connections from System settings › Integrations, and the call-back list."""
    from . import callbacks
    from .api_integrations import status
    st = status(db)
    names = {"customer_api": "Customer & KYC check", "fastpay_connect": "Fastpay Connect", "sms": "Text messages (SMS)", "ai": "AI", "speech": "Speech"}
    out = [_chk("warn" if v["state"] == "off" else v["state"], f"{names[k]}: {v['text']}", f"/settings#integrations-{k}") for k, v in st.items()]
    n = callbacks.counts(db)
    out.append(_chk("bad" if n["overdue"] else "good", f"Call-backs: {n['open']} waiting, {n['overdue']} overdue" if n["open"] else "No customer waiting for a call-back",
                    "/workspace#callbacks"))
    return out


@router.get("/overview")
async def overview(user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    c = pbx.cfg(db)
    st = settings_store.get(db, "pbx_status")
    tl = trunks.stored(db)
    tstat = [trunks.status_for(t, st)["level"] for t in tl]
    em = mailer.cfg(db)
    ch = settings_store.get(db, "channels")
    since = datetime.utcnow() - timedelta(days=1)
    sent = db.scalar(select(func.count()).select_from(EmailOutbox).where(EmailOutbox.status == "sent", EmailOutbox.sent_at >= since)) or 0
    failed = db.scalar(select(func.count()).select_from(EmailOutbox).where(EmailOutbox.status == "failed", EmailOutbox.created_at >= since)) or 0
    roles = dict(db.execute(select(User.role, func.count()).where(User.active.is_(True)).group_by(User.role)).all())
    locked = db.scalar(select(func.count()).select_from(User).where(User.locked_until > datetime.utcnow())) or 0
    snap = await switchboard.snapshot(db)
    ready = emergency.readiness(db)
    seen = st.get("at")
    pbx_live = bool(seen) and (datetime.utcnow() - datetime.fromisoformat(str(seen)[:19])).total_seconds() < 300 if seen else False
    zone = regional.tz(db)
    from .models import SystemIssue
    iss = list(db.scalars(select(SystemIssue).where(SystemIssue.status == "open")))
    crit = sum(1 for i in iss if i.severity == "critical")
    checks = [
        _chk("good" if not iss else ("bad" if crit else "warn"), "No open system issues" if not iss else
             f"{len(iss)} open system issue(s){f', {crit} critical' if crit else ''}: see what to do", "/admin#issues"),
        _chk("good" if pbx_live else "bad", "Phone server connected" if pbx_live else "Phone server hasn't reported in the last 5 minutes", "/pbx#start"),
        _chk("good" if tl and "bad" not in tstat else ("warn" if tl else "bad"),
             f"{len(tl)} SIP carrier(s): {sum(1 for x in tstat if x == 'good')} working" if tl else "No SIP carrier yet: calls can't reach customers", "/pbx#trunks"),
        _chk("good" if c["numbers"] else "warn", f"{len(c['numbers'])} phone number(s) routed", "/pbx#numbers"),
        _chk("good" if snap["source"] == "live" else "warn", "Live queue status from the phone system" if snap["source"] == "live"
             else "Switchboard uses platform records (phone management interface not reachable)", "/switchboard"),
        _chk("good" if em["enabled"] and em["host"] else "warn", f"Email on via {em['host']} · {sent} sent, {failed} failed in 24 h" if em["enabled"] and em["host"]
             else "Email server (SMTP) not set up: no voicemail, alerts or report emails", "/settings#email"),
        _chk("good" if all(x["ok"] for x in ready) else "warn", "Emergency calling ready" if all(x["ok"] for x in ready)
             else f"Emergency calling: {sum(1 for x in ready if not x['ok'])} item(s) to finish", "/pbx#emergency"),
        _chk("good" if not locked else "warn", "No locked accounts" if not locked else f"{locked} account(s) locked after failed sign-ins", "/staff"),
        *_integration_checks(db),
        _chk("good" if phone.configured() else "bad", "Browser phones set up" if phone.configured() else "Phone secret missing: browser phones can't sign in", "/pbx#ext"),
    ]
    recent = [{"at": a.at.isoformat(timespec="seconds"), "who": a.username, "action": a.action, "target": a.target or ""}
              for a in db.scalars(select(AuditLog).where(AuditLog.action.notin_(("login", "logout", "phone_signin"))).order_by(AuditLog.at.desc()).limit(8))]
    ver = (Path(__file__).resolve().parents[2] / "VERSION")
    return {
        "checks": checks, "version": ver.read_text().strip() if ver.exists() else "", "product": regional.brand(db)["name"],
        "zone": zone.key, "currency": settings_store.get(db, "regional").get("currency") or "USD",
        "counts": {"staff": sum(roles.values()), "roles": roles, "queues": len(c["queues"]), "numbers": len(c["numbers"]), "carriers": len(tl),
                   "ring_groups": len(c["ring_groups"]), "vip": len(c.get("vip") or []), "tenants": db.scalar(select(func.count()).select_from(Tenant)) or 1,
                   "channels": sum(1 for k in ("whatsapp", "telegram", "email") if (ch.get(k) or {}).get("enabled"))},
        "live": snap["totals"], "callbacks": __import__("app.callbacks", fromlist=["counts"]).counts(db), "ami": ami.configured(), "recent": recent}
