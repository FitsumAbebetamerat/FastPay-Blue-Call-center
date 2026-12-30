"""AI Remittance Contact Center platform: role pages, reports, supervisor actions, FastPay proxy.

URLs
  /login                 sign in
  /agent                 agent desktop                (agent, supervisor)
  /supervisor            live team view and approvals (supervisor, manager)
  /manager               analytics and reports        (manager, compliance, supervisor, admin)
  /admin                 configuration and API setup  (admin)
  /api/...               JSON APIs used by the pages
  /healthz, /metrics     for the load balancer and monitoring (block /metrics at the proxy)
"""
from __future__ import annotations

import json
import re
import time
from contextvars import ContextVar
from html import escape as html_escape
from urllib.parse import quote

import jwt
import logging
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi import BackgroundTasks, Body, Depends, FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from sqlalchemy import case, func, select, text
from sqlalchemy.orm import Session

from . import db as dbm
from .config import Settings, get_settings
from .db import Base, get_db
from .models import TENANT, Call, Case, Customer, ServiceRequest, TransferSnapshot, User
from .reports import FACE, FINAL, REPORTS, pct, to_csv
from . import access
from . import problems, updates
from . import telephony
from . import tenants
from . import regional, settings_store
from .phone import PHONE_ROLES, SUPERVISE
from .security import (COOKIE, HOME, PAGES, audit, clear_failures, current_user, find_user, host_tenant, make_session, record_failure, require, too_many_attempts,
                       verify_password)
from .seed import seed
from .seed_v2 import seed_ivr, seed_v2
from .api_v2 import router as api_v2
from .api_ivr import router as api_ivr
from .api_access import router as api_access
from .api_phone import router as api_phone
from .api_pbx import router as api_pbx
from .api_pbx import trunk_router as api_trunks
from . import secrets_service as _sv

log = logging.getLogger("cc_platform")
WEB = Path(__file__).resolve().parent.parent / "web"
SCOPES = {  # what each role may ask the FastPay adapter for
    "agent": "transactions:read rates:read payout:read beneficiary:verify",
    "supervisor": "transactions:read rates:read payout:read beneficiary:verify operations:read",
    "manager": "transactions:read rates:read payout:read",
    "compliance": "transactions:read rates:read payout:read beneficiary:verify compliance:read",
    "admin": "transactions:read rates:read payout:read beneficiary:verify operations:read",
}


@asynccontextmanager
async def lifespan(app: FastAPI):
    s = get_settings()
    # 9.3: every credential is read through app/secrets_service; check them all once, scrub them from logs from now on
    _sv.install_log_redaction()
    try:
        for p_ in _sv.get_secrets().startup_check():
            log.warning("credential check: %s", p_)
    except _sv.SecretError as e:
        raise RuntimeError(f"Credential check failed: {e}. Set it in app.env (CC_SECRET_KEY: 64 random characters).") from None
    eng = dbm.engine()
    if s.database_url.startswith("sqlite"):
        dbm.upgrade_sqlite(eng)        # 8.4.7: settings keyed by tenant (rebuilds that one table once)
        Base.metadata.create_all(eng)  # Postgres uses Alembic migrations (see migrations/)
        dbm.add_missing_columns(eng)   # laptops: columns added by later releases (create_all only makes new tables)
    if s.seed_demo_data:
        if s.is_production:
            log.warning("CC_SEED_DEMO_DATA ignored in production")
        else:
            with dbm._Session() as db:
                if seed(db, _sv.secret("platform/demo-password", "demo seed")):
                    log.warning("Demo data created. Demo users: agent, supervisor, manager, compliance, admin")
                    # Demo only: the shared demo accounts can't each have an authenticator, so two-step sign-in starts off.
                    # Turn it on in Staff & access > Security policy. Production never seeds demo data.
                    from . import settings_store as _ss
                    _ss.put(db, "security", {"mfa_required_roles": []}, "demo-seed")
                    db.commit()
                if seed_v2(db):
                    log.warning("Sample compliance, KYC, fraud and knowledge data created (fictional)")
                if seed_ivr(db):
                    log.warning("Sample IVR history created (fictional)")
    with dbm._Session() as db:
        from .tenants import ensure_default
        ensure_default(db)
        from . import ivr as _ivr
        if _ivr.upgrade_flow(db):        # 8.5: confirm known callers before a person (caller check)
            log.warning("Phone menu: identity check before an agent added (8.5)")
        if regional.upgrade_brand(db):   # 8.6.2: the product is now FastCC
            log.warning("Branding: product renamed to FastCC")
        db.commit()
        try:                             # 8.10: every staff phone has an extension record (keeps its number and today's behaviour)
            from . import extmgr
            with dbm.system_session() as xdb:
                n = extmgr.ensure_all(xdb)
                xdb.commit()
            if n:
                log.warning("Extensions: %d extension records created for existing staff phones", n)
        except Exception as e:  # noqa: BLE001 - never stop the platform starting for this
            log.warning("Extensions: records not created yet (%s)", type(e).__name__)
        zone = regional.settle_zone(db)
        if zone:
            log.warning("System time zone set to %s (kept from before 8.4; change it on System settings)", zone)
    yield


_VERSION_FILE = Path(__file__).resolve().parents[2] / "VERSION"
VERSION = _VERSION_FILE.read_text().strip() if _VERSION_FILE.exists() else "8.4.0"
app = FastAPI(title="FastCC", version=VERSION, lifespan=lifespan, docs_url="/api/docs", openapi_url="/api/openapi.json")
app.include_router(api_v2)
app.include_router(api_ivr)
app.include_router(api_access)
from .api_secrets import router as api_secrets  # noqa: E402
app.include_router(api_secrets)
app.include_router(api_phone)
from .api_email import pages as email_pages, router as api_email  # noqa: E402
from .api_channels import router as api_channels  # noqa: E402
from .api_workspace import router as api_workspace  # noqa: E402
app.include_router(api_email)
app.include_router(email_pages)
app.include_router(api_channels)
app.include_router(api_workspace)
from .api_policy import router as api_policy  # noqa: E402
from .api_i18n import router as api_i18n  # noqa: E402
app.include_router(api_i18n)
app.include_router(api_policy)   # 8.4.7; before api_pbx (its /api/pbx/{section})
app.include_router(api_trunks)   # before api_pbx: /api/pbx/trunks must not be taken for a section
app.include_router(api_pbx)
from .api_tenants import router as api_tenants  # noqa: E402
app.include_router(api_tenants)
from .api_switchboard import router as api_switchboard  # noqa: E402  (8.4.8)
app.include_router(api_switchboard)
from .api_activity import router as api_activity  # noqa: E402  (8.4.8)
app.include_router(api_activity)
from .api_admin import router as api_admin  # noqa: E402  (8.4.8)
app.include_router(api_admin)
from .api_integrations import router as api_integrations  # noqa: E402  (8.5)
app.include_router(api_integrations)
from .api_wfm import router as api_wfm  # noqa: E402  (8.6)
from .api_campaigns import router as api_campaigns  # noqa: E402
from .api_ai import router as api_ai  # noqa: E402
from .api_updates import router as api_updates  # noqa: E402
from .api_recordings import router as api_recordings  # noqa: E402
from .api_insights import router as api_insights  # noqa: E402
app.include_router(api_wfm)
app.include_router(api_campaigns)
app.include_router(api_ai)
app.include_router(api_updates)
app.include_router(api_recordings)
app.include_router(api_insights)
from .api_sso import router as api_sso  # noqa: E402  (8.8 single sign-on)
app.include_router(api_sso)
from .api_security import router as api_security  # noqa: E402  (8.8 security centre)
app.include_router(api_security)
from .api_crm import router as api_crm  # noqa: E402  (8.9 CRM)
app.include_router(api_crm)
from .api_extensions import router as api_extensions  # noqa: E402  (8.10 extensions)
app.include_router(api_extensions)
from .api_messages import router as api_messages  # noqa: E402  (9.0 staff messaging)
app.include_router(api_messages)
from .api_meetings import events as api_meeting_events, router as api_meetings  # noqa: E402  (9.0 video)
app.include_router(api_meeting_events)
app.include_router(api_meetings)
from .api_quality import public as api_quality_public, router as api_quality  # noqa: E402  (9.1)
from .api_selfservice import router as api_self  # noqa: E402  (9.1)
app.include_router(api_quality_public)
app.include_router(api_quality)
app.include_router(api_self)
from .api_privacy import insights as api_complaints, router as api_privacy  # noqa: E402  (9.2)
from .api_webchat import router as api_webchat  # noqa: E402  (9.2)
app.include_router(api_privacy)
app.include_router(api_complaints)
app.include_router(api_webchat)


REQUEST_TENANT: ContextVar[str | None] = ContextVar("cc_request_tenant", default=None)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    try:   # only for page branding (_session); data access is scoped by security.current_user, which checks everything
        REQUEST_TENANT.set(jwt.decode(request.cookies.get(COOKIE, ""), _sv.secret("platform/secret-key", "main"), algorithms=["HS256"]).get("t"))
    except jwt.PyJWTError:
        REQUEST_TENANT.set(None)
    resp = await call_next(request)
    data = getattr(request.state, "session", None)
    # Sliding idle timeout: real activity renews the session; background polling (X-CC-Background) does not.
    if data and resp.status_code < 400 and not request.headers.get("x-cc-background") and request.url.path != "/logout":
        s = get_settings()
        now = int(time.time())
        if now - int(data.get("la", 0)) > 30:
            exp = int(data["exp"])
            tok = jwt.encode({**data, "la": now}, _sv.secret("platform/secret-key", "main"), algorithm="HS256")
            resp.set_cookie(COOKIE, tok, httponly=True, samesite="strict", secure=s.cookie_secure or s.environment != "development", max_age=max(0, exp - now), path="/")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    if request.url.path.startswith("/meet/"):    # 9.0: video meetings use the camera and screen sharing
        resp.headers.setdefault("Permissions-Policy", "camera=(self), microphone=(self), display-capture=(self), geolocation=()")
    else:
        resp.headers.setdefault("Permissions-Policy", "camera=(), microphone=(self), geolocation=()")  # microphone: the browser phone
    if request.url.path.startswith("/api/"):
        resp.headers.setdefault("Cache-Control", "no-store")
    return resp


@app.exception_handler(HTTPException)
async def http_errors(request: Request, exc: HTTPException):
    wants_html = "text/html" in request.headers.get("accept", "") and not request.url.path.startswith("/api/")
    if isinstance(exc.detail, str):             # 9.3: never echo a credential in an error answer
        exc.detail = _sv.redact(exc.detail)
    elif isinstance(exc.detail, dict):
        exc.detail = {k: (_sv.redact(v) if isinstance(v, str) else v) for k, v in exc.detail.items()}
    if wants_html and exc.status_code == 401:
        return RedirectResponse(f"/login?next={request.url.path}&why={quote(str(exc.detail))}", 303)
    if exc.status_code == 428:
        return RedirectResponse("/account", 303) if wants_html else JSONResponse({"error": exc.detail, "fix": "/account"}, 428)
    if wants_html and exc.status_code == 403:
        return HTMLResponse(page_shell("No access", f"<h1>You don't have access to this page</h1><p>{exc.detail}</p><p><a href='/'>Go to your home page</a></p>"), 403)
    d = exc.detail
    if isinstance(d, dict) and d.get("title") and d.get("code"):        # 8.6.1: an explained problem (app/problems.py)
        if wants_html:
            body = (f"<h1>{html_escape(d['title'])}</h1><p>{html_escape(d['what'])}</p><h2>What to do</h2><ol>" + "".join(f"<li>{html_escape(f)}</li>" for f in d["fixes"]) +
                    "</ol>" + (f"<p>Reference: <b>{html_escape(d['ref'])}</b></p>" if d.get("ref") else "") + "<p><a href='/'>Go to your home page</a></p>")
            return HTMLResponse(page_shell(d["title"], body), exc.status_code)
        return JSONResponse({"error": d["message"], "problem": d}, exc.status_code)
    return JSONResponse({"error": d, "problem": problems.plain(exc.status_code, d, request.url.path)}, exc.status_code)


@app.exception_handler(RequestValidationError)
async def field_errors(request: Request, exc: RequestValidationError):
    p = problems.validation(exc.errors())
    return JSONResponse({"error": p["message"], "problem": p, "detail": jsonable_encoder(exc.errors())}, 422)


@app.exception_handler(Exception)
async def unexpected_errors(request: Request, exc: Exception):
    """8.6.1: an unexpected error is recorded with a reference (Admin › System issues) and explained, never a bare 'Internal Server Error'."""
    log.exception("unexpected error on %s %s", request.method, request.url.path)
    p = problems.explain("PLATFORM-ERROR")
    try:
        with dbm.system_session() as db:
            host_tenant(db, request)
            code = "PLATFORM-BUSY" if "database is locked" in str(exc) or "could not serialize" in str(exc) else "PLATFORM-ERROR"
            p = problems.record(db, code, f"{type(exc).__name__} on {request.method} {request.url.path}: {str(exc)[:300]}", key=request.url.path[:80])
            db.commit()
    except Exception:  # noqa: BLE001
        log.exception("could not record the unexpected error")
    if "text/html" in request.headers.get("accept", "") and not request.url.path.startswith("/api/"):
        return HTMLResponse(page_shell(p["title"], f"<h1>{p['title']}</h1><p>{p['what']}</p><p>Reference: <b>{p.get('ref') or '-'}</b></p><p><a href='/'>Go to your home page</a></p>"), 500)
    return JSONResponse({"error": p["message"], "problem": p}, 500)


# ------------------------------------------------------------------ health
@app.get("/healthz", include_in_schema=False)
def healthz(db: Session = Depends(get_db)):
    db.execute(text("select 1"))
    return {"status": "ok"}


@app.get("/metrics", include_in_schema=False)
def metrics(db: Session = Depends(get_db)):
    now = datetime.utcnow()
    vals = {
        "cc_open_cases": db.scalar(select(func.count()).select_from(Case).where(Case.resolved_at.is_(None))),
        "cc_overdue_cases": db.scalar(select(func.count()).select_from(Case).where(Case.resolved_at.is_(None), Case.due_at < now)),
        "cc_pending_approvals": db.scalar(select(func.count()).select_from(ServiceRequest).where(ServiceRequest.status == "pending")),
        "cc_kyc_blocked_accounts": db.scalar(select(func.count()).select_from(Customer).where(Customer.account_status.in_(["disabled", "restricted"]))),
        "cc_calls_last_hour": db.scalar(select(func.count()).select_from(Call).where(Call.started_at > now - timedelta(hours=1))),
    }
    return PlainTextResponse("".join(f"# TYPE {k} gauge\n{k} {v or 0}\n" for k, v in vals.items()))


# ------------------------------------------------------------------ sign-in and pages
class _session:
    """A database session outside a request dependency (page shells): the signed-in tenant (from the middleware), else default."""
    def __enter__(self) -> Session:
        self._g = get_db()
        db = next(self._g)
        dbm.scope(db, REQUEST_TENANT.get() or TENANT)
        return db

    def __exit__(self, *a):
        self._g.close()


def page_shell(title: str, body: str) -> str:
    try:
        with _session() as db:
            title = f"{title} · {regional.brand(db)['name']}"
    except Exception:  # noqa: BLE001 - never fail an error page because of branding
        pass
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{html_escape(title)}</title>
<style>body{{font:16px/1.5 system-ui,sans-serif;margin:0;display:grid;place-items:center;min-height:100vh;background:#f4f6f9;color:#111827}}main{{background:#fff;border:1px solid #e2e6ec;border-radius:12px;padding:32px;max-width:440px}}a{{color:#1d4ed8}}</style></head><body><main>{body}</main></body></html>"""


@app.get("/", include_in_schema=False)
def root(request: Request, db: Session = Depends(get_db), s: Settings = Depends(get_settings)):
    try:
        user = current_user(request, db, s)
    except HTTPException as e:
        return RedirectResponse("/account" if e.status_code == 428 else "/login", 303)
    from . import roles
    return RedirectResponse(roles.home(user, HOME), 303)


@app.get("/login", include_in_schema=False)
def login_page(request: Request, s: Settings = Depends(get_settings), db: Session = Depends(get_db)):
    host_tenant(db, request)                      # this tenant's name, logo and colours on its own domain
    from . import i18n
    lang = i18n.lang_of(db)
    html = regional.apply((WEB / "login.html").read_text(), db, "Sign in")
    demo = "" if s.is_production or not s.seed_demo_data else '<p class="demo">Demo sign-ins: <b>agent</b>, <b>supervisor</b>, <b>manager</b>, <b>compliance</b>, <b>admin</b>. Password: ask your administrator (set by CC_DEMO_PASSWORD).</p>'
    html = html.replace("</head>", f"<script>window.CC=Object.assign(window.CC||{{}},{{lang:'{lang}',dir:'{i18n.LANGUAGES[lang]['dir']}'}});</script>"
                                   "<script src='/static/i18n.js'></script><link rel='stylesheet' href='/static/ui.css?v=862'></head>", 1)
    b = regional.brand(db)
    for k, v in (("{{COMPANY}}", b["short"]), ("{{DESCRIPTOR}}", b["descriptor"]), ("{{TAGLINE}}", b["tagline"]), ("{{POWERED}}", b["powered_by"])):
        html = html.replace(k, html_escape(v))
    from . import sso
    sc = sso.cfg(db)
    btn = (f'<a class="sso" href="/auth/sso/start" style="display:flex;align-items:center;justify-content:center;gap:8px;min-height:46px;margin-top:10px;'
           f'border:1px solid var(--line,#d0d5dd);border-radius:8px;color:inherit;text-decoration:none;font-weight:600">{html_escape(sso.label(sc))}</a>'
           + ('<p class="foot" style="margin-top:8px">Staff sign in with single sign-on. The form above is for administrators only.</p>' if sc["passwords"] == "admins_only" else "")
           ) if sc["enabled"] else ""
    return HTMLResponse(html.replace("<!--DEMO-->", btn + demo))


def _session_cookie(resp, token: str, s: Settings, db: Session):
    resp.set_cookie(COOKIE, token, httponly=True, samesite="strict", secure=s.cookie_secure or s.environment != "development",
                    max_age=int(access.cfg(db)["absolute_hours"]) * 3600, path="/")


def _dest(next_: str, user: User) -> str:
    from . import roles
    return next_ if roles.can_page(user, next_, PAGES) else roles.home(user, HOME)


@app.post("/login", include_in_schema=False)
def login(request: Request, username: str = Form(...), password: str = Form(...), next: str = Form("/"), db: Session = Depends(get_db), s: Settings = Depends(get_settings)):
    ip = request.client.host if request.client else None
    key = f"{ip or '-'}:{username.lower()}"
    if too_many_attempts(key):  # also slows guessing of usernames that don't exist
        return RedirectResponse("/login?error=locked", 303)
    host_tenant(db, request)
    user = find_user(db, username)
    if user and user.active and access.is_locked(user):
        audit(db, user, "login_refused_locked", ip=ip)
        db.commit()
        return RedirectResponse("/login?error=locked", 303)
    from . import sso as _sso
    sc = _sso.cfg(db)
    if user and user.active and sc["enabled"] and sc["passwords"] == "admins_only" and user.role != "admin":
        audit(db, user, "login_refused_sso_only", ip=ip)
        db.commit()
        return RedirectResponse("/login?error=sso&why=" + quote("Use the single sign-on button: passwords are for administrators only."), 303)
    if not user or not user.active or not verify_password(password, user.password_hash):
        record_failure(key)
        if user and user.active and access.register_failure(db, user):
            audit(db, user, "account_locked", detail=f"{access.cfg(db)['lockout_attempts']} wrong passwords", ip=ip)
        audit(db, None, "login_failed", username[:80], ip=ip)
        from . import authlog
        authlog.failed(username, ip)
        db.commit()
        return RedirectResponse("/login?error=1", 303)
    if not access.admin_ip_ok(db, user, ip):
        audit(db, user, "login_refused_ip", detail=ip, ip=ip)
        db.commit()
        return RedirectResponse("/login?error=ip", 303)
    clear_failures(key)
    if user.mfa_enabled:  # step 2: short-lived ticket, then the authenticator code
        ticket = jwt.encode({"sub": str(user.id), "sv": user.session_version or 0, "p": "mfa", "exp": datetime.utcnow() + timedelta(minutes=5)},
                            _sv.secret("platform/secret-key", "main"), algorithm="HS256")
        resp = RedirectResponse(f"/login/mfa?next={quote(_dest(next, user))}", 303)
        resp.set_cookie("cc_mfa", ticket, httponly=True, samesite="strict", secure=s.cookie_secure or s.environment != "development", max_age=300, path="/login")
        db.commit()
        return resp
    access.register_success(user)
    audit(db, user, "login", ip=ip)
    db.commit()
    resp = RedirectResponse(_dest(next, user), 303)
    _session_cookie(resp, make_session(user, s, db), s, db)
    return resp


MFA_PAGE = """<h1 style="font-size:22px;margin:0 0 6px">Two-step sign-in</h1><p style="color:#5d6573;margin:0 0 16px">Enter the 6-digit code from your authenticator app.</p>
{err}<form method="post" action="/login/mfa" autocomplete="off"><input type="hidden" name="next" value="{next}">
<label style="display:block;font-weight:600;font-size:14px">Code<input name="code" inputmode="numeric" pattern="[0-9 ]{{6,7}}" maxlength="7" required autofocus autocomplete="one-time-code"
 style="display:block;width:100%;box-sizing:border-box;font:600 24px/1 ui-monospace,monospace;letter-spacing:.3em;text-align:center;padding:12px;margin-top:6px;border:1px solid #d0d5dd;border-radius:8px"></label>
<button style="margin-top:16px;width:100%;min-height:46px;border:0;border-radius:8px;background:#1d4ed8;color:#fff;font:inherit;font-weight:700;cursor:pointer">Verify</button></form>
<p style="font-size:13px;color:#5d6573;margin-top:16px">Lost your phone? Ask an administrator to reset your two-step sign-in. <a href="/login">Start again</a></p>"""


def _mfa_user(request: Request, db: Session, s: Settings) -> User | None:
    try:
        t = jwt.decode(request.cookies.get("cc_mfa", ""), _sv.secret("platform/secret-key", "main"), algorithms=["HS256"])
    except jwt.PyJWTError:
        return None
    u = db.get(User, int(t["sub"]), execution_options={"all_tenants": True}) if t.get("p") == "mfa" else None
    if u is not None:
        dbm.scope(db, u.tenant_id)
    return u if u and u.active and u.mfa_enabled and int(t.get("sv", 0)) == (u.session_version or 0) else None


@app.get("/login/mfa", include_in_schema=False)
def mfa_page(request: Request, next: str = "/", error: str = "", db: Session = Depends(get_db), s: Settings = Depends(get_settings)):
    if not _mfa_user(request, db, s):
        return RedirectResponse("/login", 303)
    err = ('<p role="alert" style="background:#fdecea;color:#b42318;border-radius:8px;padding:10px 12px">'
           "That code didn't work. Wait for the next one and try again.</p>") if error else ""
    return HTMLResponse(page_shell("Two-step sign-in", MFA_PAGE.format(err=err, next=html_escape(next))))


@app.post("/login/mfa", include_in_schema=False)
def mfa_verify(request: Request, code: str = Form(...), next: str = Form("/"), db: Session = Depends(get_db), s: Settings = Depends(get_settings)):
    ip = request.client.host if request.client else None
    user = _mfa_user(request, db, s)
    if not user or access.is_locked(user):
        return RedirectResponse("/login?error=locked" if user else "/login", 303)
    step = access.check_totp(_sv.unseal("users/mfa/seed", user.mfa_secret, lambda t: access.unseal(t, _sv.secret("platform/secret-key", "two-step sign-in")), "two-step sign-in"), code, user.mfa_last_step)
    if step is None:
        locked = access.register_failure(db, user)
        audit(db, user, "mfa_failed", ip=ip)
        from . import authlog
        authlog.failed(user.username, ip)
        db.commit()
        return RedirectResponse("/login?error=locked" if locked else f"/login/mfa?error=1&next={quote(next)}", 303)
    user.mfa_last_step = step
    access.register_success(user)
    audit(db, user, "login", detail="password + two-step code", ip=ip)
    db.commit()
    resp = RedirectResponse(_dest(next, user), 303)
    resp.delete_cookie("cc_mfa", path="/login")
    try:   # 8.8: the two-step code after single sign-on keeps the session marked as single sign-on
        via_sso = bool(jwt.decode(request.cookies.get("cc_mfa", ""), _sv.secret("platform/secret-key", "main"), algorithms=["HS256"]).get("sso"))
    except jwt.PyJWTError:
        via_sso = False
    _session_cookie(resp, make_session(user, s, db, mfa=True, sso=via_sso), s, db)
    return resp


@app.get("/logout", include_in_schema=False)
def logout(request: Request, db: Session = Depends(get_db), s: Settings = Depends(get_settings)):
    try:
        data = jwt.decode(request.cookies.get(COOKIE, ""), _sv.secret("platform/secret-key", "main"), algorithms=["HS256"], options={"verify_exp": False})
        u = db.get(User, int(data["sub"]), execution_options={"all_tenants": True})
        if u:
            dbm.scope(db, u.tenant_id)
            audit(db, u, "logout", ip=request.client.host if request.client else None)
            db.commit()
    except (jwt.PyJWTError, KeyError, ValueError):
        pass
    resp = RedirectResponse("/login?out=1", 303)
    resp.delete_cookie(COOKIE, path="/")
    return resp


PAGE_LABELS = {"/agent": "Agent desktop", "/supervisor": "Supervisor", "/switchboard": "Switchboard", "/wallboard": "Wallboard", "/activity": "Activity report", "/manager": "Reports & analytics", "/compliance": "Compliance & KYC", "/knowledge": "Knowledge base",
               "/ivr": "IVR", "/admin": "Admin & API setup", "/staff": "Staff & access", "/account": "My account", "/phone": "My phone", "/pbx": "Phone system", "/settings": "System settings", "/inbox": "Inbox", "/workspace": "Workspace",
               "/planning": "Staff planning", "/calls": "Calls & recordings", "/analytics": "Analytics", "/campaigns": "Outbound campaigns", "/ai": "AI agent & safety",
               "/security": "Security", "/customers": "Customers & cases", "/extensions": "Extensions", "/messages": "Messages", "/meetings": "Meetings",
               "/self-service": "My schedule & requests", "/quality": "Quality & satisfaction", "/privacy": "Data protection"}


def serve_page(name: str, path: str, user: User) -> HTMLResponse:
    from . import roles as _roles
    if not _roles.can_page(user, path, PAGES):
        raise HTTPException(403, f"Your role ({_roles.label(user)}) can't open this page.")
    html = (WEB / name).read_text()
    links = [{"href": p, "label": PAGE_LABELS[p]} for p in PAGES if p != "/account" and _roles.can_page(user, p, PAGES)]
    boot = {"user": {"name": user.full_name, "username": user.username, "role": user.role, "profile": _roles.profile_name(user),
                     "role_label": _roles.label(user), "read_only": bool(_roles.profile(user).get("read_only"))}, "links": links, "current": path}
    with _session() as db:
        from . import i18n
        lang = i18n.lang_of(db, user)
        boot |= {"lang": lang, "dir": i18n.LANGUAGES[lang]["dir"]}
        html = regional.apply(html, db, PAGE_LABELS[path])
        inject = ("<link rel='stylesheet' href='/static/ui.css?v=862'>" + regional.boot_script(db, boot)
                  + "<script>window.ADAPTER_BASE='/api/fastpay';</script><script src='/static/updates.js?v=861'></script><script src='/static/nav.js?v=900' defer></script>"
                  + "<script src='/static/i18n.js'></script>")
    if path in PHONE_PAGES and user.role in PHONE_ROLES:   # FastCC phone in the page
        inject += "<script src='/static/jssip.min.js' defer></script><script src='/static/phone.js' defer></script>"
    if path == "/supervisor" and user.role in SUPERVISE:   # live monitor
        inject += "<script src='/static/live.js' defer></script>"
    return HTMLResponse(html.replace("</head>", inject + "</head>", 1))


@app.get("/account", include_in_schema=False)
def account_page(user: User = Depends(current_user)):
    return serve_page("account.html", "/account", user)


@app.get("/staff", include_in_schema=False)
def staff_page(user: User = Depends(current_user)):
    return serve_page("staff.html", "/staff", user)


@app.get("/agent", include_in_schema=False)
def agent_page(user: User = Depends(current_user)):
    return serve_page("agent.html", "/agent", user)


@app.get("/switchboard", include_in_schema=False)
def switchboard_page(user: User = Depends(current_user)):
    return serve_page("switchboard.html", "/switchboard", user)


@app.get("/activity", include_in_schema=False)
def activity_page(user: User = Depends(current_user)):
    return serve_page("activity.html", "/activity", user)


@app.get("/wallboard", include_in_schema=False)
def wallboard_page(user: User = Depends(current_user)):
    return serve_page("wallboard.html", "/wallboard", user)


@app.get("/supervisor", include_in_schema=False)
def supervisor_page(user: User = Depends(current_user)):
    return serve_page("supervisor.html", "/supervisor", user)


@app.get("/manager", include_in_schema=False)
def manager_page(user: User = Depends(current_user)):
    return serve_page("manager.html", "/manager", user)


@app.get("/compliance", include_in_schema=False)
def compliance_page(user: User = Depends(current_user)):
    return serve_page("compliance.html", "/compliance", user)


@app.get("/ivr", include_in_schema=False)
def ivr_page(user: User = Depends(current_user)):
    return serve_page("ivr.html", "/ivr", user)


@app.get("/knowledge", include_in_schema=False)
def knowledge_page(user: User = Depends(current_user)):
    return serve_page("knowledge.html", "/knowledge", user)


@app.get("/phone", include_in_schema=False)
def my_phone_page(user: User = Depends(current_user)):
    return serve_page("phone.html", "/phone", user)


@app.get("/pbx", include_in_schema=False)
def pbx_page(user: User = Depends(current_user)):
    return serve_page("pbx.html", "/pbx", user)


@app.get("/admin", include_in_schema=False)
def admin_page(user: User = Depends(current_user)):
    return serve_page("admin.html", "/admin", user)


@app.get("/workspace", include_in_schema=False)
def workspace_page(user: User = Depends(current_user)):
    return serve_page("workspace.html", "/workspace", user)


@app.get("/inbox", include_in_schema=False)
def inbox_page(user: User = Depends(current_user)):
    return serve_page("inbox.html", "/inbox", user)


@app.get("/analytics", include_in_schema=False)
def analytics_page(user: User = Depends(current_user)):
    return serve_page("analytics.html", "/analytics", user)


@app.get("/calls", include_in_schema=False)
def calls_page(user: User = Depends(current_user)):
    return serve_page("calls.html", "/calls", user)


@app.get("/customers", include_in_schema=False)
def customers_page(user: User = Depends(current_user)):
    return serve_page("customers.html", "/customers", user)


@app.get("/privacy", include_in_schema=False)
def privacy_page(user: User = Depends(current_user)):
    return serve_page("privacy.html", "/privacy", user)


@app.get("/quality", include_in_schema=False)
def quality_page(user: User = Depends(current_user)):
    return serve_page("quality.html", "/quality", user)


@app.get("/self-service", include_in_schema=False)
def self_service_page(user: User = Depends(current_user)):
    return serve_page("self-service.html", "/self-service", user)


@app.get("/meetings", include_in_schema=False)
def meetings_page(user: User = Depends(current_user)):
    return serve_page("meetings.html", "/meetings", user)


@app.get("/meet/{mid}", include_in_schema=False)
def meet_page(mid: str, user: User = Depends(current_user)):
    return serve_page("meet.html", "/meetings", user)


@app.get("/messages", include_in_schema=False)
def messages_page(user: User = Depends(current_user)):
    return serve_page("messages.html", "/messages", user)


@app.get("/extensions", include_in_schema=False)
def extensions_page(user: User = Depends(current_user)):
    return serve_page("extensions.html", "/extensions", user)


@app.get("/security", include_in_schema=False)
def security_page(user: User = Depends(current_user)):
    return serve_page("security.html", "/security", user)


@app.get("/planning", include_in_schema=False)
def planning_page(user: User = Depends(current_user)):
    return serve_page("planning.html", "/planning", user)


@app.get("/campaigns", include_in_schema=False)
def campaigns_page(user: User = Depends(current_user)):
    return serve_page("campaigns.html", "/campaigns", user)


@app.get("/ai", include_in_schema=False)
def ai_page(user: User = Depends(current_user)):
    return serve_page("ai.html", "/ai", user)


@app.get("/settings", include_in_schema=False)
def settings_page(user: User = Depends(current_user)):
    return serve_page("settings.html", "/settings", user)


FONTS = {"inter.css": "text/css", "inter-latin-wght-normal.woff2": "font/woff2", "inter-latin-ext-wght-normal.woff2": "font/woff2", "Inter-OFL.txt": "text/plain"}


@app.get("/static/fonts/{name}", include_in_schema=False)
def static_font(name: str):
    if name not in FONTS:
        raise HTTPException(404, "Not found")
    return Response((WEB / "fonts" / name).read_bytes(), media_type=FONTS[name], headers={"Cache-Control": "max-age=86400"})


@app.get("/api/system/regional")
def get_regional(user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Time zone, clock and branding for any signed-in page; the zone list for the settings page."""
    zone = regional.tz(db)
    rg = settings_store.get(db, "regional")
    return {"timezone": zone.key, "time_format": "24h", "currency": rg.get("currency") or "USD", "language": rg.get("language") or "en",
            "currencies": list(tenants.CURRENCIES), "now_local": regional.fmt_dt(datetime.utcnow(), zone, seconds=True),
            "utc_offset": datetime.now(zone).strftime("%z"), "zones": regional.zones(), "brand": regional.brand(db),
            "can_edit": user.role == "admin"}


@app.post("/api/system/regional")
def put_regional(request: Request, value: dict = Body(..., embed=True), user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    from . import i18n
    old = regional.tz_name(db)
    tzv = value.get("timezone", old)
    if not isinstance(tzv, str) or not regional.valid_zone(tzv):
        raise HTTPException(422, "timezone must be an IANA time zone such as Africa/Addis_Ababa")
    new = {"timezone": tzv}
    if "currency" in value:
        if value["currency"] not in tenants.CURRENCIES:
            raise HTTPException(422, "Unknown currency")
        new["currency"] = value["currency"]
    if "language" in value:
        if value["language"] not in i18n.LANGUAGES:
            raise HTTPException(422, "Unknown language")
        new["language"] = value["language"]
    settings_store.put(db, "regional", new, user.username)
    audit(db, user, "setting_changed", "regional", f"timezone: {old} -> {tzv}; " + ", ".join(f"{k}={v}" for k, v in new.items() if k != "timezone"),
          request.client.host if request.client else None)
    db.commit()
    return get_regional(user, db)


@app.post("/api/system/branding")
def put_branding(request: Request, value: dict = Body(..., embed=True), user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    allowed = settings_store.DEFAULTS["branding"]
    clean = {}
    for k, v in value.items():
        if k not in allowed or not isinstance(v, str):
            raise HTTPException(422, f"Unknown or invalid field {k}")
        v = v.strip()
        if k in ("product_name", "short_name", "company_name") and not (1 <= len(v) <= 80):
            raise HTTPException(422, f"{k.replace('_', ' ').capitalize()}: 1-80 characters")
        if k in ("descriptor", "tagline", "powered_by") and (len(v) > 120 or "\n" in v):
            raise HTTPException(422, f"{k.replace('_', ' ').capitalize()}: one line, up to 120 characters")
        if k in ("primary_color", "accent_color") and not regional.HEX.match(v):
            raise HTTPException(422, f"{k} must look like #1d4ed8")
        if k == "logo_data":
            try:
                regional.check_logo(v)
            except ValueError as e:
                raise HTTPException(422, str(e)) from e
        clean[k] = v
    if "short_name" in clean or "product_name" in clean:
        cur = {**settings_store.get(db, "branding"), **clean}
        if not cur["product_name"].startswith(cur["short_name"]):
            raise HTTPException(422, "The product name must start with the short name (e.g. 'FastCC' + ' Contact Centre')")
    settings_store.put(db, "branding", clean, user.username)
    audit(db, user, "setting_changed", "branding", ", ".join(f"{k} changed" for k in clean)[:500], request.client.host if request.client else None)
    db.commit()
    return {"brand": regional.brand(db)}


@app.get("/static/nav.js", include_in_schema=False)
def nav_js():
    return Response((WEB / "nav.js").read_text(), media_type="application/javascript", headers={"Cache-Control": "max-age=300"})


PHONE_PAGES = {"/workspace", "/inbox", "/agent", "/supervisor", "/switchboard", "/manager", "/compliance", "/phone", "/pbx"}
STATIC_JS = {"updates.js", "phone.js", "live.js", "jssip.min.js", "inbox.js", "inbox.css", "i18n.js", "ui.css", "kit.css", "livekit-client.umd.js"}


@app.get("/static/i18n/{lang}.json", include_in_schema=False)
def static_i18n(lang: str):
    from . import i18n
    if lang not in i18n.LANGUAGES or lang == "en":
        raise HTTPException(404, "Not found")
    p = WEB / "i18n" / f"{lang}.json"
    return Response(p.read_text(encoding="utf-8") if p.exists() else '{"strings":{}}', media_type="application/json",
                    headers={"Cache-Control": "max-age=300"})


@app.get("/static/{name}", include_in_schema=False)
def static_js(name: str):
    if name not in STATIC_JS:
        raise HTTPException(404, "Not found")
    return Response((WEB / name).read_text(), media_type="text/css" if name.endswith(".css") else "application/javascript",
                    headers={"Cache-Control": "max-age=300"})


@app.get("/api/me")
def me(user: User = Depends(current_user)):
    from . import roles
    return {"name": user.full_name, "username": user.username, "role": user.role, "profile": roles.profile_name(user), "role_label": roles.label(user),
            "home": roles.home(user, HOME)}


# ------------------------------------------------------------------ reports
def _params(request: Request) -> dict:
    p = dict(request.query_params)
    for k in ("from", "to"):
        if p.get(k):
            try:
                p[k] = date.fromisoformat(p[k])
            except ValueError:
                raise HTTPException(422, f"{k} must be a date like 2026-11-30")
    for k in ("days", "hours", "min_days"):
        if p.get(k) and not str(p[k]).isdigit():
            raise HTTPException(422, f"{k} must be a whole number")
    return p


@app.get("/api/reports")
def list_reports(user: User = Depends(current_user)):
    return [{"id": r.id, "title": r.title, "group": r.group, "description": r.description, "params": r.params} for r in REPORTS.values() if user.role in r.roles]


def _run(report_id: str, request: Request, user: User, db: Session):
    r = REPORTS.get(report_id)
    if not r:
        raise HTTPException(404, "No such report")
    if user.role not in r.roles:
        raise HTTPException(403, "Your role can't run this report")
    zn = regional.tz_name(db)
    result = regional.localize_result(r.run(db, {**_params(request), "_tz": zn}, user), zn)
    result.setdefault("params", r.params)
    return r, result


@app.get("/api/reports/{report_id}.csv")
def export_report(report_id: str, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    r, result = _run(report_id, request, user, db)
    audit(db, user, "report_exported", report_id, f"{len(result['rows'])} rows")
    db.commit()
    zone = regional.tz(db)
    brand = re.sub(r"[^A-Za-z0-9]+", "-", regional.brand(db)["short"]).strip("-") or "export"
    name = f"{brand}_{r.id}_{regional.local_today(zone).isoformat()}.csv"   # CSV stays plain data; times in the system zone
    return Response("﻿" + to_csv(result), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/api/reports/{report_id}.xlsx")
def export_report_xlsx(report_id: str, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return _export(report_id, request, user, db, "xlsx")


@app.get("/api/reports/{report_id}.pdf")
def export_report_pdf(report_id: str, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return _export(report_id, request, user, db, "pdf")


def _export(report_id: str, request: Request, user: User, db: Session, fmt: str):
    """Branded Excel or PDF (8.4.7): tenant logo and colours, headers in the person's language, times in the tenant's zone."""
    from . import exports
    r, result = _run(report_id, request, user, db)
    audit(db, user, "report_exported", report_id, f"{len(result['rows'])} rows as {fmt}")
    db.commit()
    m = exports.meta_for(db, user, r.title, _params(request))
    data = exports.to_xlsx(result, m) if fmt == "xlsx" else exports.to_pdf(result, m)
    brand = re.sub(r"[^A-Za-z0-9]+", "-", regional.brand(db)["short"]).strip("-") or "export"
    name = f"{brand}_{r.id}_{regional.local_today(regional.tz(db)).isoformat()}.{fmt}"
    mt = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" if fmt == "xlsx" else "application/pdf"
    return Response(data, media_type=mt, headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/api/reports/{report_id}")
def run_report(report_id: str, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    r, result = _run(report_id, request, user, db)
    audit(db, user, "report_viewed", report_id, f"{len(result['rows'])} rows")
    db.commit()
    return {"id": r.id, "title": r.title, "generated_at": datetime.utcnow().isoformat(timespec="seconds") + "Z", "product": regional.brand(db)["name"], **result}


@app.get("/api/dashboard")
def dashboard(request: Request, user: User = Depends(require("manager", "compliance", "supervisor", "admin")), db: Session = Depends(get_db)):
    p = _params(request)
    zone = regional.tz(db)
    to = p.get("to") or regional.local_today(zone)
    fr = p.get("from") or to - timedelta(days=29)
    a, b = regional.utc_bounds(fr, to, zone)
    span = b - a
    pa, pb = a - span - timedelta(microseconds=1), a - timedelta(microseconds=1)
    now = datetime.utcnow()

    def call_kpis(x, y):
        n = db.scalar(select(func.count()).select_from(Call).where(Call.started_at.between(x, y))) or 0
        ab = db.scalar(select(func.count()).select_from(Call).where(Call.started_at.between(x, y), Call.handled_by == "abandoned")) or 0
        ai = db.scalar(select(func.count()).select_from(Call).where(Call.started_at.between(x, y), Call.handled_by == "ai")) or 0
        csat = db.scalar(select(func.avg(Call.csat)).where(Call.started_at.between(x, y)))
        wait = db.scalar(select(func.avg(Call.wait_s)).where(Call.started_at.between(x, y), Call.handled_by == "human"))
        fcr = db.scalar(select(func.avg(case((Call.first_contact_resolved.is_(True), 1.0), else_=0.0))).where(Call.started_at.between(x, y), Call.handled_by != "abandoned"))
        return {"calls": n, "containment": pct(ai, n - ab), "abandon": pct(ab, n), "csat": round(csat, 2) if csat else None, "wait": round(wait or 0), "fcr": round(100 * (fcr or 0), 1)}

    cur, prev = call_kpis(a, b), call_kpis(pa, pb)
    resolved = db.scalar(select(func.count()).select_from(Case).where(Case.resolved_at.between(a, b))) or 0
    met = db.scalar(select(func.count()).select_from(Case).where(Case.resolved_at.between(a, b), Case.resolved_at <= Case.due_at)) or 0
    kpi = {
        **cur, "prev": prev,
        "open_cases": db.scalar(select(func.count()).select_from(Case).where(Case.resolved_at.is_(None))),
        "overdue_cases": db.scalar(select(func.count()).select_from(Case).where(Case.resolved_at.is_(None), Case.due_at < now)),
        "sla_met": pct(met, resolved),
        "kyc_blocked": db.scalar(select(func.count()).select_from(Customer).where(Customer.account_status.in_(["disabled", "restricted"]))),
        "kyc_expiring_30": db.scalar(select(func.count()).select_from(Customer).where(Customer.kyc_expiry.between(regional.local_today(regional.tz(db)), regional.local_today(regional.tz(db)) + timedelta(days=30)), Customer.account_status == "active")),
        "transfers_stuck": db.scalar(select(func.count()).select_from(TransferSnapshot).where(TransferSnapshot.status.not_in(FINAL), TransferSnapshot.created_at < now - timedelta(hours=24))),
        "pending_approvals": db.scalar(select(func.count()).select_from(ServiceRequest).where(ServiceRequest.status == "pending")),
    }
    daily = REPORTS["cc_daily"].run(db, {"from": fr, "to": to}, user)["rows"]
    intents = REPORTS["cc_intents"].run(db, {"from": fr, "to": to}, user)["rows"][:8]
    return {"from": fr.isoformat(), "to": to.isoformat(), "kpi": kpi, "daily": daily, "intents": intents}


# ------------------------------------------------------------------ supervisor
@app.get("/api/supervisor/overview")
def supervisor_overview(user: User = Depends(require("supervisor", "manager")), db: Session = Depends(get_db)):
    now = datetime.utcnow()
    _z = regional.tz(db)
    today = regional.utc_bounds(regional.local_today(_z, now), regional.local_today(_z, now), _z)[0]   # local midnight, as UTC
    agents = []
    for u in db.scalars(select(User).where(User.role == "agent", User.active.is_(True)).order_by(User.full_name)):
        n, aht, csat = db.execute(select(func.count(Call.id), func.avg(Call.handle_s), func.avg(Call.csat)).where(Call.agent_id == u.id, Call.started_at >= today)).one()
        agents.append({"id": u.id, "name": u.full_name, "status": u.status, "languages": u.languages, "calls_today": n, "aht_s": round(aht or 0), "csat": round(csat, 2) if csat else None})
    hour = db.execute(select(Call.language, func.count(), func.sum(case((Call.handled_by == "abandoned", 1), else_=0)), func.avg(Call.wait_s))
                      .where(Call.started_at > now - timedelta(hours=1)).group_by(Call.language)).all()
    queues = [{"language": l, "calls_last_hour": n, "abandoned": ab or 0, "avg_wait_s": round(w or 0),
               "agents_free": sum(1 for a in agents if a["status"] == "available" and l in (a["languages"] or ""))} for l, n, ab, w in hour]
    at_risk = []
    for c in db.scalars(select(Case).where(Case.resolved_at.is_(None), Case.due_at < now + timedelta(hours=24)).order_by(Case.due_at).limit(40)):
        at_risk.append({"id": c.id, "category": c.category, "priority": c.priority, "department": c.department, "due": c.due_at.isoformat(timespec="minutes"),
                        "overdue": c.due_at < now, "assignee_id": c.assignee_id})
    names = {u.id: u.full_name for u in db.scalars(select(User))}
    approvals = [{"id": r.id, "type": r.type, "transfer": r.transfer_ref, "amount_usd": r.amount_usd, "reason": r.reason, "requested_by": names.get(r.requested_by),
                  "requested_at": r.requested_at.isoformat(timespec="minutes"), "needs_manager": r.amount_usd > 1000 or r.type == "hold"}
                 for r in db.scalars(select(ServiceRequest).where(ServiceRequest.status == "pending").order_by(ServiceRequest.requested_at))]
    review = [{"id": c.id, "time": c.started_at.isoformat(timespec="minutes"), "language": c.language, "intent": c.intent, "handled_by": c.handled_by,
               "outcome": (c.disposition or "").replace("_", " "), "csat": c.csat}
              for c in db.scalars(select(Call).where(Call.handled_by.in_(["ai", "ai_then_human"]), Call.ai_reviewed.is_(False)).order_by(Call.started_at.desc()).limit(15))]
    to_review = db.scalar(select(func.count()).select_from(Call).where(Call.handled_by.in_(["ai", "ai_then_human"]), Call.ai_reviewed.is_(False)))
    staff = [{"id": u.id, "name": u.full_name} for u in db.scalars(select(User).where(User.role.in_(["agent", "supervisor"]), User.active.is_(True)).order_by(User.full_name))]
    today_calls = db.execute(select(func.count(), func.sum(case((Call.handled_by == "ai", 1), else_=0)), func.sum(case((Call.handled_by == "abandoned", 1), else_=0)))
                             .where(Call.started_at >= today)).one()
    return {"now": now.isoformat(timespec="seconds") + "Z", "agents": agents, "queues": queues, "at_risk": at_risk, "approvals": approvals,
            "review": review, "to_review": to_review, "staff": staff, "names": names,
            "today": {"calls": today_calls[0], "ai": today_calls[1] or 0, "abandoned": today_calls[2] or 0,
                      "available": sum(a["status"] == "available" for a in agents), "on_call": sum(a["status"] == "on_call" for a in agents)}}


@app.post("/api/requests/{req_id}/decision")
def decide(req_id: str, request: Request, decision: str = Body(..., embed=True), note: str = Body("", embed=True),
           user: User = Depends(require("supervisor", "manager", "compliance")), db: Session = Depends(get_db)):
    r = db.get(ServiceRequest, req_id)
    if not r:
        raise HTTPException(404, "No such request")
    if r.status != "pending":
        raise HTTPException(409, "This request has already been decided")
    if decision not in ("approved", "rejected"):
        raise HTTPException(422, "decision must be approved or rejected")
    if r.requested_by == user.id:
        raise HTTPException(403, "You can't approve your own request (four-eyes rule)")
    if (r.amount_usd > 1000 or r.type == "hold") and user.role == "supervisor" and decision == "approved":
        raise HTTPException(403, "Holds and amounts over 1,000 USD need a manager or compliance officer")
    r.status, r.decided_by, r.decided_at, r.decision_note = decision, user.id, datetime.utcnow(), note[:200]
    audit(db, user, f"request_{decision}", r.id, f"{r.type} {r.transfer_ref} {r.amount_usd} USD. {note[:200]}", request.client.host if request.client else None)
    db.commit()
    return {"id": r.id, "status": r.status}


@app.post("/api/cases/{case_id}/assign")
def assign(case_id: str, request: Request, assignee_id: int = Body(..., embed=True), user: User = Depends(require("supervisor", "manager")), db: Session = Depends(get_db)):
    c = db.get(Case, case_id)
    target = db.get(User, assignee_id)
    if not c or not target or target.role not in ("agent", "supervisor"):
        raise HTTPException(404, "Case or person not found")
    old = c.assignee_id
    c.assignee_id = assignee_id
    audit(db, user, "case_assigned", c.id, f"{old} -> {assignee_id}", request.client.host if request.client else None)
    db.commit()
    return {"id": c.id, "assignee_id": assignee_id}


@app.post("/api/calls/{call_id}/reviewed")
def mark_reviewed(call_id: int, request: Request, user: User = Depends(require("supervisor", "manager")), db: Session = Depends(get_db)):
    c = db.get(Call, call_id)
    if not c or c.handled_by not in ("ai", "ai_then_human"):
        raise HTTPException(404, "No such AI call")
    c.ai_reviewed = True
    audit(db, user, "ai_call_reviewed", str(call_id), ip=request.client.host if request.client else None)
    db.commit()
    return {"id": call_id, "reviewed": True}


@app.get("/api/agent/cases")
def my_cases(user: User = Depends(require("agent", "supervisor")), db: Session = Depends(get_db)):
    now = datetime.utcnow()
    return [{"id": c.id, "category": c.category, "priority": c.priority, "status": c.status, "due": c.due_at.isoformat(timespec="minutes"), "overdue": c.due_at < now}
            for c in db.scalars(select(Case).where(Case.assignee_id == user.id, Case.resolved_at.is_(None)).order_by(Case.due_at).limit(50))]


# Statuses an agent may set by hand. "on_call" is set by the phone system, never from the browser.
AGENT_STATUSES = {"available": "Available", "break": "On break", "wrap_up": "After-call work", "offline": "Offline"}


@app.get("/api/agent/overview")
def agent_overview(user: User = Depends(require("agent", "supervisor")), db: Session = Depends(get_db)):
    """The agent's own figures for today, plus load on the queues for the languages they speak. Read from call records only."""
    now = datetime.utcnow()
    _z = regional.tz(db)
    today = regional.utc_bounds(regional.local_today(_z, now), regional.local_today(_z, now), _z)[0]   # local midnight, as UTC
    n, aht, csat, fcr_yes, fcr_known = db.execute(
        select(func.count(Call.id), func.avg(Call.handle_s), func.avg(Call.csat),
               func.sum(case((Call.first_contact_resolved.is_(True), 1), else_=0)),
               func.sum(case((Call.first_contact_resolved.is_not(None), 1), else_=0)))
        .where(Call.agent_id == user.id, Call.started_at >= today)).one()
    langs = [l.strip() for l in (user.languages or "").split(",") if l.strip()]
    others = list(db.scalars(select(User).where(User.role == "agent", User.active.is_(True), User.id != user.id)))
    queues = []
    for lang in langs:
        calls, waits = db.execute(select(func.count(Call.id), func.avg(Call.wait_s)).where(Call.language == lang, Call.started_at > now - timedelta(hours=1))).one()
        free = sum(1 for o in others if o.status == "available" and lang in [x.strip() for x in (o.languages or "").split(",")])
        queues.append({"language": lang, "calls_last_hour": calls, "avg_wait_s": round(waits or 0), "colleagues_free": free})
    open_cases = db.scalar(select(func.count()).select_from(Case).where(Case.assignee_id == user.id, Case.resolved_at.is_(None))) or 0
    overdue = db.scalar(select(func.count()).select_from(Case).where(Case.assignee_id == user.id, Case.resolved_at.is_(None), Case.due_at < now)) or 0
    return {"status": user.status, "statuses": AGENT_STATUSES, "languages": langs,
            "today": {"calls": n, "aht_s": round(aht) if aht else None, "csat": round(csat, 2) if csat else None,
                      "fcr_pct": pct(fcr_yes or 0, fcr_known or 0)},
            "queues": queues, "cases": {"open": open_cases, "overdue": overdue}}


@app.post("/api/agent/status")
def agent_status(request: Request, background: BackgroundTasks, status: str = Body(..., embed=True), reason: str = Body("", embed=True, max_length=40),
                 user: User = Depends(require("agent", "supervisor")), db: Session = Depends(get_db)):
    if status not in AGENT_STATUSES:
        raise HTTPException(422, "status must be one of: " + ", ".join(AGENT_STATUSES))
    old, user.status = user.status, status
    user.status_reason = " ".join(reason.split())[:40] or None if status == "break" else None
    audit(db, user, "agent_status", user.username, f"{old} -> {status}{' (' + user.status_reason + ')' if user.status_reason else ''}",
          request.client.host if request.client else None)
    db.commit()
    # FastCC: only Available agents get queue calls (pause the phone in every queue otherwise), with the reason (8.4.8)
    background.add_task(_queue_state, telephony.extension_of(db, user), status == "available", user.status_reason or AGENT_STATUSES[status])
    return {"status": user.status, "reason": user.status_reason}


async def _queue_state(ext: str, available: bool, reason: str) -> None:
    from . import ami, switchboard
    try:
        await switchboard.pause(ext, not available, reason)
    except ami.AmiError:
        await telephony.set_queue_state(ext, available)


# ------------------------------------------------------------------ FastPay adapter proxy
@app.api_route("/api/fastpay/{path:path}", methods=["GET", "POST"])
async def fastpay_proxy(path: str, request: Request, user: User = Depends(current_user), s: Settings = Depends(get_settings), db: Session = Depends(get_db)):
    """Browser -> platform -> adapter. The platform sets the adapter scopes from the user's role; scopes sent by the browser are ignored."""
    if not path.startswith("v1/") or ".." in path:
        raise HTTPException(404, "Not found")
    headers = {"X-User-Scopes": SCOPES[user.role], "X-Call-Id": request.headers.get("x-call-id") or f"WEB-{user.username}-{int(datetime.utcnow().timestamp())}",
               "Content-Type": request.headers.get("content-type", "application/json")}
    body = await request.body() if request.method == "POST" else None
    try:
        async with httpx.AsyncClient(timeout=s.adapter_timeout_seconds) as client:
            r = await client.request(request.method, f"{s.adapter_url.rstrip('/')}/{path}", params=request.query_params, content=body, headers=headers)
    except httpx.HTTPError as e:
        p = problems.record(db, "FPC-UNREACHABLE", f"{type(e).__name__}: {str(e)[:200]} ({s.adapter_url})")
        db.commit()
        return JSONResponse({"code": "ADAPTER_UNREACHABLE", "message": p["message"], "error": p["message"], "problem": p}, 503)
    if request.method == "POST":
        audit(db, user, "fastpay_request", path[:80], f"status {r.status_code}")
    out = r.content
    if r.status_code >= 400:                            # 8.6.1: FastPay's error, explained for the agent
        try:
            j = r.json()
        except ValueError:
            j = {}
        up = {"FASTPAY_AUTH_FAILED": "FPC-AUTH", "FASTPAY_UNAVAILABLE": "FPC-UNAVAILABLE", "NOT_FOUND": "FPC-NOT-FOUND", "NOT_PROVIDED_BY_FASTPAY_CONNECT": "FPC-NOT-PROVIDED"}
        code = up.get(j.get("code")) if isinstance(j, dict) else None
        if code:
            detail = f"{j.get('code')}: {j.get('message', '')} (FastPay request {j.get('requestId') or '-'}, upstream {j.get('upstream') or '-'})"
            p = problems.record(db, code, detail) if code in ("FPC-AUTH", "FPC-UNAVAILABLE") else problems.explain(code, detail)
            out = json.dumps({**j, "error": p["message"], "problem": {**p, "fastpay_request": j.get("requestId")}}).encode()
    elif path.startswith("v1/"):
        problems.resolve(db, "FPC-UNREACHABLE")
        problems.resolve(db, "FPC-AUTH")
        problems.resolve(db, "FPC-UNAVAILABLE")
    db.commit()
    return Response(out, r.status_code, media_type=r.headers.get("content-type", "application/json"))
