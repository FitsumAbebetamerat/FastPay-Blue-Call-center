"""Email: one engine for every message the platform sends.

Every email goes through the outbox (table email_outbox): queued, sent by the jobs service, retried with back-off if the
mail server is down, and shown in a delivery log on System settings > Email. Nothing is sent directly from a request,
except the administrator's "Send test email", which reports the server's answer at once.

Sign-in to the mail server: username and password (STARTTLS or TLS), or OAuth 2.0 (XOAUTH2) for Microsoft 365 and Google
Workspace with a refresh token. Secrets (password, client secret, refresh token) are stored encrypted with a key derived
from CC_SECRET_KEY and never sent back to the page.

Messages: test, voicemail (recording attached), missed call, alert (compliance and carrier/trunk), scheduled report
(CSV attached), password reset and password changed. Each has an editable template with {{placeholders}}.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html as _html
import json
import mimetypes
import os
import re
import secrets
import smtplib
import ssl
import uuid
from datetime import datetime, timedelta
from email.message import EmailMessage as Mime
from email.utils import formataddr, make_msgid
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import problems, settings_store
from .models import EmailOutbox
from . import secrets_service as _sv

EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$")
HOST_RE = re.compile(r"^[A-Za-z0-9.-]{1,253}$")
BACKOFF_MIN = [1, 5, 15, 60, 240]          # minutes between attempts; after these, the message is marked failed
MAX_ATTEMPTS = len(BACKOFF_MIN) + 1
MAX_ATTACH = 20 * 1024 * 1024
PROVIDERS = {
    "microsoft": {"label": "Microsoft 365 (OAuth 2.0)", "host": "smtp.office365.com", "port": 587, "security": "starttls",
                  "token_url": "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token", "scope": "https://outlook.office.com/SMTP.Send offline_access"},
    "google": {"label": "Google Workspace (OAuth 2.0)", "host": "smtp.gmail.com", "port": 587, "security": "starttls",
               "token_url": "https://oauth2.googleapis.com/token", "scope": "https://mail.google.com/"},
    "custom": {"label": "Other OAuth 2.0 provider", "host": "", "port": 587, "security": "starttls", "token_url": "", "scope": ""},
}
SECURITY = {"starttls": "STARTTLS (usually port 587)", "tls": "TLS from the start (usually port 465)", "none": "None (only for a mail relay on this network)"}
SECRET_FIELDS = ("password", "client_secret", "refresh_token")

# Templates: subject + plain-text body. {{name}} placeholders; the allowed ones per kind are listed for the editor.
TEMPLATES = {
    "test": {"label": "Test email", "vars": ["product", "sent_at"],
             "subject": "{{product}}: test email", "body": "This is a test from {{product}}, sent {{sent_at}}.\n\nIf you can read this, email is working."},
    "voicemail": {"label": "Voicemail", "vars": ["product", "name", "mailbox", "caller", "duration", "received_at"],
                  "subject": "New voicemail from {{caller}} ({{duration}})",
                  "body": "Hello {{name}},\n\nYou have a new voicemail in mailbox {{mailbox}}.\n\nFrom: {{caller}}\nLength: {{duration}}\nReceived: {{received_at}}\n\nThe recording is attached. You can also listen by dialling the voicemail code from your phone.\n\n{{product}}"},
    "missed_call": {"label": "Missed call", "vars": ["product", "name", "extension", "caller", "missed_at", "reason"],
                    "subject": "Missed call from {{caller}}",
                    "body": "Hello {{name}},\n\nYou missed a call on extension {{extension}}.\n\nFrom: {{caller}}\nWhen: {{missed_at}}\nWhy: {{reason}}\n\n{{product}}"},
    "alert": {"label": "Alert", "vars": ["product", "title", "severity", "details", "raised_at", "link"],
              "subject": "[{{severity}}] {{title}}",
              "body": "{{title}}\n\nSeverity: {{severity}}\nRaised: {{raised_at}}\n\n{{details}}\n\nOpen: {{link}}\n\n{{product}}"},
    "report": {"label": "Scheduled report", "vars": ["product", "report", "rows", "generated_at", "period"],
               "subject": "{{report}} ({{generated_at}})",
               "body": "Your scheduled report \"{{report}}\" is attached ({{rows}} rows).\n\nPeriod: {{period}}\nGenerated: {{generated_at}}\n\n{{product}}"},
    "password_reset": {"label": "Password reset", "vars": ["product", "name", "username", "link", "expires_minutes"],
                       "subject": "Reset your {{product}} password",
                       "body": "Hello {{name}},\n\nSomeone asked to reset the password for {{username}}. If it was you, open this link within {{expires_minutes}} minutes:\n\n{{link}}\n\nIf it wasn't you, ignore this email: your password stays the same.\n\n{{product}}"},
    "password_changed": {"label": "Password changed", "vars": ["product", "name", "username", "changed_at", "ip"],
                         "subject": "Your {{product}} password was changed",
                         "body": "Hello {{name}},\n\nThe password for {{username}} was changed {{changed_at}} from {{ip}}.\n\nIf you didn't do this, tell your administrator now.\n\n{{product}}"},
}
KINDS = tuple(TEMPLATES)


class Invalid(ValueError):
    pass


# ------------------------------------------------------------------ secrets at rest (CC_SECRET_KEY)
def _master() -> bytes:
    from .config import get_settings
    return _sv.secret("platform/secret-key", "mailer").encode()


def _ks(k: bytes, nonce: bytes, n: int) -> bytes:
    out, i = b"", 0
    while len(out) < n:
        out += hmac.new(k, nonce + i.to_bytes(4, "big"), hashlib.sha256).digest()
        i += 1
    return out[:n]


def seal(plain: str) -> str:
    """9.3: AES-256-GCM with the current platform key, named by key id (app/secrets_service/sealing.py)."""
    from .secrets_service import sealing
    return sealing.seal_v2("m", "mail", plain, _master().decode())


def _seal_v1(plain: str, master: bytes) -> str:          # 8.x format, kept for the tests of old data
    m = master
    ke, km = hmac.new(m, b"mail-enc", hashlib.sha256).digest(), hmac.new(m, b"mail-mac", hashlib.sha256).digest()
    nonce, data = secrets.token_bytes(16), plain.encode()
    ct = bytes(a ^ b for a, b in zip(data, _ks(ke, nonce, len(data))))
    return "m1." + base64.urlsafe_b64encode(nonce + hmac.new(km, nonce + ct, hashlib.sha256).digest()[:16] + ct).decode()


def unseal(token: str) -> str:
    """Any saved format under the current or an earlier platform key (CC_SECRET_KEY_PREVIOUS)."""
    return unseal_with_index(token)[0]


def unseal_with_index(token: str) -> tuple[str, int]:
    from .secrets_service import sealing
    try:
        return sealing.open_any(token, sealing.platform_keys("mailer"), lambda t, k: _unseal_v1(t, k.encode()), "m", "mail")
    except ValueError:
        raise ValueError("A stored mail secret can't be read (was CC_SECRET_KEY changed?). Enter it again on System settings > Email.") from None


def _unseal_v1(token: str, master: bytes) -> str:
    m = master
    ke, km = hmac.new(m, b"mail-enc", hashlib.sha256).digest(), hmac.new(m, b"mail-mac", hashlib.sha256).digest()
    raw = base64.urlsafe_b64decode(token.split(".", 1)[1])
    nonce, tag, ct = raw[:16], raw[16:32], raw[32:]
    if not hmac.compare_digest(tag, hmac.new(km, nonce + ct, hashlib.sha256).digest()[:16]):
        raise ValueError("A stored mail secret can't be read (was CC_SECRET_KEY changed?). Enter it again on System settings > Email.")
    return bytes(a ^ b for a, b in zip(ct, _ks(ke, nonce, len(ct)))).decode()


# ------------------------------------------------------------------ settings
def cfg(db: Session) -> dict:
    return settings_store.get(db, "email")


def public_cfg(db: Session) -> dict:
    c = cfg(db)
    out = {k: v for k, v in c.items() if k not in ("secrets",)}
    out["secrets_set"] = {k: bool((c.get("secrets") or {}).get(k)) for k in SECRET_FIELDS}
    return out


def emails(v, field: str, most: int = 20) -> list[str]:
    items = v if isinstance(v, list) else re.split(r"[\s,;]+", str(v or ""))
    out = []
    for x in (i.strip() for i in items):
        if not x:
            continue
        if not EMAIL_RE.match(x):
            raise Invalid(f"{field}: \"{x[:60]}\" is not an email address")
        out.append(x)
    if len(out) > most:
        raise Invalid(f"{field}: at most {most} addresses")
    return out


def validate(db: Session, v: dict) -> dict:
    c = cfg(db)
    new = dict(c)
    for k in ("enabled", "host", "port", "security", "auth", "username", "from_name", "from_address", "reply_to", "public_url",
              "oauth_provider", "oauth_tenant", "client_id", "token_url", "scope"):
        if k in v:
            new[k] = v[k]
    new["enabled"] = bool(new["enabled"])
    new["host"] = str(new["host"] or "").strip().lower()
    if new["host"] and not HOST_RE.match(new["host"]):
        raise Invalid("Mail server: a host name such as smtp.office365.com")
    try:
        new["port"] = int(new["port"])
    except (TypeError, ValueError):
        raise Invalid("Port: a number, usually 587 (STARTTLS) or 465 (TLS)")
    if not 1 <= new["port"] <= 65535:
        raise Invalid("Port: 1-65535")
    if new["security"] not in SECURITY:
        raise Invalid("Security: STARTTLS, TLS or none")
    if new["auth"] not in ("password", "oauth2", "none"):
        raise Invalid("Sign-in: password, OAuth 2.0 or none")
    for k in ("username", "from_name", "client_id", "oauth_tenant", "scope"):
        new[k] = str(new.get(k) or "").strip()[:200]
    if re.search(r"[\r\n]", new["from_name"]):
        raise Invalid("Sender name: one line")
    new["from_address"] = str(new.get("from_address") or "").strip()
    if new["from_address"] and not EMAIL_RE.match(new["from_address"]):
        raise Invalid("Sender address: an email address such as contactcenter@fastpay.example")
    new["reply_to"] = str(new.get("reply_to") or "").strip()
    if new["reply_to"] and not EMAIL_RE.match(new["reply_to"]):
        raise Invalid("Reply-to: an email address, or leave empty")
    url = str(new.get("public_url") or "").strip().rstrip("/")
    if url and not re.fullmatch(r"https?://[A-Za-z0-9.-]+(:\d{1,5})?", url):
        raise Invalid("System web address: like https://cc.fastpay.example (no path); used in password-reset links")
    new["public_url"] = url
    if new["oauth_provider"] not in PROVIDERS:
        raise Invalid("OAuth provider: Microsoft 365, Google Workspace or other")
    tu = str(new.get("token_url") or "").strip()
    if tu and not re.fullmatch(r"https://[^\s]+", tu):
        raise Invalid("Token URL: an https:// address")
    new["token_url"] = tu
    if "alert_to" in v:
        new["alert_to"] = emails(v["alert_to"], "Alert recipients")
    try:
        new["send_pause_seconds"] = int(v.get("send_pause_seconds", c.get("send_pause_seconds", 0)) or 0)
    except (TypeError, ValueError):
        raise Invalid("Pause between each email: a number of seconds")
    if not 0 <= new["send_pause_seconds"] <= 60:
        raise Invalid("Pause between each email: 0-60 seconds")
    if "features" in v and isinstance(v["features"], dict):
        new["features"] = {k: bool(v["features"].get(k, c["features"].get(k))) for k in c["features"]}
    sec = dict(c.get("secrets") or {})
    for k in SECRET_FIELDS:
        x = v.get(k)
        if isinstance(x, str) and x:
            if len(x) > 4000 or re.search(r"[\r\n]", x):
                raise Invalid(f"{k.replace('_', ' ').capitalize()}: one line, up to 4000 characters")
            sec[k] = seal(x)
        if v.get("clear_" + k):
            sec.pop(k, None)
    new["secrets"] = sec
    if new["enabled"]:
        if not new["host"]:
            raise Invalid("Mail server: needed to switch email on")
        if not new["from_address"]:
            raise Invalid("Sender address: needed to switch email on")
        if new["auth"] == "password" and (not new["username"] or not sec.get("password")):
            raise Invalid("Username and password: needed for password sign-in")
        if new["auth"] == "oauth2" and (not new["username"] or not new["client_id"] or not sec.get("refresh_token")):
            raise Invalid("OAuth 2.0: needs the mailbox (username), client ID and refresh token")
        if new["security"] == "none" and new["auth"] != "none":
            raise Invalid("Sending a password without encryption isn't allowed: choose STARTTLS or TLS")
    return new


def templates(db: Session) -> dict:
    saved = settings_store.get(db, "email_templates")
    return {k: {"label": t["label"], "vars": t["vars"], "subject": (saved.get(k) or {}).get("subject") or t["subject"],
                "body": (saved.get(k) or {}).get("body") or t["body"], "customised": bool(saved.get(k))} for k, t in TEMPLATES.items()}


def check_template(kind: str, subject: str, body: str) -> dict:
    if kind not in TEMPLATES:
        raise Invalid("Unknown template")
    subject, body = str(subject or "").strip(), str(body or "").replace("\r\n", "\n")
    if not 1 <= len(subject) <= 200 or "\n" in subject:
        raise Invalid("Subject: one line, 1-200 characters")
    if not 1 <= len(body) <= 10000:
        raise Invalid("Text: 1-10,000 characters")
    unknown = sorted(set(re.findall(r"\{\{\s*([a-z_]+)\s*\}\}", subject + body)) - set(TEMPLATES[kind]["vars"]))
    if unknown:
        raise Invalid(f"Unknown placeholder {{{{{unknown[0]}}}}}. Available: " + ", ".join("{{" + x + "}}" for x in TEMPLATES[kind]["vars"]))
    if kind == "password_reset" and "{{link}}" not in body.replace(" ", ""):
        raise Invalid("The password reset text must contain {{link}}")
    return {"subject": subject, "body": body}


def render(db: Session, kind: str, values: dict) -> tuple[str, str]:
    """The template in the organisation's language (8.4.7) unless an administrator wrote their own; then theirs."""
    from . import i18n
    from .mail_i18n import T as TRANSLATED
    from .regional import brand
    t = templates(db)[kind]
    lang = values.pop("_lang", None) or i18n.lang_of(db)
    custom = kind in (settings_store.get(db, "email_templates") or {})
    if not custom and kind in TRANSLATED.get(lang, {}):
        t = {"subject": TRANSLATED[lang][kind][0], "body": TRANSLATED[lang][kind][1]}
    vals = {"product": brand(db)["name"], **{k: str(v) for k, v in values.items()}}
    sub = lambda s: re.sub(r"\{\{\s*([a-z_]+)\s*\}\}", lambda m: vals.get(m.group(1), ""), s)
    return re.sub(r"[\r\n]+", " ", sub(t["subject"]))[:250], sub(t["body"])


# ------------------------------------------------------------------ queue
def dbm_tenant(db) -> str | None:
    from .db import tenant_of
    return tenant_of(db)


def storage(tenant: str | None = None) -> Path:
    from .tenants import root
    p = root(tenant) / "outbox"
    p.mkdir(parents=True, exist_ok=True)
    return p


def queue(db: Session, kind: str, to: list[str] | str, values: dict, attachments: list[tuple[str, bytes]] | None = None, ref: str = "",
          force: bool = False) -> EmailOutbox | None:
    """Queue one email from a template. Returns None (and queues nothing) if email or this kind of email is switched off."""
    c = cfg(db)
    feature = {"voicemail": "voicemail", "missed_call": "missed_calls", "alert": "alerts", "report": "reports",
               "password_reset": "password_reset", "password_changed": "password_reset"}.get(kind)
    if not force and (not c["enabled"] or (feature and not c["features"].get(feature, True))):
        return None
    to = [t for t in (to if isinstance(to, list) else [to]) if t and EMAIL_RE.match(t)]
    if not to:
        return None
    subject, body = render(db, kind, values)
    mid = uuid.uuid4().hex
    files = []
    if attachments:
        folder = storage(dbm_tenant(db)) / mid
        folder.mkdir(parents=True, exist_ok=True)
        for name, data in attachments:
            if len(data) > MAX_ATTACH:
                body += f"\n\n(The attachment {name} was too large to send: {len(data) // 1024 // 1024} MB.)"
                continue
            safe = re.sub(r"[^A-Za-z0-9._-]", "_", name)[:80] or "file"
            (folder / safe).write_bytes(data)
            files.append({"name": safe, "size": len(data), "type": mimetypes.guess_type(safe)[0] or "application/octet-stream"})
    m = EmailOutbox(id=mid, kind=kind, to_addr=", ".join(to)[:1000], subject=subject, body=body, attachments=files, status="queued",
                    attempts=0, next_attempt_at=datetime.utcnow(), ref=ref[:120])
    db.add(m)
    db.flush()
    return m


# ------------------------------------------------------------------ sending
def _token(c: dict) -> str:
    """OAuth 2.0: exchange the stored refresh token for an access token (cached until shortly before it expires)."""
    import httpx
    cache = _token_cache.get(c["client_id"])
    if cache and cache[1] > datetime.utcnow():
        return cache[0]
    p = PROVIDERS[c["oauth_provider"]]
    url = c["token_url"] or p["token_url"].format(tenant=c.get("oauth_tenant") or "organizations")
    sec = c.get("secrets") or {}
    data = {"grant_type": "refresh_token", "client_id": c["client_id"], "refresh_token": _sv.unseal("email/oauth/refresh-token", sec["refresh_token"], unseal, "mail sign-in"),
            "scope": c.get("scope") or p["scope"]}
    if sec.get("client_secret"):
        data["client_secret"] = _sv.unseal("email/oauth/client-secret", sec["client_secret"], unseal, "mail sign-in")
    r = httpx.post(url, data=data, timeout=20)
    if r.status_code != 200:
        try:
            err = r.json().get("error_description") or r.json().get("error") or r.text
        except ValueError:
            err = r.text
        raise RuntimeError(f"OAuth token refused by {url.split('/')[2]}: {str(err)[:200]}")
    j = r.json()
    _token_cache[c["client_id"]] = (j["access_token"], datetime.utcnow() + timedelta(seconds=max(60, int(j.get("expires_in", 3600)) - 120)))
    return j["access_token"]


_token_cache: dict[str, tuple[str, datetime]] = {}


def _connect(c: dict) -> smtplib.SMTP:
    ctx = ssl.create_default_context()
    if os.environ.get("CC_SMTP_TEST_CA"):                  # tests only: trust the test server's certificate
        ctx.load_verify_locations(os.environ["CC_SMTP_TEST_CA"])
    if c["security"] == "tls":
        s = smtplib.SMTP_SSL(c["host"], c["port"], timeout=30, context=ctx)
    else:
        s = smtplib.SMTP(c["host"], c["port"], timeout=30)
        s.ehlo()
        if c["security"] == "starttls":
            s.starttls(context=ctx)
            s.ehlo()
    if c["auth"] == "password":
        s.login(c["username"], _sv.unseal("email/smtp/password", c["secrets"]["password"], unseal, "mail server"))
    elif c["auth"] == "oauth2":
        xo = base64.b64encode(f"user={c['username']}\x01auth=Bearer {_token(c)}\x01\x01".encode()).decode()
        code, resp = s.docmd("AUTH", "XOAUTH2 " + xo)
        if code == 334:                                   # server sent an error challenge: finish the exchange to get the reason
            code, resp = s.docmd("")
        if code != 235:
            raise smtplib.SMTPAuthenticationError(code, resp)
    return s


def _mime(db: Session, c: dict, m: EmailOutbox) -> Mime:
    from .regional import brand
    b = brand(db)
    msg = Mime()
    msg["From"] = formataddr((c.get("from_name") or b["name"], c["from_address"]))
    msg["To"] = m.to_addr
    if c.get("reply_to"):
        msg["Reply-To"] = c["reply_to"]
    msg["Subject"] = m.subject
    msg["Message-ID"] = make_msgid(idstring=m.id[:12], domain=c["from_address"].split("@")[1])
    msg["X-Auto-Response-Suppress"] = "All"
    msg["Auto-Submitted"] = "auto-generated"
    msg.set_content(m.body)
    paras = "".join(f"<p>{_html.escape(p).replace(chr(10), '<br>')}</p>" for p in m.body.split("\n\n"))
    paras = re.sub(r"(https?://[^\s<]+)", r'<a href="\1">\1</a>', paras)
    msg.add_alternative(f"""<!doctype html><html><body style="margin:0;background:#f4f6f9;font:15px/1.55 -apple-system,'Segoe UI',Arial,sans-serif;color:#111827">
<div style="max-width:560px;margin:0 auto;padding:24px"><div style="font-weight:800;font-size:18px;color:{b['color']};margin-bottom:12px">{_html.escape(b['short'])}</div>
<div style="background:#fff;border:1px solid #e2e6ec;border-radius:12px;padding:24px">{paras}</div>
<div style="font-size:12px;color:#5d6573;margin-top:12px">{_html.escape(b['name'])} · automatic message</div></div></body></html>""", subtype="html")
    folder = storage(m.tenant_id) / m.id
    for a in m.attachments or []:
        data = (folder / a["name"]).read_bytes()
        main, _, sub = a["type"].partition("/")
        msg.add_attachment(data, maintype=main, subtype=sub or "octet-stream", filename=a["name"])
    return msg


def _send(db: Session, c: dict, m: EmailOutbox) -> None:
    msg = _mime(db, c, m)
    s = _connect(c)
    try:
        s.send_message(msg, from_addr=c["from_address"], to_addrs=[x.strip() for x in m.to_addr.split(",")])
    finally:
        try:
            s.quit()
        except (smtplib.SMTPException, OSError):
            pass


def _plain_error(e: Exception) -> tuple[str, bool]:
    """A sentence a person can act on, and whether retrying could help."""
    if isinstance(e, smtplib.SMTPAuthenticationError):
        return f"The mail server refused the sign-in ({e.smtp_code}): check the username and password or OAuth settings.", False
    if isinstance(e, smtplib.SMTPRecipientsRefused):
        return "The mail server refused the recipient address(es): " + ", ".join(e.recipients)[:200], False
    if isinstance(e, smtplib.SMTPSenderRefused):
        return f"The mail server refused the sender address ({e.smtp_code}): this mailbox may not send as {e.sender}.", False
    if isinstance(e, smtplib.SMTPResponseException):
        return f"The mail server answered {e.smtp_code}: {e.smtp_error.decode(errors='replace')[:200]}", e.smtp_code < 500
    if isinstance(e, ssl.SSLCertVerificationError):
        return f"The mail server's certificate isn't trusted ({e.verify_message}).", False
    if isinstance(e, ssl.SSLError):
        return f"Encryption failed ({e.reason}): check the port and security setting (587 = STARTTLS, 465 = TLS).", False
    if isinstance(e, (TimeoutError, ConnectionRefusedError, OSError, smtplib.SMTPServerDisconnected)):
        return f"Couldn't reach the mail server: {e}".strip()[:240], True
    return str(e)[:240], True


def process(db: Session, now: datetime | None = None, limit: int = 50) -> dict:
    """Send what is due. Run by the jobs service every 30 seconds."""
    now = now or datetime.utcnow()
    c = cfg(db)
    if not c["enabled"]:
        return {"sent": 0, "failed": 0, "waiting": 0}
    due = list(db.scalars(select(EmailOutbox).where(EmailOutbox.status == "queued", EmailOutbox.next_attempt_at <= now)
                          .order_by(EmailOutbox.created_at).limit(limit)))
    sent = failed = 0
    pause = min(60, int(c.get("send_pause_seconds") or 0))
    for i, m in enumerate(due):
        if pause and i:
            import time as _t
            _t.sleep(pause)                               # the mail server limits how fast we may send
        m.attempts += 1
        try:
            _send(db, c, m)
            m.status, m.sent_at, m.last_error = "sent", datetime.utcnow(), None
            sent += 1
            problems.resolve_any(db, ("EMAIL-AUTH", "EMAIL-UNREACHABLE"))
        except Exception as e:  # noqa: BLE001 - every failure is recorded on the message
            why, retry = _plain_error(e)
            m.last_error = why
            code = problems.http_code("email", None, f"{type(e).__name__} {e} {why}")
            if code != "EMAIL-REJECTED":                 # 8.6.1: the server, not one message: a system issue for the administrators
                problems.record(db, code, f"{c['host']}:{c['port']} ({c['security']}): {why}")
            if retry and m.attempts < MAX_ATTEMPTS:
                m.next_attempt_at = now + timedelta(minutes=BACKOFF_MIN[m.attempts - 1])
            else:
                m.status = "failed"
                failed += 1
        db.commit()
    return {"sent": sent, "failed": failed, "waiting": len(due) - sent - failed}


def check_connection(db: Session) -> dict:
    """Connect and sign in to the mail server without sending anything (Test connection button)."""
    c = cfg(db)
    if not c["host"]:
        return {"ok": False, "detail": "Fill in the SMTP host first."}
    try:
        s = _connect(c)
        try:
            code, _ = s.noop()
        finally:
            try:
                s.quit()
            except smtplib.SMTPException:
                pass
        sec = {"starttls": "STARTTLS", "tls": "TLS", "none": "no encryption"}.get(c["security"], c["security"])
        return {"ok": True, "detail": f"Connected to {c['host']}:{c['port']} ({sec}) and signed in" + (f" as {c['username']}" if c["auth"] != "none" else "") + "."}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "detail": _plain_error(e)[0]}


def send_test(db: Session, to: str) -> dict:
    """Send a test email now (not through the queue's timing) and report what the server said."""
    from .regional import fmt_dt, tz
    c = cfg(db)
    if not c["host"] or not c["from_address"]:
        return {"ok": False, "detail": "Fill in the mail server and sender address first."}
    m = queue(db, "test", [to], {"sent_at": fmt_dt(datetime.utcnow(), tz(db)) + " (" + tz(db).key + ")"}, force=True)
    if m is None:
        return {"ok": False, "detail": "Not an email address."}
    m.attempts = 1
    try:
        _send(db, c, m)
        m.status, m.sent_at = "sent", datetime.utcnow()
        db.commit()
        return {"ok": True, "detail": f"Sent to {to} through {c['host']}:{c['port']}. Check the inbox (and spam folder)."}
    except Exception as e:  # noqa: BLE001
        why, _ = _plain_error(e)
        m.status, m.last_error = "failed", why
        db.commit()
        return {"ok": False, "detail": why}


def retry(db: Session, mid: str) -> bool:
    m = db.get(EmailOutbox, mid)
    if not m or m.status == "sent":
        return False
    m.status, m.next_attempt_at, m.attempts = "queued", datetime.utcnow(), 0
    return True


def log(db: Session, limit: int = 100) -> list[dict]:
    rows = db.scalars(select(EmailOutbox).order_by(EmailOutbox.created_at.desc()).limit(limit))
    return [{"id": m.id, "at": m.created_at.isoformat(timespec="seconds"), "kind": m.kind, "label": TEMPLATES.get(m.kind, {}).get("label", m.kind),
             "to": m.to_addr, "subject": m.subject, "status": m.status, "attempts": m.attempts, "error": m.last_error,
             "sent_at": m.sent_at.isoformat(timespec="seconds") if m.sent_at else None,
             "next_at": m.next_attempt_at.isoformat(timespec="seconds") if m.status == "queued" and m.next_attempt_at else None,
             "attachments": [a["name"] for a in m.attachments or []]} for m in rows]


def purge(db: Session, days: int = 30) -> int:
    """Attachments of messages older than `days` are deleted (recordings and reports shouldn't pile up in the outbox)."""
    import shutil
    old = db.scalars(select(EmailOutbox).where(EmailOutbox.created_at < datetime.utcnow() - timedelta(days=days), EmailOutbox.attachments.isnot(None)))
    n = 0
    for m in old:
        if m.attachments:
            shutil.rmtree(storage(m.tenant_id) / m.id, ignore_errors=True)
            m.attachments = []
            n += 1
    return n


# ------------------------------------------------------------------ the messages
def user_email(u) -> str:
    return (getattr(u, "email", None) or "").strip()


def voicemail(db: Session, raw: bytes) -> dict:
    """A voicemail email built by Asterisk (mailcmd): read the marker line and the recording, queue our own email."""
    from email import policy
    from email.parser import BytesParser

    from .models import User
    from .phone import extension, has_phone
    from .regional import fmt_dt, tz
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    text = ""
    audio = None
    for part in msg.walk():
        if part.get_content_maintype() == "audio" and audio is None:
            audio = (part.get_filename() or "voicemail.wav", part.get_payload(decode=True) or b"")
        elif part.get_content_type() == "text/plain" and not text:
            text = part.get_content()
    m = re.search(r"FASTPAY-VM\|(\d{3,6})\|([^|]*)\|([\d:]+)\|", text or "")
    if not m:
        return {"queued": False, "why": "not a FastPay voicemail message"}
    box, caller = m.group(1), m.group(2).strip() or "Unknown caller"
    parts = [int(x) for x in m.group(3).split(":") if x.isdigit()]
    secs = sum(p * 60 ** i for i, p in enumerate(reversed(parts)))      # Asterisk gives m:ss (or h:mm:ss, or seconds)
    owner = next((u for u in db.scalars(select(User).where(User.active.is_(True))) if has_phone(u) and extension(db, u) == box), None)
    if owner is not None:
        from . import db as dbm
        dbm.scope(db, owner.tenant_id)        # the mailbox owner's tenant: its email server, branding and templates
    from .pbx import cfg as pbx_cfg, personal
    to = []
    if owner:
        to = [personal(owner).get("voicemail_email") or user_email(owner)]
    else:                                                   # ring group or call-back mailbox: its own address
        g = next((g for g in pbx_cfg(db)["ring_groups"] if g["number"] == box), None)
        if g and g.get("voicemail_email"):
            to = [g["voicemail_email"]]
        elif box == "9000":
            to = cfg(db).get("alert_to") or []
    if not to or not to[0]:
        return {"queued": False, "why": f"mailbox {box} has no email address"}
    vals = {"name": owner.full_name if owner else f"mailbox {box}", "mailbox": box, "caller": re.sub(r"[^\w +()<>.-]", "", caller)[:60],
            "duration": f"{secs // 60}:{secs % 60:02d}", "received_at": fmt_dt(datetime.utcnow(), tz(db)) + " " + tz(db).key}
    q = queue(db, "voicemail", to, vals, [(f"voicemail-{box}-{datetime.utcnow():%Y%m%d-%H%M%S}.wav", audio[1])] if audio else None, ref=f"vm:{box}")
    db.commit()
    return {"queued": bool(q), "to": to if q else []}


def missed_call(db: Session, facts: dict) -> bool:
    from .models import User
    from .phone import extension, has_phone
    from .pbx import personal
    from .regional import fmt_dt, tz
    ext = (facts.get("agent_ext") or "").strip()
    u = next((u for u in db.scalars(select(User).where(User.active.is_(True))) if has_phone(u) and extension(db, u) == ext), None)
    if not u or not personal(u).get("missed_call_email") or not user_email(u):
        return False
    why = {"NOANSWER": "no answer", "BUSY": "busy", "CHANUNAVAIL": "phone not connected", "DND": "do not disturb"}.get(facts.get("why", ""), "not answered")
    q = queue(db, "missed_call", [user_email(u)], {"name": u.full_name, "extension": ext, "caller": (facts.get("caller") or "Unknown caller")[:40],
                                                   "missed_at": fmt_dt(datetime.utcnow(), tz(db)) + " " + tz(db).key, "reason": why}, ref=f"missed:{ext}")
    db.commit()
    return bool(q)


def alert(db: Session, title: str, severity: str, details: str, link_path: str = "/", ref: str = "") -> bool:
    from .regional import fmt_dt, tz
    c = cfg(db)
    if not c.get("alert_to"):
        return False
    base = c.get("public_url") or ""
    return bool(queue(db, "alert", c["alert_to"], {"title": title[:150], "severity": severity.upper(), "details": details[:4000],
                                                   "raised_at": fmt_dt(datetime.utcnow(), tz(db)) + " " + tz(db).key,
                                                   "link": (base + link_path) if base else link_path}, ref=ref))


def report(db: Session, recipients: list[str], title: str, csv_text: str, rows: int, period: str, ref: str,
           extra: list[tuple[str, bytes]] | None = None) -> bool:
    from .regional import brand, fmt_dt, local_today, tz
    name = re.sub(r"[^A-Za-z0-9]+", "-", brand(db)["short"]).strip("-")
    base = f"{name}_{re.sub(r'[^A-Za-z0-9]+', '-', title).strip('-')}_{local_today(tz(db))}"
    files = [(base + ".csv", ("\ufeff" + csv_text).encode())] + [(f"{base}.{ext}", data) for ext, data in (extra or [])]
    return bool(queue(db, "report", recipients, {"report": title, "rows": rows, "generated_at": fmt_dt(datetime.utcnow(), tz(db)), "period": period},
                      files, ref=ref))


def json_safe(v):
    return json.loads(json.dumps(v, default=str))
