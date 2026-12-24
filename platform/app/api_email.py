"""Email settings (administrators), the voicemail hand-off from the PBX, and self-service password reset by email."""
from __future__ import annotations

import hashlib
import html as _html
import secrets
import time
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import APIRouter, Body, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import access, mailer, regional, settings_store
from .api_v2 import telephony_auth
from .db import get_db
from . import settings_store
from .models import EmailOutbox, PasswordReset, User
from .security import host_tenant, audit, require

router = APIRouter(prefix="/api")
pages = APIRouter()
WEB = Path(__file__).resolve().parents[1] / "web"
RESET_MINUTES = 30


def _ip(r: Request):
    return r.client.host if r.client else None


def _state(db: Session) -> dict:
    sent_day = db.scalar(select(func.count()).select_from(EmailOutbox).where(EmailOutbox.status == "sent",
                                                                             EmailOutbox.sent_at >= datetime.utcnow() - timedelta(days=1)))
    return {"config": mailer.public_cfg(db), "providers": mailer.PROVIDERS, "security": mailer.SECURITY, "templates": mailer.templates(db),
            "log": mailer.log(db, 50), "stats": {"sent_24h": sent_day or 0,
                                                 "queued": db.scalar(select(func.count()).select_from(EmailOutbox).where(EmailOutbox.status == "queued")) or 0,
                                                 "failed": db.scalar(select(func.count()).select_from(EmailOutbox).where(EmailOutbox.status == "failed")) or 0}}


@router.get("/system/email")
def get_email(user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    return _state(db)


@router.post("/system/email")
def put_email(request: Request, value: dict = Body(..., embed=True), user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    old = mailer.cfg(db)
    try:
        new = mailer.validate(db, value)
    except mailer.Invalid as e:
        raise HTTPException(422, str(e))
    settings_store.put(db, "email", new, user.username)
    changed = sorted(k for k in new if k != "secrets" and new[k] != old.get(k))
    changed += [f"{k} (secret)" for k in mailer.SECRET_FIELDS if (new["secrets"].get(k) != (old.get("secrets") or {}).get(k))]
    audit(db, user, "setting_changed", "email", ", ".join(changed)[:900] or "nothing", _ip(request))
    db.commit()
    return _state(db)


@router.post("/system/email/check")
def check_email(request: Request, user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    r = mailer.check_connection(db)
    audit(db, user, "email_check", mailer.cfg(db)["host"] or "-", ("ok" if r["ok"] else "failed: " + r["detail"])[:300], _ip(request))
    db.commit()
    return r


@router.post("/system/email/test")
def test_email(request: Request, to: str = Body(..., embed=True), user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    to = to.strip()
    if not mailer.EMAIL_RE.match(to):
        raise HTTPException(422, "Send the test to an email address")
    r = mailer.send_test(db, to)
    audit(db, user, "email_test", to, ("sent" if r["ok"] else "failed: " + r["detail"])[:300], _ip(request))
    db.commit()
    return {**r, **_state(db)}


@router.post("/system/email/templates/{kind}")
def put_template(kind: str, request: Request, value: dict = Body(..., embed=True), user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    if kind not in mailer.TEMPLATES:
        raise HTTPException(404, "Unknown template")
    saved = dict(settings_store.get(db, "email_templates"))
    if value.get("reset"):
        saved.pop(kind, None)
    else:
        try:
            saved[kind] = mailer.check_template(kind, value.get("subject", ""), value.get("body", ""))
        except mailer.Invalid as e:
            raise HTTPException(422, str(e))
    from .models import Setting
    row = settings_store._row(db, "email_templates")
    if row:
        row.value, row.updated_by = saved, user.username       # replace (put() merges, which can't remove a reset template)
    else:
        db.add(Setting(tenant_id=settings_store.tenant_of(db, settings_store.TENANT), key="email_templates", value=saved, updated_by=user.username))
    audit(db, user, "setting_changed", "email_templates", f"{kind}: {'reset to default' if value.get('reset') else 'changed'}", _ip(request))
    db.commit()
    return _state(db)


@router.post("/system/email/preview/{kind}")
def preview(kind: str, value: dict = Body(..., embed=True), user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    if kind not in mailer.TEMPLATES:
        raise HTTPException(404, "Unknown template")
    try:
        t = mailer.check_template(kind, value.get("subject", ""), value.get("body", ""))
    except mailer.Invalid as e:
        raise HTTPException(422, str(e))
    sample = {"name": "Hanna Bekele", "mailbox": "1007", "extension": "1007", "caller": "+1 202 555 0188", "duration": "0:42",
              "received_at": "2026-12-24 09:15", "missed_at": "2026-12-24 09:15", "reason": "no answer", "title": "Carrier A is not answering",
              "severity": "HIGH", "details": "Outgoing calls use the next trunk.", "raised_at": "2026-12-24 09:15", "link": "https://cc.example/pbx#trunks",
              "report": "Daily calls and handling", "rows": "31", "generated_at": "2026-12-24 07:00", "period": "last 30 days", "username": "hbekele",
              "expires_minutes": str(RESET_MINUTES), "changed_at": "2026-12-24 09:15", "ip": "192.0.2.10", "sent_at": "2026-12-24 09:15"}
    import re
    vals = {"product": regional.brand(db)["name"], **sample}
    sub = lambda s: re.sub(r"\{\{\s*([a-z_]+)\s*\}\}", lambda m: vals.get(m.group(1), ""), s)
    return {"subject": sub(t["subject"]), "body": sub(t["body"])}


@router.post("/system/email/retry/{mid}")
def retry(mid: str, request: Request, user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    if not mailer.retry(db, mid):
        raise HTTPException(404, "Nothing to retry")
    audit(db, user, "email_retry", mid, "", _ip(request))
    db.commit()
    return _state(db)


# ------------------------------------------------------------------ from the PBX
@router.post("/telephony/voicemail-mail", dependencies=[Depends(telephony_auth)])
async def voicemail_mail(request: Request, db: Session = Depends(get_db)):
    """Asterisk's voicemail email (mailcmd = fastpay-vm-mail.sh) arrives here; we send our own branded email with the recording."""
    raw = await request.body()
    if len(raw) > 40 * 1024 * 1024:
        raise HTTPException(413, "Message too large")
    return mailer.voicemail(db, raw)


# ------------------------------------------------------------------ password reset (no sign-in needed)
_ip_hits: dict[str, list[float]] = {}


def _page(db: Session, title: str, body: str) -> HTMLResponse:
    html = (WEB / "reset.html").read_text().replace("{{TITLE}}", _html.escape(title)).replace("{{BODY}}", body)
    html = regional.apply(html, db, title)
    return HTMLResponse(html, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


def _ip_limited(ip: str | None, most: int = 10) -> bool:
    now = time.time()
    hits = [t for t in _ip_hits.get(ip or "?", []) if now - t < 3600]
    hits.append(now)
    _ip_hits[ip or "?"] = hits
    return len(hits) > most


@pages.get("/forgot", include_in_schema=False)
def forgot_page(request: Request, db: Session = Depends(get_db)):
    host_tenant(db, request)
    c = mailer.cfg(db)
    if not (c["enabled"] and c["features"].get("password_reset") and c.get("public_url")):
        return _page(db, "Forgot your password?", "<p>Password reset by email isn't switched on here. Ask your administrator to reset it on Staff &amp; access.</p><p><a href='/login'>Back to sign in</a></p>")
    return _page(db, "Forgot your password?", """<p>Enter your username or the email address on your account. If it matches, we'll email you a link to choose a new password.</p>
<form method="post" action="/forgot"><label>Username or email<input name="who" required maxlength="254" autocomplete="username" autofocus></label>
<button type="submit">Email me a link</button></form><p><a href="/login">Back to sign in</a></p>""")


@pages.post("/forgot", include_in_schema=False)
def forgot(request: Request, who: str = Form(...), db: Session = Depends(get_db)):
    host_tenant(db, request)
    done = _page(db, "Check your email", f"<p>If that matches an account with an email address, a link is on its way. It works once, within {RESET_MINUTES} minutes.</p>"
                                         "<p>Nothing arrived? Check spam, or ask your administrator.</p><p><a href='/login'>Back to sign in</a></p>")
    c = mailer.cfg(db)
    if not (c["enabled"] and c["features"].get("password_reset") and c.get("public_url")) or _ip_limited(_ip(request)):
        return done                                    # same answer every time: no hint whether an account exists
    who = who.strip().lower()[:254]
    u = db.scalar(select(User).where(User.active.is_(True), (func.lower(User.username) == who) | (func.lower(User.email) == who)))
    if not u or not mailer.user_email(u):
        audit(db, None, "password_reset_requested", who[:60], "no matching account with email", _ip(request))
        db.commit()
        return done
    recent = db.scalar(select(func.count()).select_from(PasswordReset).where(PasswordReset.user_id == u.id,
                                                                            PasswordReset.created_at >= datetime.utcnow() - timedelta(hours=1)))
    if recent >= 3:
        audit(db, u, "password_reset_requested", u.username, "limit: 3 an hour", _ip(request))
        db.commit()
        return done
    token = secrets.token_urlsafe(32)
    db.add(PasswordReset(user_id=u.id, token_hash=hashlib.sha256(token.encode()).hexdigest(), expires_at=datetime.utcnow() + timedelta(minutes=RESET_MINUTES), ip=_ip(request)))
    from . import i18n
    mailer.queue(db, "password_reset", [mailer.user_email(u)], {"_lang": i18n.lang_of(db, u), "name": u.full_name, "username": u.username, "link": f"{c['public_url']}/reset?t={token}",
                                                                 "expires_minutes": RESET_MINUTES}, ref=f"reset:{u.id}")
    audit(db, u, "password_reset_requested", u.username, "link emailed", _ip(request))
    db.commit()
    mailer.process(db)                                  # send now rather than at the next jobs round
    return done


def _reset_row(db: Session, token: str) -> PasswordReset | None:
    if not token or len(token) > 100:
        return None
    r = db.scalar(select(PasswordReset).where(PasswordReset.token_hash == hashlib.sha256(token.encode()).hexdigest())
                  .execution_options(all_tenants=True))
    from . import db as dbm
    dbm.scope(db, r.tenant_id if r is not None else settings_store.TENANT)    # the link works on any of the tenant's addresses
    if not r or r.used_at or r.expires_at < datetime.utcnow():
        return None
    return r


_BAD = "<p>This link has expired or was already used. <a href='/forgot'>Ask for a new one</a>.</p>"


def _reset_form(token: str, error: str = "") -> str:
    err = f"<p class='err' role='alert'>{_html.escape(error)}</p>" if error else ""
    return f"""{err}<form method="post" action="/reset"><input type="hidden" name="t" value="{_html.escape(token)}">
<label>New password<input type="password" name="pw" required autocomplete="new-password" autofocus></label>
<label>New password again<input type="password" name="pw2" required autocomplete="new-password"></label>
<button type="submit">Save new password</button></form>"""


@pages.get("/reset", include_in_schema=False)
def reset_page(t: str = "", db: Session = Depends(get_db)):
    if not _reset_row(db, t):
        return _page(db, "Choose a new password", _BAD)
    return _page(db, "Choose a new password", _reset_form(t))


@pages.post("/reset", include_in_schema=False)
def reset(request: Request, t: str = Form(...), pw: str = Form(...), pw2: str = Form(...), db: Session = Depends(get_db)):
    r = _reset_row(db, t)
    if not r:
        return _page(db, "Choose a new password", _BAD)
    u = db.get(User, r.user_id)
    if not u or not u.active:
        return _page(db, "Choose a new password", _BAD)
    if pw != pw2:
        return _page(db, "Choose a new password", _reset_form(t, "The two passwords are different."))
    problem = access.password_problem(db, u, pw, u.username)
    if problem:
        return _page(db, "Choose a new password", _reset_form(t, problem))
    access.set_password(db, u, pw)
    u.failed_logins, u.locked_until = 0, None
    u.session_version = (u.session_version or 0) + 1          # every existing session is signed out
    r.used_at = datetime.utcnow()
    for other in db.scalars(select(PasswordReset).where(PasswordReset.user_id == u.id, PasswordReset.used_at.is_(None))):
        other.used_at = r.used_at                              # any other open link stops working too
    audit(db, u, "password_reset", u.username, "new password set from an emailed link", _ip(request))
    mailer.queue(db, "password_changed", [mailer.user_email(u)], {"name": u.full_name, "username": u.username,
                                                                  "changed_at": regional.fmt_dt(datetime.utcnow(), regional.tz(db)) + " " + regional.tz(db).key,
                                                                  "ip": _ip(request) or "unknown"}, ref=f"reset:{u.id}")
    db.commit()
    mailer.process(db)
    return _page(db, "Password changed", "<p>Your password was changed and you were signed out everywhere. "
                                         + ("Two-step sign-in still applies. " if u.mfa_enabled else "") + "</p><p><a href='/login'>Sign in</a></p>")
