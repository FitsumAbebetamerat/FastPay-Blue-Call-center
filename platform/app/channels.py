"""Messaging channels: WhatsApp (Meta WhatsApp Business Platform, Cloud API), Telegram (bot) and email (a shared mailbox over IMAP).

Every message in or out becomes a ChannelMessage inside a Conversation (one thread with one customer on one channel). Agents answer
from the Inbox page; administrators connect the channels on System settings > Messaging channels.

  WhatsApp  in: Meta calls POST /api/channels/whatsapp/webhook (signed with the app secret; needs a public https address)
            out: POST {graph}/{phone_number_id}/messages. Free-form replies only within 24 hours of the customer's last message;
                 after that only approved templates (Meta's rule).
  Telegram  in: the jobs service long-polls getUpdates (no public address needed). out: sendMessage. Bots can only answer people
                who wrote first.
  Email     in: the jobs service reads unread mail in the mailbox (IMAP, TLS) every 30 seconds and marks it read.
            out: through the mail server on System settings > Email, from the shared mailbox address, threaded with In-Reply-To.

Outgoing messages are tried at once; if the provider can't be reached they are retried (1, 5, 15, 60 minutes) by the jobs service.
Secrets (WhatsApp access token and app secret, Telegram bot token, mailbox password) are stored encrypted like the email secrets.
"""
from __future__ import annotations

import email
import hashlib
import hmac
import html as _html
import imaplib
import logging
import mimetypes
import os
import re
import secrets as _secrets
import ssl
import uuid
from datetime import datetime, timedelta
from email import policy
from email.message import EmailMessage
from email.utils import formataddr, getaddresses, make_msgid, parseaddr
from pathlib import Path

import httpx
from sqlalchemy import func, or_, select, true
from sqlalchemy.orm import Session

from . import mailer, settings_store
from .models import ChannelMessage, Conversation, Customer

log = logging.getLogger("cc_channels")

NAMES = {"whatsapp": "WhatsApp", "telegram": "Telegram", "email": "Email"}
SECRET_FIELDS = {"whatsapp": ("access_token", "app_secret"), "telegram": ("bot_token",), "email": ("password",)}
BACKOFF_MIN = [1, 5, 15, 60]
MAX_ATTEMPTS = len(BACKOFF_MIN) + 1
MAX_TEXT = 4000
MAX_FILE = 16 * 1024 * 1024
WINDOW = timedelta(hours=24)
TAG_RE = re.compile(r"\[#([0-9a-f]{8})\]")


def wa_base() -> str:
    return os.environ.get("CC_WHATSAPP_API_BASE", "https://graph.facebook.com/v21.0").rstrip("/")


def tg_base() -> str:
    return os.environ.get("CC_TELEGRAM_API_BASE", "https://api.telegram.org").rstrip("/")


class Invalid(ValueError):
    pass


class SendError(Exception):
    def __init__(self, why: str, retry: bool):
        super().__init__(why)
        self.why, self.retry = why, retry


# ------------------------------------------------------------------ settings
def cfg(db: Session) -> dict:
    c = settings_store.get(db, "channels")
    for k, v in settings_store.DEFAULTS["channels"].items():          # nested defaults for installs that saved an older shape
        if isinstance(v, dict):
            c[k] = {**v, **(c.get(k) or {})}
    return c


def public_cfg(db: Session) -> dict:
    c = cfg(db)
    out = {}
    for ch, v in c.items():
        if not isinstance(v, dict):
            out[ch] = v
            continue
        out[ch] = {k: x for k, x in v.items() if k != "secrets"}
        if ch in SECRET_FIELDS:
            out[ch]["secrets_set"] = {k: bool((v.get("secrets") or {}).get(k)) for k in SECRET_FIELDS[ch]}
    return out


def _secret(c: dict, ch: str, key: str) -> str:
    tok = (c[ch].get("secrets") or {}).get(key)
    if not tok:
        raise SendError(f"{NAMES[ch]}: the {key.replace('_', ' ')} isn't set (System settings > Messaging channels).", False)
    return mailer.unseal(tok)


def validate(db: Session, value: dict) -> dict:
    """Check an administrator's changes; secrets left empty keep the saved ones."""
    old = cfg(db)
    new = {k: (dict(v) if isinstance(v, dict) else v) for k, v in old.items()}

    def secrets_for(ch, v):
        sec = dict(old[ch].get("secrets") or {})
        for k in SECRET_FIELDS[ch]:
            if (v.get(k) or "").strip():
                sec[k] = mailer.seal(v[k].strip())
            if v.get("clear_" + k):
                sec.pop(k, None)
        return sec

    if "whatsapp" in value:
        v, w = value["whatsapp"] or {}, new["whatsapp"]
        w["enabled"] = bool(v.get("enabled"))
        for k in ("phone_number_id", "business_account_id"):
            x = str(v.get(k, w.get(k)) or "").strip()
            if x and not re.fullmatch(r"\d{5,30}", x):
                raise Invalid(f"WhatsApp {k.replace('_', ' ')}: digits only, as shown in Meta's WhatsApp Manager.")
            w[k] = x
        w["display_number"] = re.sub(r"[^\d+ ]", "", str(v.get("display_number", w.get("display_number")) or ""))[:30]
        tok = str(v.get("verify_token", w.get("verify_token")) or "").strip()
        if v.get("new_verify_token") or not tok:
            tok = _secrets.token_urlsafe(24)
        if not re.fullmatch(r"[A-Za-z0-9_-]{16,80}", tok):
            raise Invalid("WhatsApp verify token: 16-80 letters, digits, - or _.")
        w["verify_token"] = tok
        tpls = []
        for t in (v.get("templates", w.get("templates")) or [])[:50]:
            name, lang, body = str(t.get("name", "")).strip(), str(t.get("language", "en_US")).strip(), str(t.get("body", "")).strip()
            if not name:
                continue
            if not re.fullmatch(r"[a-z0-9_]{1,512}", name):
                raise Invalid(f"WhatsApp template “{name}”: use the template's exact name in Meta (lower case, digits, _).")
            if not re.fullmatch(r"[a-z]{2,3}(_[A-Z]{2})?", lang):
                raise Invalid(f"WhatsApp template “{name}”: language code like en_US, en, am, ar, fr.")
            n = len(set(re.findall(r"\{\{(\d+)\}\}", body)))
            tpls.append({"name": name, "language": lang, "body": body[:1024], "params": n})
        w["templates"] = tpls
        w["secrets"] = secrets_for("whatsapp", v)
        if w["enabled"] and not (w["phone_number_id"] and {"access_token", "app_secret"} <= set(w["secrets"])):
            raise Invalid("To switch WhatsApp on, enter the phone number ID, the access token and the app secret.")
    if "telegram" in value:
        v, t = value["telegram"] or {}, new["telegram"]
        t["enabled"] = bool(v.get("enabled"))
        if (v.get("bot_token") or "").strip() and not re.fullmatch(r"\d{5,12}:[A-Za-z0-9_-]{30,60}", v["bot_token"].strip()):
            raise Invalid("Telegram bot token: paste it exactly as @BotFather gave it (numbers, a colon, then letters).")
        t["secrets"] = secrets_for("telegram", v)
        if "bot_token" in t["secrets"] and (v.get("bot_token") or "").strip():
            t["bot_username"] = ""                    # refreshed by the next connection test
        if t["enabled"] and "bot_token" not in t["secrets"]:
            raise Invalid("To switch Telegram on, enter the bot token from @BotFather.")
    if "email" in value:
        v, e = value["email"] or {}, new["email"]
        e["enabled"] = bool(v.get("enabled"))
        addr = str(v.get("address", e.get("address")) or "").strip()
        if addr and not mailer.EMAIL_RE.match(addr):
            raise Invalid("Shared mailbox address: not a valid email address.")
        e["address"] = addr
        e["name"] = str(v.get("name", e.get("name")) or "").strip()[:80]
        host = str(v.get("imap_host", e.get("imap_host")) or "").strip()
        if host and not mailer.HOST_RE.match(host):
            raise Invalid("IMAP server: a host name such as outlook.office365.com or imap.gmail.com.")
        e["imap_host"] = host
        try:
            e["imap_port"] = int(v.get("imap_port", e.get("imap_port")) or 993)
        except (TypeError, ValueError):
            raise Invalid("IMAP port: a number, usually 993.")
        if not 1 <= e["imap_port"] <= 65535:
            raise Invalid("IMAP port: 1-65535, usually 993.")
        e["imap_security"] = v.get("imap_security", e.get("imap_security")) if v.get("imap_security", e.get("imap_security")) in ("tls", "starttls") else "tls"
        e["auth"] = v.get("auth", e.get("auth")) if v.get("auth", e.get("auth")) in ("password", "system") else "password"
        e["username"] = str(v.get("username", e.get("username")) or "").strip()[:254]
        e["folder"] = (str(v.get("folder", e.get("folder")) or "INBOX").strip() or "INBOX")[:100]
        e["secrets"] = secrets_for("email", v)
        if e["enabled"]:
            if not (addr and host):
                raise Invalid("To switch the email channel on, enter the shared mailbox address and its IMAP server.")
            if e["auth"] == "password" and not (e["username"] and "password" in e["secrets"]):
                raise Invalid("Email channel: enter the mailbox username and password (or choose “Same sign-in as System settings > Email”).")
            if not mailer.cfg(db)["enabled"]:
                raise Invalid("Replies go out through System settings > Email: switch that on first.")
    if "general" in value:
        v, g = value["general"] or {}, new["general"]
        g["auto_reply"] = bool(v.get("auto_reply"))
        g["auto_reply_text"] = str(v.get("auto_reply_text", g.get("auto_reply_text")) or "").strip()[:1000]
        qr = []
        for q in (v.get("quick_replies", g.get("quick_replies")) or [])[:60]:
            title, text = str(q.get("title", "")).strip()[:60], str(q.get("text", "")).strip()[:MAX_TEXT]
            if title and text:
                qr.append({"title": title, "text": text})
        g["quick_replies"] = qr
    return new


# ------------------------------------------------------------------ helpers
def storage(mid: str) -> Path:
    p = Path(os.environ.get("CC_STORAGE_DIR", "./storage")) / "channels" / mid
    p.mkdir(parents=True, exist_ok=True)
    return p


def _save_files(mid: str, files: list[tuple[str, bytes, str]]) -> list[dict]:
    out = []
    for name, data, ctype in files:
        if not data:
            continue
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", name or "file")[:80].strip("._") or "file"
        if len(data) > MAX_FILE:
            out.append({"name": safe, "size": len(data), "type": ctype, "skipped": "too large"})
            continue
        (storage(mid) / safe).write_bytes(data)
        out.append({"name": safe, "size": len(data), "type": ctype or mimetypes.guess_type(safe)[0] or "application/octet-stream"})
    return out


def digits(p: str | None) -> str:
    return "".join(ch for ch in (p or "") if ch.isdigit())


def match_customer(db: Session, channel: str, key: str) -> str | None:
    """WhatsApp numbers are matched to the customer record by phone number. Telegram and email are linked by the agent."""
    if channel != "whatsapp" or len(key) < 8:
        return None
    for c in db.scalars(select(Customer).where(Customer.phone.like("%" + key[-7:]))):
        if digits(c.phone) == key or digits(c.phone).endswith(key[-10:]):
            return c.id
    return None


def window(conv: Conversation, now: datetime | None = None) -> dict:
    """WhatsApp's 24-hour customer service window."""
    if conv.channel != "whatsapp":
        return {"applies": False, "open": True}
    now = now or datetime.utcnow()
    closes = conv.last_inbound_at + WINDOW if conv.last_inbound_at else None
    return {"applies": True, "open": bool(closes and closes > now), "closes_at": closes.isoformat() + "Z" if closes else None}


# ------------------------------------------------------------------ incoming
def receive(db: Session, channel: str, key: str, body: str, *, name: str | None = None, handle: str | None = None,
            files: list[tuple[str, bytes, str]] | None = None, external_id: str | None = None, subject: str | None = None,
            thread: str | None = None, when: datetime | None = None) -> ChannelMessage | None:
    """Store one incoming message in the right conversation. Returns None for a message already stored."""
    if external_id and db.scalar(select(ChannelMessage.id).where(ChannelMessage.external_id == external_id)):
        return None
    now = datetime.utcnow()
    conv = db.get(Conversation, thread) if thread else None
    if conv is None or conv.channel != channel:
        conv = db.scalar(select(Conversation).where(Conversation.channel == channel, Conversation.contact_key == key,
                                                    Conversation.status != "closed").order_by(Conversation.last_message_at.desc()))
    new = conv is None or conv.status == "closed"
    if new:
        prev = db.scalar(select(Conversation).where(Conversation.channel == channel, Conversation.contact_key == key)
                         .order_by(Conversation.last_message_at.desc()))
        conv = Conversation(id=uuid.uuid4().hex, channel=channel, contact_key=key, contact_name=name or (prev.contact_name if prev else None),
                            contact_handle=handle or (prev.contact_handle if prev else key), status="open", unread=0, created_at=now,
                            customer_id=(prev.customer_id if prev and prev.customer_id else match_customer(db, channel, key)),
                            subject=(subject or "")[:250] or None, last_message_at=now,
                            assigned_to=(prev.assigned_to if prev and prev.closed_at and now - prev.closed_at < timedelta(days=7) else None))
        db.add(conv)
    if name:
        conv.contact_name = name[:120]
    if handle:
        conv.contact_handle = handle[:254]
    mid = uuid.uuid4().hex
    m = ChannelMessage(id=mid, conversation_id=conv.id, direction="in", body=(body or "")[:20000], status="received",
                       external_id=(external_id or None) and external_id[:250], created_at=when or now, attempts=0,
                       attachments=_save_files(mid, files or []) or None)
    db.add(m)
    conv.unread = (conv.unread or 0) + 1
    conv.last_message_at = now
    conv.last_inbound_at = now
    if conv.status == "pending":
        conv.status = "open"
    db.flush()
    g = cfg(db)["general"]
    if new and g.get("auto_reply") and g.get("auto_reply_text"):
        try:
            send(db, conv, None, g["auto_reply_text"], auto=True)
        except Invalid:
            pass
    return m


# ------------------------------------------------------------------ outgoing
def send(db: Session, conv: Conversation, user, text: str = "", *, template: str | None = None, params: list[str] | None = None,
         auto: bool = False) -> ChannelMessage:
    """Queue a reply and try it at once. Raises Invalid for something the agent must change."""
    c = cfg(db)
    if not c[conv.channel].get("enabled"):
        raise Invalid(f"{NAMES[conv.channel]} is switched off (System settings > Messaging channels).")
    text = (text or "").strip()
    tpl = None
    if template:
        if conv.channel != "whatsapp":
            raise Invalid("Templates are only for WhatsApp.")
        tpl = next((t for t in c["whatsapp"]["templates"] if t["name"] == template), None)
        if not tpl:
            raise Invalid("That template isn't on the approved list (System settings > Messaging channels).")
        params = [str(p).strip()[:500] for p in (params or [])]
        if len(params) != tpl["params"] or not all(params):
            raise Invalid(f"Fill in all {tpl['params']} value(s) of the template.")
        text = re.sub(r"\{\{(\d+)\}\}", lambda mm: params[int(mm.group(1)) - 1] if 0 < int(mm.group(1)) <= len(params) else mm.group(0), tpl["body"])
    else:
        if not text:
            raise Invalid("Write a message first.")
        if len(text) > MAX_TEXT:
            raise Invalid(f"Messages can be up to {MAX_TEXT} characters.")
        if conv.channel == "whatsapp" and not window(conv)["open"]:
            raise Invalid("More than 24 hours since the customer's last WhatsApp message: WhatsApp only allows an approved template now.")
    now = datetime.utcnow()
    m = ChannelMessage(id=uuid.uuid4().hex, conversation_id=conv.id, direction="out", body=text, author=(user.username if user else "auto-reply"),
                       template=template, status="queued", attempts=0, next_attempt_at=now, created_at=now,
                       attachments=[{"params": params}] if template else None)
    db.add(m)
    conv.last_message_at = now
    if user and conv.status != "closed":
        conv.status = "pending" if conv.status == "open" else conv.status
    if user and not conv.assigned_to and user.role == "agent":
        conv.assigned_to = user.username
    if conv.status == "closed":
        conv.status, conv.closed_at = "pending", None
    db.flush()
    attempt(db, c, conv, m, now)
    return m


def attempt(db: Session, c: dict, conv: Conversation, m: ChannelMessage, now: datetime | None = None) -> None:
    now = now or datetime.utcnow()
    m.attempts = (m.attempts or 0) + 1
    try:
        m.external_id = {"whatsapp": _wa_send, "telegram": _tg_send, "email": _em_send}[conv.channel](db, c, conv, m)
        m.status, m.sent_at, m.error, m.next_attempt_at = "sent", datetime.utcnow(), None, None
    except SendError as e:
        m.error = e.why[:300]
        if e.retry and m.attempts < MAX_ATTEMPTS:
            m.next_attempt_at = now + timedelta(minutes=BACKOFF_MIN[m.attempts - 1])
        else:
            m.status, m.next_attempt_at = "failed", None
    except Exception as e:  # noqa: BLE001 - recorded on the message
        log.exception("channel send failed")
        m.error = str(e)[:300]
        m.status, m.next_attempt_at = "failed", None


def process(db: Session, now: datetime | None = None) -> dict:
    """Retry outgoing messages that are due. Run by the jobs service."""
    now = now or datetime.utcnow()
    c = cfg(db)
    due = list(db.scalars(select(ChannelMessage).where(ChannelMessage.status == "queued", ChannelMessage.next_attempt_at <= now)
                          .order_by(ChannelMessage.created_at).limit(50)))
    sent = failed = 0
    for m in due:
        conv = db.get(Conversation, m.conversation_id)
        if not c[conv.channel].get("enabled"):
            continue
        attempt(db, c, conv, m, now)
        sent += m.status == "sent"
        failed += m.status == "failed"
        db.commit()
    return {"sent": sent, "failed": failed}


def _http_error(ch: str, e: Exception) -> SendError:
    if isinstance(e, httpx.TimeoutException):
        return SendError(f"{NAMES[ch]} didn't answer in time; trying again.", True)
    return SendError(f"Couldn't reach {NAMES[ch]} ({type(e).__name__}); trying again.", True)


# ---- WhatsApp
WA_ERRORS = {131047: "More than 24 hours since the customer's last message: only an approved template can be sent now.",
             131026: "WhatsApp couldn't deliver to this number (not on WhatsApp, or the customer hasn't accepted the latest terms).",
             131051: "WhatsApp doesn't support this kind of message.", 132000: "The template's values don't match the approved template.",
             132001: "That template doesn't exist in this language in Meta (check its name and language).",
             190: "Meta refused the access token: it expired or was revoked. Enter a new one (a System User token doesn't expire).",
             131056: "Too many messages to this customer in a short time; trying again.", 130429: "WhatsApp's rate limit was reached; trying again."}


def _wa_raise(r: httpx.Response):
    try:
        err = r.json().get("error") or {}
    except ValueError:
        err = {}
    code = err.get("code")
    sub = (err.get("error_data") or {}).get("details") or err.get("message") or r.text[:200]
    retry = r.status_code >= 500 or r.status_code == 429 or code in (131056, 130429, 131000, 2)
    raise SendError(WA_ERRORS.get(code, f"WhatsApp answered {r.status_code}: {sub}")[:300], retry)


def _wa_send(db: Session, c: dict, conv: Conversation, m: ChannelMessage) -> str:
    w = c["whatsapp"]
    body = {"messaging_product": "whatsapp", "recipient_type": "individual", "to": conv.contact_key}
    if m.template:
        tpl = next((t for t in w["templates"] if t["name"] == m.template), None) or {"language": "en_US"}
        params = (m.attachments or [{}])[0].get("params") or []
        body |= {"type": "template", "template": {"name": m.template, "language": {"code": tpl["language"]},
                                                  "components": [{"type": "body", "parameters": [{"type": "text", "text": p} for p in params]}] if params else []}}
    else:
        body |= {"type": "text", "text": {"preview_url": False, "body": m.body}}
    try:
        r = httpx.post(f"{wa_base()}/{w['phone_number_id']}/messages", json=body, timeout=20,
                       headers={"Authorization": "Bearer " + _secret(c, "whatsapp", "access_token")})
    except httpx.HTTPError as e:
        raise _http_error("whatsapp", e)
    if r.status_code != 200:
        _wa_raise(r)
    return "wa:" + r.json()["messages"][0]["id"]


def wa_signature_ok(db: Session, raw: bytes, header: str | None) -> bool:
    c = cfg(db)
    try:
        secret = _secret(c, "whatsapp", "app_secret")
    except SendError:
        return False
    want = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return bool(header) and hmac.compare_digest(want, header)


def _wa_media(c: dict, media_id: str) -> tuple[bytes, str] | None:
    tok = _secret(c, "whatsapp", "access_token")
    h = {"Authorization": "Bearer " + tok}
    meta = httpx.get(f"{wa_base()}/{media_id}", headers=h, timeout=15)
    meta.raise_for_status()
    j = meta.json()
    if int(j.get("file_size") or 0) > MAX_FILE:
        return None
    data = httpx.get(j["url"], headers=h, timeout=30)
    data.raise_for_status()
    return data.content, j.get("mime_type") or "application/octet-stream"


def wa_webhook(db: Session, payload: dict) -> dict:
    """Messages and delivery statuses from Meta."""
    c = cfg(db)
    got = st = 0
    for entry in payload.get("entry") or []:
        for change in entry.get("changes") or []:
            v = change.get("value") or {}
            if (v.get("metadata") or {}).get("phone_number_id") not in (None, c["whatsapp"]["phone_number_id"]):
                continue                                                    # another number on the same app
            names = {x.get("wa_id"): (x.get("profile") or {}).get("name") for x in v.get("contacts") or []}
            for msg in v.get("messages") or []:
                frm, typ = digits(msg.get("from")), msg.get("type")
                text, files = "", []
                if typ == "text":
                    text = (msg.get("text") or {}).get("body", "")
                elif typ in ("image", "document", "audio", "video", "sticker"):
                    part = msg.get(typ) or {}
                    text = part.get("caption") or ""
                    try:
                        got_media = _wa_media(c, part["id"])
                        if got_media:
                            ext = mimetypes.guess_extension((got_media[1] or "").split(";")[0]) or ""
                            files.append((part.get("filename") or f"{typ}{ext}", got_media[0], got_media[1]))
                        else:
                            text += f"\n({typ} too large to download)"
                    except Exception:  # noqa: BLE001
                        log.exception("WhatsApp media download failed")
                        text += f"\n(The customer sent a {typ}; it couldn't be downloaded.)"
                elif typ == "location":
                    loc = msg.get("location") or {}
                    text = f"Location: {loc.get('name') or ''} {loc.get('address') or ''} ({loc.get('latitude')}, {loc.get('longitude')})".strip()
                elif typ == "button":
                    text = (msg.get("button") or {}).get("text", "")
                elif typ == "interactive":
                    it = msg.get("interactive") or {}
                    text = ((it.get("button_reply") or it.get("list_reply") or {}).get("title")) or "(interactive reply)"
                elif typ == "contacts":
                    text = "Shared contact: " + ", ".join((x.get("name") or {}).get("formatted_name", "") for x in msg.get("contacts") or [])
                else:
                    text = f"(A {typ or 'message'} WhatsApp can't show here.)"
                when = datetime.utcfromtimestamp(int(msg["timestamp"])) if str(msg.get("timestamp", "")).isdigit() else None
                if receive(db, "whatsapp", frm, text, name=names.get(msg.get("from")), handle="+" + frm, files=files,
                           external_id="wa:" + msg.get("id", uuid.uuid4().hex), when=when):
                    got += 1
            for s in v.get("statuses") or []:
                m = db.scalar(select(ChannelMessage).where(ChannelMessage.external_id == "wa:" + str(s.get("id"))))
                if not m:
                    continue
                order = ["queued", "sent", "delivered", "read"]
                new = s.get("status")
                if new == "failed":
                    errs = s.get("errors") or [{}]
                    m.status = "failed"
                    m.error = WA_ERRORS.get(errs[0].get("code"), errs[0].get("title") or "WhatsApp couldn't deliver it.")[:300]
                elif new in order and (m.status not in order or order.index(new) > order.index(m.status)):
                    m.status = new
                st += 1
    db.commit()
    return {"messages": got, "statuses": st}


# ---- Telegram
def _tg(c: dict, method: str, timeout: float = 20, **params) -> dict:
    url = f"{tg_base()}/bot{_secret(c, 'telegram', 'bot_token')}/{method}"
    try:
        r = httpx.post(url, json=params, timeout=timeout)
    except httpx.HTTPError as e:
        raise _http_error("telegram", e)
    try:
        j = r.json()
    except ValueError:
        raise SendError(f"Telegram answered {r.status_code}.", r.status_code >= 500)
    if not j.get("ok"):
        d = j.get("description", "")
        if r.status_code == 401:
            raise SendError("Telegram refused the bot token: check it with @BotFather (it may have been revoked).", False)
        if r.status_code == 403:
            raise SendError("The customer blocked the bot or never started it: Telegram bots can only reply to people who wrote first.", False)
        if r.status_code == 409:
            raise SendError("Another program is reading this bot's messages (a webhook or a second server). Remove the webhook or stop the other program.", True)
        raise SendError(f"Telegram: {d or r.status_code}"[:300], r.status_code >= 500 or r.status_code == 429)
    return j["result"]


def _tg_send(db: Session, c: dict, conv: Conversation, m: ChannelMessage) -> str:
    res = _tg(c, "sendMessage", chat_id=int(conv.contact_key) if conv.contact_key.lstrip("-").isdigit() else conv.contact_key, text=m.body)
    return f"tg:{conv.contact_key}:{res['message_id']}:out"


def _tg_file(c: dict, file_id: str) -> bytes | None:
    f = _tg(c, "getFile", file_id=file_id)
    if int(f.get("file_size") or 0) > MAX_FILE or not f.get("file_path"):
        return None
    r = httpx.get(f"{tg_base()}/file/bot{_secret(c, 'telegram', 'bot_token')}/{f['file_path']}", timeout=30)
    r.raise_for_status()
    return r.content


def telegram_poll(db: Session, timeout: int = 0) -> dict:
    """Read new Telegram messages (long poll up to `timeout` seconds). Private chats only; groups are ignored."""
    c = cfg(db)
    if not c["telegram"].get("enabled"):
        return {"messages": 0}
    state = settings_store.get(db, "channels_state")
    offset = int(state.get("telegram_offset") or 0)
    updates = _tg_updates(c, offset, timeout)
    got = 0
    for u in updates:
        offset = max(offset, int(u["update_id"]) + 1)
        msg = u.get("message")
        if not msg or (msg.get("chat") or {}).get("type") != "private":
            continue
        frm = msg.get("from") or {}
        name = " ".join(x for x in (frm.get("first_name"), frm.get("last_name")) if x) or None
        text, files = msg.get("text") or msg.get("caption") or "", []
        if text.strip() == "/start":
            text = "(Started a chat with the bot)"
        for kind in ("document", "photo", "voice", "audio", "video"):
            part = msg.get(kind)
            if not part:
                continue
            if kind == "photo":
                part = part[-1]                                     # largest size
            try:
                data = _tg_file(c, part["file_id"])
                if data:
                    fname = part.get("file_name") or {"photo": "photo.jpg", "voice": "voice.ogg", "audio": "audio.mp3", "video": "video.mp4"}.get(kind, "file")
                    files.append((fname, data, part.get("mime_type") or mimetypes.guess_type(fname)[0] or "application/octet-stream"))
                else:
                    text += f"\n({kind} too large to download)"
            except Exception:  # noqa: BLE001
                log.exception("Telegram file download failed")
                text += f"\n(The customer sent a {kind}; it couldn't be downloaded.)"
        if msg.get("contact"):
            ct = msg["contact"]
            text = f"Shared phone number: +{digits(ct.get('phone_number'))} {ct.get('first_name') or ''}".strip()
        chat = str(msg["chat"]["id"])
        if receive(db, "telegram", chat, text, name=name, handle=("@" + frm["username"]) if frm.get("username") else name,
                   files=files, external_id=f"tg:{chat}:{msg['message_id']}", when=datetime.utcfromtimestamp(msg["date"]) if msg.get("date") else None):
            got += 1
    if updates:
        settings_store.put(db, "channels_state", {"telegram_offset": offset}, "system")
    db.commit()
    return {"messages": got}


def _tg_updates(c: dict, offset: int, timeout: int) -> list:
    url = f"{tg_base()}/bot{_secret(c, 'telegram', 'bot_token')}/getUpdates"
    try:
        r = httpx.post(url, json={"offset": offset, "timeout": timeout, "allowed_updates": ["message"]}, timeout=timeout + 15)
    except httpx.HTTPError as e:
        raise _http_error("telegram", e)
    j = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    if not j.get("ok"):
        if r.status_code == 409:
            raise SendError("Telegram: this bot has a webhook set or another program reads its messages. Remove the webhook "
                            "(open https://api.telegram.org/bot<token>/deleteWebhook) and stop the other program.", True)
        if r.status_code == 401:
            raise SendError("Telegram refused the bot token.", False)
        raise SendError(f"Telegram answered {r.status_code}: {j.get('description', '')}"[:300], True)
    return j["result"]


# ---- email (shared mailbox)
def _imap(c: dict, db: Session) -> imaplib.IMAP4:
    e = c["email"]
    ctx = ssl.create_default_context()
    if os.environ.get("CC_SMTP_TEST_CA"):                      # tests only
        ctx.load_verify_locations(os.environ["CC_SMTP_TEST_CA"])
    if e["imap_security"] == "tls":
        im = imaplib.IMAP4_SSL(e["imap_host"], e["imap_port"], ssl_context=ctx, timeout=30)
    else:
        im = imaplib.IMAP4(e["imap_host"], e["imap_port"], timeout=30)
        im.starttls(ssl_context=ctx)
    if e["auth"] == "system":
        sc = mailer.cfg(db)
        if sc["auth"] == "oauth2":
            tok = mailer._token(sc)
            im.authenticate("XOAUTH2", lambda _: f"user={sc['username']}\x01auth=Bearer {tok}\x01\x01".encode())
        else:
            im.login(sc["username"], mailer.unseal(sc["secrets"]["password"]))
    else:
        im.login(e["username"], _secret(c, "email", "password"))
    return im


def _text_of(msg) -> tuple[str, list[tuple[str, bytes, str]]]:
    plain, html_part, files = None, None, []
    for part in msg.walk():
        if part.is_multipart():
            continue
        disp = part.get_content_disposition()
        ctype = part.get_content_type()
        if disp == "attachment" or (disp == "inline" and part.get_filename()):
            files.append((part.get_filename() or "attachment", part.get_payload(decode=True) or b"", ctype))
        elif ctype == "text/plain" and plain is None:
            plain = part.get_content()
        elif ctype == "text/html" and html_part is None:
            html_part = part.get_content()
    if plain is None and html_part:
        t = re.sub(r"(?is)<(script|style).*?</\1>", "", html_part)
        t = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>", "\n", t)
        plain = _html.unescape(re.sub(r"<[^>]+>", "", t))
    return strip_quote(plain or ""), files


def strip_quote(t: str) -> str:
    """Keep the new part of a reply: cut at the quoted earlier message."""
    lines = t.replace("\r\n", "\n").split("\n")
    out = []
    for ln in lines:
        s = ln.strip()
        if re.match(r"^On .{5,200} wrote:$", s) or re.match(r"^-{2,}\s*Original Message\s*-{2,}$", s, re.I) or \
           re.match(r"^From: .+", s) and out and not out[-1].strip() or s.startswith("________________"):
            break
        out.append(ln)
    while out and (not out[-1].strip() or out[-1].lstrip().startswith(">")):
        out.pop()
    text = "\n".join(x for x in out if not x.lstrip().startswith(">") or not x.strip())
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def email_poll(db: Session, limit: int = 50) -> dict:
    c = cfg(db)
    e = c["email"]
    if not e.get("enabled"):
        return {"messages": 0}
    me = e["address"].lower()
    im = _imap(c, db)
    got = skipped = 0
    try:
        typ, _ = im.select(_q(e["folder"]))
        if typ != "OK":
            raise SendError(f"The mailbox has no folder “{e['folder']}”.", False)
        typ, data = im.uid("SEARCH", None, "UNSEEN")
        uids = (data[0] or b"").split()[:limit]
        for uid in uids:
            typ, parts = im.uid("FETCH", uid, "(BODY.PEEK[])")
            raw = next((p[1] for p in parts if isinstance(p, tuple)), None)
            if raw is None:
                continue
            msg = email.message_from_bytes(raw, policy=policy.default)
            name, addr = parseaddr(str(msg.get("From", "")))
            addr = addr.lower()
            auto = (msg.get("Auto-Submitted", "no").lower() != "no" or (msg.get("Precedence", "").lower() in ("bulk", "junk", "list"))
                    or msg.get("List-Id") or addr == me or not mailer.EMAIL_RE.match(addr or "x")
                    or re.match(r"^(mailer-daemon|postmaster|no-?reply)@", addr or ""))
            if auto:
                skipped += 1
            else:
                body, files = _text_of(msg)
                refs = re.findall(r"<[^>]+>", f"{msg.get('In-Reply-To', '')} {msg.get('References', '')}")
                thread = None
                if refs:
                    hit = db.scalar(select(ChannelMessage.conversation_id).where(ChannelMessage.external_id.in_(["em:" + r for r in refs])))
                    thread = hit
                tag = TAG_RE.search(str(msg.get("Subject", "")))
                if not thread and tag:
                    thread = db.scalar(select(Conversation.id).where(Conversation.id.like(tag.group(1) + "%"), Conversation.channel == "email"))
                subj = TAG_RE.sub("", str(msg.get("Subject", ""))).strip()
                mid = str(msg.get("Message-ID") or "").strip() or f"<{uuid.uuid4().hex}@no-id>"
                if receive(db, "email", addr, body or "(no text)", name=name or None, handle=addr, files=files,
                           external_id="em:" + mid, subject=subj, thread=thread):
                    got += 1
            db.commit()
            im.uid("STORE", uid, "+FLAGS", r"(\Seen)")
    finally:
        try:
            im.logout()
        except Exception:  # noqa: BLE001
            pass
    return {"messages": got, "skipped": skipped}


def _q(folder: str) -> str:
    return '"' + folder.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _em_send(db: Session, c: dict, conv: Conversation, m: ChannelMessage) -> str:
    sc = mailer.cfg(db)
    if not sc["enabled"]:
        raise SendError("System settings > Email is off: replies by email go out through it.", False)
    e = c["email"]
    from .regional import brand
    msg = EmailMessage()
    msg["From"] = formataddr((e.get("name") or brand(db)["name"], e["address"]))
    msg["To"] = formataddr((conv.contact_name or "", conv.contact_key))
    msg["Reply-To"] = e["address"]
    subj = conv.subject or "Your message"
    msg["Subject"] = (subj if subj.lower().startswith("re:") else "Re: " + subj) + f" [#{conv.id[:8]}]"
    mid = make_msgid(idstring=m.id[:12], domain=e["address"].split("@")[1])
    msg["Message-ID"] = mid
    refs = [x.external_id[3:] for x in db.scalars(select(ChannelMessage).where(ChannelMessage.conversation_id == conv.id,
                                                                               ChannelMessage.external_id.like("em:%"))
                                                  .order_by(ChannelMessage.created_at)) if x.external_id]
    if refs:
        msg["In-Reply-To"] = refs[-1]
        msg["References"] = " ".join(refs[-10:])
    if m.author == "auto-reply":
        msg["Auto-Submitted"] = "auto-replied"               # other systems' auto-replies don't answer it (no mail loops)
    msg.set_content(m.body)
    try:
        s = mailer._connect(sc)
        try:
            s.send_message(msg, from_addr=e["address"], to_addrs=[conv.contact_key])
        finally:
            try:
                s.quit()
            except Exception:  # noqa: BLE001
                pass
    except Exception as ex:  # noqa: BLE001
        why, retry = mailer._plain_error(ex)
        raise SendError(why, retry)
    return "em:" + mid


# ------------------------------------------------------------------ connection tests
def test(db: Session, channel: str) -> dict:
    c = cfg(db)
    try:
        if channel == "whatsapp":
            w = c["whatsapp"]
            if not w["phone_number_id"]:
                return {"ok": False, "detail": "Enter the phone number ID first."}
            r = httpx.get(f"{wa_base()}/{w['phone_number_id']}", params={"fields": "display_phone_number,verified_name,quality_rating"},
                          headers={"Authorization": "Bearer " + _secret(c, "whatsapp", "access_token")}, timeout=15)
            if r.status_code != 200:
                _wa_raise(r)
            j = r.json()
            return {"ok": True, "detail": f"Connected to WhatsApp number {j.get('display_phone_number', '?')} ({j.get('verified_name', '')}), "
                                          f"quality {j.get('quality_rating', 'unknown').lower()}. Incoming messages arrive once the callback URL and verify token are set in Meta."}
        if channel == "telegram":
            me = _tg(c, "getMe")
            hook = _tg(c, "getWebhookInfo")
            settings_store.put(db, "channels", {"telegram": {**c["telegram"], "bot_username": me.get("username", "")}}, "system")
            db.commit()
            warn = f" Warning: a webhook is set ({hook['url']}); remove it so this system can read messages." if hook.get("url") else ""
            return {"ok": not warn, "detail": f"Connected as @{me.get('username')} ({me.get('first_name')}). Customers find you at https://t.me/{me.get('username')}.{warn}"}
        if channel == "email":
            e = c["email"]
            if not e["imap_host"]:
                return {"ok": False, "detail": "Enter the IMAP server first."}
            im = _imap(c, db)
            try:
                typ, data = im.select(_q(e["folder"]), readonly=True)
                if typ != "OK":
                    return {"ok": False, "detail": f"Signed in, but there is no folder “{e['folder']}”."}
                typ, unseen = im.search(None, "UNSEEN")
                n = len((unseen[0] or b"").split())
            finally:
                try:
                    im.logout()
                except Exception:  # noqa: BLE001
                    pass
            extra = "" if mailer.cfg(db)["enabled"] else " Replies need System settings > Email switched on."
            return {"ok": True, "detail": f"Signed in to {e['imap_host']}: {int(data[0] or 0)} messages in {e['folder']}, {n} unread.{extra}"}
    except SendError as e:
        return {"ok": False, "detail": e.why}
    except imaplib.IMAP4.error as e:
        return {"ok": False, "detail": f"The mail server refused the sign-in: {str(e)[:200]}"}
    except ssl.SSLError as e:
        return {"ok": False, "detail": f"Encryption failed ({e.reason}): port 993 is TLS, 143 is STARTTLS."}
    except (OSError, httpx.HTTPError) as e:
        return {"ok": False, "detail": f"Couldn't reach it: {e}"[:300]}
    return {"ok": False, "detail": "Unknown channel."}


# ------------------------------------------------------------------ views
def counts(db: Session, user) -> dict:
    base = select(func.count()).select_from(Conversation)
    out = {"unassigned": db.scalar(base.where(Conversation.status != "closed", Conversation.assigned_to.is_(None))) or 0,
           "mine": db.scalar(base.where(Conversation.status != "closed", Conversation.assigned_to == user.username)) or 0,
           "mine_unread": db.scalar(select(func.coalesce(func.sum(Conversation.unread), 0)).where(Conversation.status != "closed",
                                                                                                  Conversation.assigned_to == user.username)) or 0}
    if user.role != "agent":
        out["all"] = db.scalar(base.where(Conversation.status != "closed")) or 0
    return out


def visible(user):
    """Agents see conversations nobody has taken and their own; supervisors, managers and administrators see all."""
    if user.role == "agent":
        return or_(Conversation.assigned_to.is_(None), Conversation.assigned_to == user.username)
    return true()
