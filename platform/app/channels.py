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
import shutil
import socket
import ssl
import subprocess
import tempfile
import uuid
from datetime import datetime, timedelta
from email import policy
from email.message import EmailMessage
from email.utils import formataddr, getaddresses, make_msgid, parseaddr
from pathlib import Path

import httpx
from sqlalchemy import func, or_, select, true
from sqlalchemy.orm import Session

from . import mailer, problems, settings_store
from . import secrets_service as _sv
from .models import ChannelMessage, Conversation, Customer

log = logging.getLogger("cc_channels")

NAMES = {"whatsapp": "WhatsApp", "telegram": "Telegram", "email": "Email", "sms": "Text message (SMS)", "webchat": "Website chat", "appchat": "App chat"}
SECRET_FIELDS = {"whatsapp": ("access_token", "app_secret", "sip_password"), "telegram": ("bot_token",), "email": ("password",)}
PBX_SEALED = {"sip_password"}          # sealed with PHONE_SECRET (app/trunks.py) because the PBX must read it, not CC_SECRET_KEY
BACKOFF_MIN = [1, 5, 15, 60]
MAX_ATTEMPTS = len(BACKOFF_MIN) + 1
MAX_TEXT = 4000
MAX_FILE = 16 * 1024 * 1024
MAX_VOICE_SECONDS = 15 * 60
WA_IMAGE_MAX = 5 * 1024 * 1024
WA_IMAGE = {"image/jpeg", "image/png"}
WA_VIDEO = {"video/mp4", "video/3gpp"}
WA_AUDIO = {"audio/aac", "audio/mp4", "audio/mpeg", "audio/amr", "audio/ogg"}
WINDOW = timedelta(hours=24)
TAG_RE = re.compile(r"\[#([0-9a-f]{8})\]")


def wa_base() -> str:
    return os.environ.get("CC_WHATSAPP_API_BASE", "https://graph.facebook.com/v21.0").rstrip("/")


def tg_base() -> str:
    return os.environ.get("CC_TELEGRAM_API_BASE", "https://api.telegram.org").rstrip("/")


class Invalid(ValueError):
    pass


CH_CODE = {"whatsapp": "WA-SEND", "telegram": "TG-SEND"}


class SendError(Exception):
    def __init__(self, why: str, retry: bool):
        super().__init__(why)
        self.why, self.retry = why, retry


# ------------------------------------------------------------------ settings
def _sms_cfg(db: Session) -> dict:
    """8.6: text messages are a conversation channel too; on when an SMS provider is set up (System settings › Integrations)."""
    from . import sms
    return {"enabled": sms.ready(db) is None}


def cfg(db: Session) -> dict:
    c = settings_store.get(db, "channels")
    for k, v in settings_store.DEFAULTS["channels"].items():          # nested defaults for installs that saved an older shape
        if isinstance(v, dict):
            c[k] = {**v, **(c.get(k) or {})}
    out = c
    out = dict(out)
    out['sms'] = _sms_cfg(db)
    return out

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
    return _sv.unseal(f"channels/{ch}/{key.replace('_', '-')}", tok, mailer.unseal, purpose="channels")


def validate(db: Session, value: dict) -> dict:
    """Check an administrator's changes; secrets left empty keep the saved ones."""
    old = cfg(db)
    new = {k: (dict(v) if isinstance(v, dict) else v) for k, v in old.items()}

    def secrets_for(ch, v):
        sec = dict(old[ch].get("secrets") or {})
        for k in SECRET_FIELDS[ch]:
            if (v.get(k) or "").strip():
                if k in PBX_SEALED:
                    from .trunks import seal as pbx_seal
                    if re.search(r"[\r\n]", v[k]):
                        raise Invalid("The SIP password can't contain a line break.")
                    sec[k] = "p1." + pbx_seal(v[k].strip())
                else:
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
        # voice calls (Meta Calling API over SIP into this phone system)
        w["calls"] = bool(v.get("calls", w.get("calls")))
        bn = digits(v.get("business_number", w.get("business_number")) or w["display_number"])
        if bn and not 8 <= len(bn) <= 15:
            raise Invalid("WhatsApp business number: the full international number, e.g. +1 202 555 0100.")
        w["business_number"] = bn
        host = str(v.get("sip_host", w.get("sip_host")) or "").strip().lower()
        if host and not re.fullmatch(r"(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", host):
            raise Invalid("Phone system address for WhatsApp calls: the public host name of the phone server, e.g. pbx.fastpay.example (not an IP address).")
        w["sip_host"] = host
        try:
            w["sip_port"] = int(v.get("sip_port", w.get("sip_port")) or 5061)
        except (TypeError, ValueError):
            raise Invalid("SIP port: a number, usually 5061.")
        if w["sip_port"] != 5061:
            raise Invalid("SIP port: the phone system takes TLS calls on 5061; use 5061.")
        if w["calls"] and not (bn and host and "sip_password" in w["secrets"]):
            raise Invalid("To switch WhatsApp calls on, enter the business number, the phone system address and the SIP password from Meta "
                          "(or press “Get password from Meta”).")
        if w["calls"] and not w["enabled"]:
            raise Invalid("Switch WhatsApp on first: calls use the same WhatsApp number.")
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
    if "webchat" in value:
        v, w = value["webchat"] or {}, new["webchat"]
        w["enabled"] = bool(v.get("enabled"))
        origins = []
        for o in (v.get("allowed_origins", w.get("allowed_origins")) or [])[:20]:
            o = str(o).strip().rstrip("/")
            if not o:
                continue
            if not re.fullmatch(r"https://([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}(:\d{2,5})?", o.lower()):
                raise Invalid(f"Website address “{o}”: like https://www.fastpay.example (https, no path).")
            origins.append(o.lower())
        w["allowed_origins"] = origins
        for k, n in (("title", 60), ("greeting", 300), ("privacy_note", 500)):
            w[k] = str(v.get(k, w.get(k)) or "").strip()[:n]
        col = str(v.get("color", w.get("color")) or "#14213d").strip()
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", col):
            raise Invalid("Chat colour: like #14213d.")
        w["color"] = col
        w["ask_contact"] = bool(v.get("ask_contact", w.get("ask_contact", True)))
        if w["enabled"] and not origins:
            raise Invalid("Website chat: add the address of FastPay's website (only those pages may open the chat).")
    if "appchat" in value:
        new["appchat"] = {"enabled": bool((value["appchat"] or {}).get("enabled"))}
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
def storage(mid: str, tenant: str | None = None) -> Path:
    from .tenants import root
    p = root(tenant) / "channels" / mid
    p.mkdir(parents=True, exist_ok=True)
    return p


def _save_files(mid: str, files: list[tuple], tenant: str | None = None) -> list[dict]:
    """files: (name, bytes, content type[, extra dict such as {"voice": True, "seconds": 12}])."""
    out = []
    for f in files:
        name, data, ctype = f[0], f[1], f[2]
        extra = f[3] if len(f) > 3 else {}
        if not data:
            continue
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", name or "file")[:80].strip("._") or "file"
        if len(data) > MAX_FILE:
            out.append({"name": safe, "size": len(data), "type": ctype, "skipped": "too large"})
            continue
        (storage(mid, tenant) / safe).write_bytes(data)
        out.append({"name": safe, "size": len(data), "type": (ctype or mimetypes.guess_type(safe)[0] or "application/octet-stream").split(";")[0].strip(),
                    **extra})
    return out


# ------------------------------------------------------------------ voice messages
def ogg_seconds(data: bytes) -> int:
    """Length of an Ogg Opus file from the last page's granule position (48 kHz)."""
    i = data.rfind(b"OggS")
    if i < 0 or len(data) < i + 14:
        return 0
    return max(0, round(int.from_bytes(data[i + 6:i + 14], "little", signed=True) / 48000))


def to_voice(data: bytes) -> bytes:
    """Any recording (WebM/Opus from Chrome and Edge, Ogg from Firefox, MP4/AAC from Safari, WAV, MP3) to what WhatsApp and
    Telegram play as a voice message: Ogg Opus, mono, 48 kHz."""
    ff = shutil.which("ffmpeg")
    if not ff:
        raise Invalid("Voice messages need ffmpeg on the server: sudo apt install ffmpeg (the installer adds it).")
    with tempfile.TemporaryDirectory() as d:
        src, dst = Path(d) / "in", Path(d) / "voice.ogg"
        src.write_bytes(data)
        r = subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-i", str(src), "-vn", "-map_metadata", "-1",
                            "-ac", "1", "-ar", "48000", "-c:a", "libopus", "-b:a", "32k", "-application", "voip", "-t", str(MAX_VOICE_SECONDS),
                            str(dst)], capture_output=True, timeout=120)
        if r.returncode or not dst.exists() or dst.stat().st_size < 100:
            raise Invalid("The recording couldn't be converted to a voice message. Record it again.")
        return dst.read_bytes()


def digits(p: str | None) -> str:
    return "".join(ch for ch in (p or "") if ch.isdigit())


def match_customer(db: Session, channel: str, key: str) -> str | None:
    """WhatsApp numbers are matched to the customer record by phone number. Telegram and email are linked by the agent."""
    if channel not in ("whatsapp", "sms") or len(key) < 8:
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
    from . import surveys
    if not files and surveys.capture_reply(db, channel, key, body):    # 9.1: "4" in reply to a satisfaction survey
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
        db.flush()                        # PostgreSQL checks the message -> conversation key at once
    if name:
        conv.contact_name = name[:120]
    if handle:
        conv.contact_handle = handle[:254]
    mid = uuid.uuid4().hex
    m = ChannelMessage(id=mid, conversation_id=conv.id, direction="in", body=(body or "")[:20000], status="received",
                       external_id=(external_id or None) and external_id[:250], attempts=0,
                       created_at=when if when and now - when > timedelta(minutes=2) else now,   # providers give whole seconds: keep the order replies came in
                       attachments=_save_files(mid, files or [], conv.tenant_id) or None)
    db.add(m)
    conv.unread = (conv.unread or 0) + 1
    conv.last_message_at = now
    conv.last_inbound_at = now
    if conv.status == "pending":
        conv.status = "open"
    from . import complaints
    complaints.on_inbound(db, conv, body)           # 9.2: the customer's mood and reason
    db.flush()
    g = cfg(db)["general"]
    from . import ai_safety
    if new and g.get("auto_reply") and g.get("auto_reply_text") and not ai_safety.channel_on(db, channel)[0]:   # 8.6: the AI's first reply replaces it
        try:
            send(db, conv, None, g["auto_reply_text"], auto=True)
        except Invalid:
            pass
    return m


# ------------------------------------------------------------------ outgoing
def send(db: Session, conv: Conversation, user, text: str = "", *, template: str | None = None, params: list[str] | None = None,
         auto: bool = False, files: list[tuple] | None = None, interactive: str | None = None, keep_status: bool = False) -> ChannelMessage:
    """Queue a reply and try it at once. files: [(name, bytes, content type[, {"voice": True}])], one per message for WhatsApp
    and Telegram. Raises Invalid for something the agent must change."""
    c = cfg(db)
    files = files or []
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
    elif interactive:
        if conv.channel != "whatsapp":
            raise Invalid("Only WhatsApp asks for permission to call.")
        if not window(conv)["open"]:
            raise Invalid("WhatsApp only allows asking for call permission within 24 hours of the customer's last message.")
    else:
        if files:
            if len(files) > 1 and conv.channel != "email":
                raise Invalid("Send one file at a time on WhatsApp and Telegram.")
            if len(files) > 10:
                raise Invalid("Up to 10 files in one email.")
            for f in files:
                if len(f[1]) > MAX_FILE:
                    raise Invalid(f"{f[0]} is larger than {MAX_FILE // 1024 // 1024} MB.")
                if not f[1]:
                    raise Invalid(f"{f[0]} is empty.")
        if not text and not files:
            raise Invalid("Write a message first.")
        if len(text) > MAX_TEXT:
            raise Invalid(f"Messages can be up to {MAX_TEXT} characters.")
        if conv.channel == "whatsapp" and not window(conv)["open"]:
            raise Invalid("More than 24 hours since the customer's last WhatsApp message: WhatsApp only allows an approved template now.")
    now = datetime.utcnow()
    mid = uuid.uuid4().hex
    att = [{"params": params}] if template else [{"interactive": interactive}] if interactive else (_save_files(mid, files, conv.tenant_id) or None)
    m = ChannelMessage(id=mid, conversation_id=conv.id, direction="out", body=text, author=(user.username if user else "auto-reply"),
                       template=template, status="queued", attempts=0, next_attempt_at=now, created_at=now, attachments=att)
    db.add(m)
    conv.last_message_at = now
    if user and conv.status != "closed":
        conv.status = "pending" if conv.status == "open" else conv.status
    if user and not conv.assigned_to and user.role == "agent":
        conv.assigned_to = user.username
    if conv.status == "closed" and not keep_status:     # 9.1: a satisfaction survey doesn't reopen the conversation
        conv.status, conv.closed_at = "pending", None
    db.flush()
    attempt(db, c, conv, m, now)
    return m


def attempt(db: Session, c: dict, conv: Conversation, m: ChannelMessage, now: datetime | None = None) -> None:
    now = now or datetime.utcnow()
    m.attempts = (m.attempts or 0) + 1
    try:
        m.external_id = {"whatsapp": _wa_send, "telegram": _tg_send, "email": _em_send, "sms": _sms_send,
                         "webchat": _local_send, "appchat": _local_send}[conv.channel](db, c, conv, m)
        m.status, m.sent_at, m.error, m.next_attempt_at = "sent", datetime.utcnow(), None, None
        if conv.channel in CH_CODE:
            problems.resolve_any(db, (CH_CODE[conv.channel],))
    except SendError as e:
        m.error = e.why[:300]
        if e.retry and m.attempts < MAX_ATTEMPTS:
            m.next_attempt_at = now + timedelta(minutes=BACKOFF_MIN[m.attempts - 1])
        else:
            m.status, m.next_attempt_at = "failed", None
        w = e.why.lower()                                # 8.6.1: the channel itself is broken (not one customer): tell the administrators
        if conv.channel in CH_CODE and ("token" in w or "isn't set" in w or "access" in w or (e.retry and m.status == "failed")):
            problems.record(db, CH_CODE[conv.channel], e.why[:300])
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


def _local_send(db: Session, c: dict, conv: Conversation, m: ChannelMessage) -> str:
    """9.2: website and app chat: the visitor's page (or the app) fetches new replies itself."""
    return "local:" + m.id


def _sms_send(db: Session, c: dict, conv: Conversation, m: ChannelMessage) -> str:
    from . import sms
    if m.attachments and any("name" in a for a in m.attachments):
        raise SendError("Text messages can't carry files", False)
    if not sms.send(db, conv.contact_handle or ("+" + conv.contact_key), m.body, "chat"):
        raise SendError("The SMS provider didn't accept the message (see System settings › Integrations › Text messages)", True)
    return "sms-" + m.id


def sms_inbound(db: Session, form: dict) -> ChannelMessage | None:
    """8.6: a text message from a customer, as the SMS provider posts it (Africa's Talking, Twilio, Infobip or JSON)."""
    if isinstance(form.get("results"), list) and form["results"]:          # Infobip
        form = form["results"][0]
    frm = str(form.get("from") or form.get("From") or form.get("msisdn") or "")
    text = str(form.get("text") or form.get("Body") or form.get("cleanText") or form.get("message") or "")
    mid = str(form.get("id") or form.get("MessageSid") or form.get("messageId") or "") or None
    key = digits(frm)
    if len(key) < 8 or not text.strip():
        return None
    return receive(db, "sms", key, text[:1600], handle="+" + key, external_id=("sms:" + mid) if mid else None)


def files_of(m: ChannelMessage) -> list[dict]:
    return [a for a in (m.attachments or []) if "name" in a and not a.get("skipped")]


def _wa_upload(c: dict, a: dict, mid: str, tenant: str | None = None) -> str:
    w = c["whatsapp"]
    data = (storage(mid, tenant) / a["name"]).read_bytes()
    ctype = "audio/ogg" if a.get("voice") else a["type"]
    try:
        r = httpx.post(f"{wa_base()}/{w['phone_number_id']}/media", data={"messaging_product": "whatsapp", "type": ctype},
                       files={"file": (a["name"], data, ctype)}, headers={"Authorization": "Bearer " + _secret(c, "whatsapp", "access_token")},
                       timeout=60)
    except httpx.HTTPError as e:
        raise _http_error("whatsapp", e)
    if r.status_code != 200:
        _wa_raise(r)
    return r.json()["id"]


def _wa_post(c: dict, body: dict) -> str:
    try:
        r = httpx.post(f"{wa_base()}/{c['whatsapp']['phone_number_id']}/messages", json=body, timeout=20,
                       headers={"Authorization": "Bearer " + _secret(c, "whatsapp", "access_token")})
    except httpx.HTTPError as e:
        raise _http_error("whatsapp", e)
    if r.status_code != 200:
        _wa_raise(r)
    return r.json()["messages"][0]["id"]


def _wa_send(db: Session, c: dict, conv: Conversation, m: ChannelMessage) -> str:
    w = c["whatsapp"]
    body = {"messaging_product": "whatsapp", "recipient_type": "individual", "to": conv.contact_key}
    fl = files_of(m)
    inter = next((a["interactive"] for a in (m.attachments or []) if a.get("interactive")), None)
    if inter == "call_permission_request":
        body |= {"type": "interactive", "interactive": {"type": "call_permission_request", "action": {"name": "call_permission_request"},
                                                        "body": {"text": m.body[:1024]}}}
        return "wa:" + _wa_post(c, body)
    if fl:
        a = fl[0]
        media = _wa_upload(c, a, m.id, m.tenant_id)
        t = a["type"]
        if a.get("voice"):
            body |= {"type": "audio", "audio": {"id": media, "voice": True}}
        elif t in WA_IMAGE and a["size"] <= WA_IMAGE_MAX:
            body |= {"type": "image", "image": {"id": media, **({"caption": m.body[:1024]} if m.body else {})}}
        elif t in WA_VIDEO:
            body |= {"type": "video", "video": {"id": media, **({"caption": m.body[:1024]} if m.body else {})}}
        elif t in WA_AUDIO:
            body |= {"type": "audio", "audio": {"id": media}}
        else:
            body |= {"type": "document", "document": {"id": media, "filename": a["name"], **({"caption": m.body[:1024]} if m.body else {})}}
        first = _wa_post(c, body)
        if m.body and body["type"] == "audio":                    # audio has no caption: the text follows as its own message
            _wa_post(c, {"messaging_product": "whatsapp", "recipient_type": "individual", "to": conv.contact_key, "type": "text",
                         "text": {"preview_url": False, "body": m.body}})
        return "wa:" + first
    if m.template:
        tpl = next((t for t in w["templates"] if t["name"] == m.template), None) or {"language": "en_US"}
        params = (m.attachments or [{}])[0].get("params") or []
        body |= {"type": "template", "template": {"name": m.template, "language": {"code": tpl["language"]},
                                                  "components": [{"type": "body", "parameters": [{"type": "text", "text": p} for p in params]}] if params else []}}
    else:
        body |= {"type": "text", "text": {"preview_url": False, "body": m.body}}
    return "wa:" + _wa_post(c, body)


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
                elif typ in ("image", "document", "audio", "video", "sticker", "voice"):
                    part = msg.get(typ) or {}
                    text = part.get("caption") or ""
                    voice = typ == "voice" or bool(part.get("voice")) or (typ == "audio" and "opus" in (part.get("mime_type") or ""))
                    try:
                        got_media = _wa_media(c, part["id"])
                        if got_media:
                            mt = (got_media[1] or "").split(";")[0].strip()
                            ext = ".ogg" if mt == "audio/ogg" else (mimetypes.guess_extension(mt) or "")
                            extra = {"voice": True, "seconds": ogg_seconds(got_media[0])} if voice else {}
                            files.append((part.get("filename") or ("voice-message.ogg" if voice else f"{typ}{ext}"), got_media[0], mt, extra))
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
                    if it.get("type") == "call_permission_reply":
                        cp = it.get("call_permission_reply") or {}
                        if cp.get("response") == "accept":
                            until = cp.get("expiration_timestamp")
                            text = ("The customer allowed WhatsApp calls" + (" permanently." if cp.get("is_permanent") else
                                    f" until {datetime.utcfromtimestamp(int(until)).strftime('%Y-%m-%d %H:%M')} UTC." if until else "."))
                        else:
                            text = "The customer declined WhatsApp calls."
                    else:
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
    chat = int(conv.contact_key) if conv.contact_key.lstrip("-").isdigit() else conv.contact_key
    fl = files_of(m)
    if not fl:
        res = _tg(c, "sendMessage", chat_id=chat, text=m.body)
        return f"tg:{conv.contact_key}:{res['message_id']}:out"
    a = fl[0]
    data = (storage(m.id, m.tenant_id) / a["name"]).read_bytes()
    t = a["type"]
    method, field = (("sendVoice", "voice") if a.get("voice") else ("sendPhoto", "photo") if t in WA_IMAGE and a["size"] <= 10 * 1024 * 1024
                     else ("sendVideo", "video") if t == "video/mp4" else ("sendAudio", "audio") if t in ("audio/mpeg", "audio/mp4") else ("sendDocument", "document"))
    form = {"chat_id": str(chat)}
    if m.body:
        form["caption"] = m.body[:1024]
    if a.get("voice") and a.get("seconds"):
        form["duration"] = str(a["seconds"])
    url = f"{tg_base()}/bot{_secret(c, 'telegram', 'bot_token')}/{method}"
    try:
        r = httpx.post(url, data=form, files={field: (a["name"], data, "audio/ogg" if a.get("voice") else t)}, timeout=60)
    except httpx.HTTPError as e:
        raise _http_error("telegram", e)
    j = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    if not j.get("ok"):
        if r.status_code == 403:
            raise SendError("The customer blocked the bot or never started it: Telegram bots can only reply to people who wrote first.", False)
        if r.status_code == 401:
            raise SendError("Telegram refused the bot token: check it with @BotFather (it may have been revoked).", False)
        raise SendError(f"Telegram: {j.get('description') or r.status_code}"[:300], r.status_code >= 500 or r.status_code == 429)
    return f"tg:{conv.contact_key}:{j['result']['message_id']}:out"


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
                    fname = part.get("file_name") or {"photo": "photo.jpg", "voice": "voice-message.ogg", "audio": "audio.mp3", "video": "video.mp4"}.get(kind, "file")
                    extra = {"voice": True, "seconds": int(part.get("duration") or 0) or ogg_seconds(data)} if kind == "voice" else {}
                    files.append((fname, data, ("audio/ogg" if kind == "voice" else part.get("mime_type") or mimetypes.guess_type(fname)[0] or "application/octet-stream"), extra))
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
            im.login(sc["username"], _sv.unseal("channels/email/password", sc["secrets"]["password"], mailer.unseal, "email inbox"))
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
    msg.set_content(m.body or "(See the attachment.)")
    for a in files_of(m):
        main, _, sub = a["type"].partition("/")
        msg.add_attachment((storage(m.id, m.tenant_id) / a["name"]).read_bytes(), maintype=main or "application", subtype=sub or "octet-stream", filename=a["name"])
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
        if channel == "sms":
            from . import sms
            why = sms.ready(db)
            if why:
                return {"ok": False, "detail": why + "."}
            prov = (settings_store.get(db, "integrations").get("sms") or {}).get("provider", "")
            return {"ok": True, "detail": f"The SMS provider ({prov}) is set up. To prove sending, use Send a test text on Integrations › Text messages; "
                                          "for replies, give the provider the inbound address shown under Channel readiness."}
        if channel == "webchat":
            w = c["webchat"]
            if not w.get("enabled"):
                return {"ok": False, "detail": "Website chat is switched off."}
            if not w.get("allowed_origins"):
                return {"ok": False, "detail": "Add the website addresses that may show the chat (for example https://www.fastpay.example)."}
            return {"ok": True, "detail": f"Website chat is ready for {len(w['allowed_origins'])} address(es). Add the line shown below to those pages, "
                                          "or open Try website chat to see it on this server."}
        if channel == "appchat":
            if not c["appchat"].get("enabled"):
                return {"ok": False, "detail": "App chat is switched off."}
            from . import surveys
            if not surveys.cfg(db).get("app_key_hash"):
                return {"ok": False, "detail": "Make the mobile-app key first (Quality & satisfaction › Satisfaction) and give it to FastPay's app team."}
            return {"ok": True, "detail": "App chat is ready: FastPay's app server can send and fetch messages with the app key."}
    except SendError as e:
        return {"ok": False, "detail": e.why}
    except imaplib.IMAP4.error as e:
        return {"ok": False, "detail": f"The mail server refused the sign-in: {str(e)[:200]}"}
    except ssl.SSLError as e:
        return {"ok": False, "detail": f"Encryption failed ({e.reason}): port 993 is TLS, 143 is STARTTLS."}
    except (OSError, httpx.HTTPError) as e:
        return {"ok": False, "detail": f"Couldn't reach it: {e}"[:300]}
    return {"ok": False, "detail": "Unknown channel."}



# ------------------------------------------------------------------ WhatsApp voice calls (Meta Calling API over SIP)
# Customers press the call button in WhatsApp; Meta sends the call to this phone system over SIP/TLS (port 5061, digest
# sign-in with the business number and Meta's SIP password, SRTP with SDES keys, G.711). From there it is an ordinary
# incoming call: Numbers, IVR, queues, agents' browser phones, recording, reports. Agents call customers back with *95 +
# number (the Inbox's Call button), which Meta allows only with the customer's permission and not from US/Canada numbers.
META_SIP = os.environ.get("CC_META_SIP", "wa.meta.vc:5061")     # tests point this at a stand-in Meta


def calls_on(c: dict) -> bool:
    w = c["whatsapp"]
    return bool(w.get("enabled") and w.get("calls") and w.get("business_number") and w.get("sip_host")
                and (w.get("secrets") or {}).get("sip_password", "").startswith("p1."))


def pjsip_lines(db: Session) -> list[str]:
    c = cfg(db)
    if not calls_on(c):
        return ["; WhatsApp calls: off (System settings > Messaging channels)", ""]
    w = c["whatsapp"]
    bn, host, blob = w["business_number"], w["sip_host"], w["secrets"]["sip_password"][3:]
    # The endpoint is named after the business number: Asterisk's auth_username identification finds the endpoint whose name
    # is the user name Meta signs in with.
    return ["; ---- WhatsApp calls (System settings > Messaging channels): Meta's SIP servers, TLS 5061, SDES SRTP, G.711 ----",
            f"[{bn}]", "type = endpoint", "transport = transport-tls", "context = from-whatsapp", "disallow = all", "allow = ulaw,alaw",
            "media_encryption = sdes", "direct_media = no", "rtp_symmetric = yes", "force_rport = yes", "rewrite_contact = yes",
            "timers = no                       ; Meta doesn't support re-INVITEs", "send_connected_line = no", "send_pai = no",
            "trust_id_inbound = yes", "dtmf_mode = rfc4733", "identify_by = auth_username", "auth = whatsapp_auth",
            "outbound_auth = whatsapp_auth", f"aors = {bn}", f"from_user = +{bn}", f"from_domain = {host}",
            "[whatsapp_auth]", "type = auth", "auth_type = userpass", f"username = {bn}", f"password = @@SECRET:{blob}@@",
            f"[{bn}]", "type = aor", f"contact = sip:{META_SIP}\\;transport=tls", "qualify_frequency = 0", ""]


def acl_lines(db: Session) -> list[str]:
    """Extra permits for [acl-sip]: Meta's address ranges, filled in by the PBX (it downloads them; see install-asterisk.sh)."""
    return ["@@META_PERMITS@@"] if calls_on(cfg(db)) else []


def dialplan_lines(db: Session) -> list[str]:
    c = cfg(db)
    on = calls_on(c)
    out = ["[from-whatsapp]", "; WhatsApp calls from customers: from here on they are ordinary incoming calls to the WhatsApp number."]
    if on:
        out += ["exten => _+X.,1,NoOp(WhatsApp call ${PJSIP_HEADER(read,x-wa-meta-wacid)} from ${CALLERID(num)})",
                " same => n,Set(__CC_VIA=whatsapp)", " same => n,Set(CALLERID(name)=WhatsApp)", " same => n,Goto(from-trunk,${EXTEN},1)",
                "exten => _X.,1,Goto(from-whatsapp,+${EXTEN},1)"]
    else:
        out += ["exten => _[+0-9].,1,Hangup(21)"]
    out += ["", "[cc-whatsapp-out]", "; Agents call a customer on WhatsApp from the Inbox: *95 + a one-use code the platform gives that agent for",
            "; that conversation (2 minutes). The number never reaches the agent's screen, and only Inbox customers can be called."]
    if on:
        out += ["exten => _*95XXXXXXXX,1,AGI(${WA_DIAL},code=${EXTEN:3},ext=${CHANNEL(endpoint)})", ' same => n,GotoIf($["${CC_WA_TO}"=""]?no)',
                " same => n,NoOp(WhatsApp call to ${CC_WA_TO} by ${CHANNEL(endpoint)})", " same => n,Set(CC_T0=${EPOCH})",
                " same => n,Set(CC_DIR=out)", " same => n,Set(__CC_VIA=whatsapp)",
                " same => n,Set(CC_AGENT_EXT=${CHANNEL(endpoint)})", " same => n,Set(CHANNEL(hangup_handler_push)=cc-report,s,1)",
                ' same => n,GosubIf($["${RECORD_CALLS}"="yes"]?cc-record,s,1)',
                " same => n,AGI(${CALL_EVENT},event=dialing,caller=${CC_WA_TO},agent_ext=${CC_AGENT_EXT})",
                f" same => n,Set(CALLERID(all)=\"{_brand_short(db)}\" <+{c['whatsapp']['business_number']}>)",
                f" same => n,Dial(PJSIP/${{CC_WA_TO}}@{c['whatsapp']['business_number']},60,T)", " same => n,Hangup()",
                " same => n(no),Playback(ss-noservice)", " same => n,Hangup()"]
    else:
        out += ["exten => _*95X.,1,Playback(ss-noservice)", " same => n,Hangup()"]
    return out + [""]


def dial_code(db: Session, conv: Conversation, ext: str) -> str:
    """A one-use code (2 minutes) that lets this agent's phone call this WhatsApp customer: *95 + code."""
    now = datetime.utcnow()
    st = settings_store.get(db, "wa_dial")
    codes = {k: v for k, v in (st.get("codes") or {}).items() if v["exp"] > now.isoformat()}
    code = f"{_secrets.randbelow(10 ** 8):08d}"
    while code in codes:
        code = f"{_secrets.randbelow(10 ** 8):08d}"
    codes[code] = {"to": "+" + conv.contact_key, "ext": ext, "conv": conv.id, "exp": (now + timedelta(minutes=2)).isoformat()}
    settings_store.put(db, "wa_dial", {"codes": codes}, "system")
    return code


def dial_lookup(db: Session, code: str, ext: str) -> str:
    """For the PBX (FastAGI): the number behind a code, only for the phone it was made for; the code is used up."""
    st = settings_store.get(db, "wa_dial")
    codes = dict(st.get("codes") or {})
    v = codes.pop(code, None)
    settings_store.put(db, "wa_dial", {"codes": codes}, "pbx")
    db.commit()
    if not v or v["exp"] < datetime.utcnow().isoformat() or v["ext"] != ext or not calls_on(cfg(db)):
        return ""
    return v["to"]


def _brand_short(db: Session) -> str:
    from .regional import brand
    return re.sub(r"[^A-Za-z0-9 .-]", "", brand(db)["short"])[:30] or "Contact center"


def _graph(c: dict, method: str, path: str, **kw) -> dict:
    try:
        r = httpx.request(method, f"{wa_base()}/{path}", headers={"Authorization": "Bearer " + _secret(c, "whatsapp", "access_token")},
                          timeout=20, **kw)
    except httpx.HTTPError as e:
        raise _http_error("whatsapp", e)
    if r.status_code != 200:
        _wa_raise(r)
    return r.json()


def meta_apply(db: Session, on: bool) -> dict:
    """Switch calling on (SIP to this phone system, SDES media, G.711 added) or off at Meta."""
    c = cfg(db)
    w = c["whatsapp"]
    if on:
        if not (w.get("phone_number_id") and w.get("sip_host")):
            raise Invalid("Enter the phone number ID and the phone system address first, and save.")
        body = {"calling": {"status": "ENABLED", "call_icon_visibility": "DEFAULT", "srtp_key_exchange_protocol": "SDES",
                            "sip": {"status": "ENABLED", "servers": [{"hostname": w["sip_host"], "port": w.get("sip_port") or 5061}]},
                            "audio": {"additional_codecs": ["PCMU", "PCMA"]}}}
    else:
        body = {"calling": {"status": "DISABLED", "sip": {"status": "DISABLED", "servers": []}}}
    _graph(c, "POST", f"{w['phone_number_id']}/settings", json=body)
    return body


def meta_password(db: Session, user: str) -> bool:
    """Read Meta's SIP password for this phone system and store it (encrypted with PHONE_SECRET)."""
    c = cfg(db)
    w = c["whatsapp"]
    j = _graph(c, "GET", f"{w['phone_number_id']}/settings", params={"include_sip_credentials": "true"})
    servers = ((j.get("calling") or {}).get("sip") or {}).get("servers") or []
    srv = next((x for x in servers if str(x.get("hostname", "")).lower() == w.get("sip_host")), None)
    if not srv or not srv.get("sip_user_password") or srv["sip_user_password"] == "[REDACTED]":
        raise Invalid("Meta has no SIP password for this phone system address yet: press “Turn on calls at Meta” first.")
    from .trunks import seal as pbx_seal
    new = {**w, "secrets": {**(w.get("secrets") or {}), "sip_password": "p1." + pbx_seal(srv["sip_user_password"])}}
    settings_store.put(db, "channels", {"whatsapp": new}, user)
    return True


def meta_calling_state(db: Session) -> dict:
    c = cfg(db)
    j = _graph(c, "GET", f"{c['whatsapp']['phone_number_id']}/settings")
    cl = j.get("calling") or {}
    return {"status": cl.get("status"), "sip": (cl.get("sip") or {}).get("status"),
            "servers": [x.get("hostname") for x in (cl.get("sip") or {}).get("servers") or []],
            "codecs": (cl.get("audio") or {}).get("additional_codecs") or [], "srtp": cl.get("srtp_key_exchange_protocol")}


def tls_check(host: str, port: int = 5061) -> dict:
    """What Meta checks first: does the phone system answer TLS on 5061 with a certificate for this host name?"""
    ctx = ssl.create_default_context()
    if os.environ.get("CC_SMTP_TEST_CA"):                           # tests only
        ctx.load_verify_locations(os.environ["CC_SMTP_TEST_CA"])
    try:
        with socket.create_connection((host, port), timeout=8) as raw, ctx.wrap_socket(raw, server_hostname=host) as t:
            cert = t.getpeercert()
        exp = datetime.strptime(cert["notAfter"], "%b %d %H:%M:%S %Y %Z")
        issuer = dict(x[0] for x in cert.get("issuer", ())).get("organizationName") or dict(x[0] for x in cert.get("issuer", ())).get("commonName", "?")
        days = (exp - datetime.utcnow()).days
        return {"ok": days > 0, "detail": f"{host}:{port} answers TLS with a valid certificate from {issuer}, valid for {days} more days."}
    except ssl.SSLCertVerificationError as e:
        why = "the certificate is for another name" if "match" in str(e.verify_message) or e.verify_code == 62 else e.verify_message
        return {"ok": False, "detail": f"{host}:{port}: Meta won't accept the certificate ({why}). On the phone server run "
                                       f"sudo fastpay-blue https --pbx-domain {host} for a free Let's Encrypt certificate, or put a "
                                       f"certificate from a public CA in /etc/asterisk/keys/pbx.crt and pbx.key."}
    except (OSError, ssl.SSLError) as e:
        return {"ok": False, "detail": f"Couldn't reach {host}:{port} over TLS ({e}). Open TCP 5061 to Meta on the firewall and check the DNS name."}


def call_logged(db: Session, facts: dict) -> ChannelMessage | None:
    """A WhatsApp call has ended (the PBX's hang-up report): put it in the customer's WhatsApp conversation."""
    if facts.get("via") != "whatsapp":
        return None
    out = facts.get("direction") == "out"
    number = digits(facts.get("wa_to") if out else facts.get("caller"))
    if len(number) < 8:
        return None
    from .models import User
    from .telephony import _int
    t0, end = _int(facts.get("t0")), _int(facts.get("end"))
    member = (facts.get("member") or "").split("/", 1)[-1].split("-")[0]
    peer = (facts.get("peer") or "").split("/", 1)[-1].split("-")[0] if _int(facts.get("talk")) > 0 else ""   # straight to a person, no queue
    ext = (facts.get("agent_ext") or member or peer or "").strip()
    base = int(settings_store.get(db, "telephony")["extension_base"])
    who = db.get(User, int(ext) - base) if ext.isdigit() and int(ext) > base else None
    if out:
        talk = _int(facts.get("answered"))
        answered = talk > 0
    else:
        answered = bool(member or peer)
        qstart, hold = _int(facts.get("qstart")), _int(facts.get("holdtime"))
        talk = (max(0, end - (qstart + hold)) if member and qstart and end else _int(facts.get("talk")) if peer
                else (max(0, end - t0) if answered and t0 and end else 0))
    mins = f"{talk // 60}:{talk % 60:02d}"
    if out:
        body = f"WhatsApp call to the customer · {mins} · by {who.full_name if who else 'an agent'}" if answered else \
               f"WhatsApp call to the customer, not answered · by {who.full_name if who else 'an agent'}"
    else:
        body = f"WhatsApp call from the customer · {mins} · answered by {who.full_name}" if answered and who else \
               (f"WhatsApp call from the customer · {mins}" if answered else "Missed WhatsApp call from the customer")
    conv = db.scalar(select(Conversation).where(Conversation.channel == "whatsapp", Conversation.contact_key == number,
                                                Conversation.status != "closed").order_by(Conversation.last_message_at.desc()))
    now = datetime.utcnow()
    if not conv:
        prev = db.scalar(select(Conversation).where(Conversation.channel == "whatsapp", Conversation.contact_key == number)
                         .order_by(Conversation.last_message_at.desc()))
        conv = Conversation(id=uuid.uuid4().hex, channel="whatsapp", contact_key=number, contact_handle="+" + number, status="open", unread=0,
                            contact_name=prev.contact_name if prev else None, created_at=now, last_message_at=now,
                            customer_id=(prev.customer_id if prev and prev.customer_id else match_customer(db, "whatsapp", number)),
                            assigned_to=who.username if who else (prev.assigned_to if prev else None))
        db.add(conv)
        db.flush()                        # PostgreSQL checks the message -> conversation key at once
    m = ChannelMessage(id=uuid.uuid4().hex, conversation_id=conv.id, direction="out" if out else "in", body=body, status="call",
                       author=who.username if who else None, attachments=[{"call": {"answered": answered, "seconds": talk, "by": who.username if who else None,
                                                                                   "uniqueid": facts.get("uniqueid", "")}}],
                       external_id="call:" + (facts.get("uniqueid") or uuid.uuid4().hex), created_at=datetime.utcfromtimestamp(t0) if t0 else now, attempts=0)
    if db.scalar(select(ChannelMessage.id).where(ChannelMessage.external_id == m.external_id)):
        return None
    db.add(m)
    conv.last_message_at = now
    if not out:
        conv.last_inbound_at = now                       # a call from the customer reopens WhatsApp's 24-hour window
        if not answered:
            conv.unread = (conv.unread or 0) + 1
            conv.status = "open"
    db.commit()
    return m

# ------------------------------------------------------------------ views
def counts(db: Session, user, channel: str = "") -> dict:
    """Mine / unassigned / all open, for one channel if given (the counts beside the Inbox views)."""
    base = select(func.count()).select_from(Conversation)
    if channel:
        base = base.where(Conversation.channel == channel)
    out = {"unassigned": db.scalar(base.where(Conversation.status != "closed", Conversation.assigned_to.is_(None))) or 0,
           "mine": db.scalar(base.where(Conversation.status != "closed", Conversation.assigned_to == user.username)) or 0,
           "mine_unread": db.scalar(select(func.coalesce(func.sum(Conversation.unread), 0)).where(Conversation.status != "closed",
                                                                                                  Conversation.assigned_to == user.username,
                                                                                                  (Conversation.channel == channel) if channel else true())) or 0}
    if user.role != "agent":
        out["all"] = db.scalar(base.where(Conversation.status != "closed")) or 0
    return out


def visible(user):
    """Agents see conversations nobody has taken and their own; supervisors, managers and administrators see all."""
    if user.role == "agent":
        return or_(Conversation.assigned_to.is_(None), Conversation.assigned_to == user.username)
    return true()


# ------------------------------------------------------------------ 9.3 channel readiness (what is left before a channel can go live)
def sync_templates(db: Session) -> dict:
    """Read the approved message templates from Meta (WhatsApp Manager) instead of typing them: name, language, body text."""
    c = cfg(db)
    w = c["whatsapp"]
    if not w.get("business_account_id"):
        raise SendError("Enter the WhatsApp Business Account ID first.", False)
    tok = _secret(c, "whatsapp", "access_token")
    url, got, approved, other = f"{wa_base()}/{w['business_account_id']}/message_templates", 0, [], []
    params: dict | None = {"fields": "name,language,status,components", "limit": 100}
    for _ in range(20):                                  # Meta pages its answers; 20 pages of 100 is far more than any account has
        r = httpx.get(url, params=params, headers={"Authorization": "Bearer " + tok}, timeout=20)
        if r.status_code != 200:
            _wa_raise(r)
        j = r.json()
        for t in j.get("data") or []:
            got += 1
            body = next((x.get("text", "") for x in t.get("components") or [] if str(x.get("type", "")).upper() == "BODY"), "")
            name, lang = str(t.get("name", "")), str(t.get("language", "en_US"))
            if str(t.get("status", "")).upper() != "APPROVED":
                other.append(f"{name} ({lang}): {str(t.get('status', '?')).lower()}")
                continue
            if re.fullmatch(r"[a-z0-9_]{1,512}", name) and re.fullmatch(r"[a-z]{2,3}(_[A-Z]{2})?", lang):
                approved.append({"name": name, "language": lang, "body": body[:1024], "params": len(set(re.findall(r"\{\{(\d+)\}\}", body)))})
        nxt = (j.get("paging") or {}).get("next")
        if not nxt:
            break
        url, params = nxt, None
    approved = approved[:50]
    settings_store.put(db, "channels", {"whatsapp": {**w, "templates": approved}}, "system")
    return {"found": got, "approved": len(approved), "not_approved": other[:20], "templates": approved}


def _public(base: str) -> tuple[bool, str]:
    import ipaddress
    from urllib.parse import urlparse
    u = urlparse(base or "")
    host = (u.hostname or "").lower()
    if u.scheme != "https":
        return False, "This server is reached over plain http. WhatsApp, SMS replies, website and app chat need a public https address (sudo fastpay-blue https)."
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback:
            return False, f"{host} is a private address; Meta, the SMS provider and customers' browsers can't reach it. Use a public host name."
        return False, f"{host} is an IP address; give the server a host name with a public certificate."
    except ValueError:
        pass
    if host in ("localhost",) or host.endswith(".local") or "." not in host:
        return False, f"{host} is not a public host name."
    return True, f"Public https address {host}."


def readiness(db: Session, base: str) -> dict:
    """One list per channel: each step done or not, with what to do next; plus whether messages have really flowed."""
    from . import sms as _sms, surveys as _surveys
    c = cfg(db)
    pub_ok, pub_full = _public(base)
    pub_why = "Needs a public https host name: see the note under this list."
    since = datetime.utcnow() - timedelta(days=1)

    def traffic(ch: str) -> dict:
        q = select(func.max(ChannelMessage.created_at)).join(Conversation, Conversation.id == ChannelMessage.conversation_id).where(Conversation.channel == ch)
        last_in = db.scalar(q.where(ChannelMessage.direction == "in"))
        last_out = db.scalar(select(func.max(ChannelMessage.created_at)).join(Conversation, Conversation.id == ChannelMessage.conversation_id)
                             .where(Conversation.channel == ch, ChannelMessage.direction == "out", ChannelMessage.status != "failed"))
        failed = db.scalar(select(func.count()).select_from(ChannelMessage).join(Conversation, Conversation.id == ChannelMessage.conversation_id)
                           .where(Conversation.channel == ch, ChannelMessage.status == "failed", ChannelMessage.created_at >= since)) or 0
        f = lambda d: d.isoformat(timespec="seconds") + "Z" if d else None
        return {"last_in": f(last_in), "last_out": f(last_out), "failed_24h": failed}

    def step(label: str, done: bool, fix: str = "", optional: bool = False) -> dict:
        return {"label": label, "done": bool(done), "fix": "" if done else fix, "optional": optional}

    w, t, e, wc = c["whatsapp"], c["telegram"], c["email"], c["webchat"]
    ws = w.get("secrets") or {}
    out: dict[str, dict] = {}
    tr = traffic("whatsapp")
    out["whatsapp"] = {"steps": [
        step("Phone number ID, access token and app secret saved", w.get("phone_number_id") and {"access_token", "app_secret"} <= set(ws),
             "Copy them from Meta (see How to connect WhatsApp) and save."),
        step("Switched on", w.get("enabled"), "Tick WhatsApp switched on and save."),
        step("Public https address for Meta's callback", pub_ok, pub_why),
        step("Callback URL and verify token set at Meta; first message received", tr["last_in"],
             "In Meta › WhatsApp › Configuration paste the callback URL and verify token, subscribe to messages, then send a test message."),
        step("Approved templates listed (to write first, or after 24 hours)", w.get("templates"),
             "Get templates approved in WhatsApp Manager, then press Fetch approved templates."),
        step("A reply delivered", tr["last_out"], "Answer the test message from the Inbox."),
        step("WhatsApp calls", w.get("calls") and ws.get("sip_password"), "See WhatsApp voice calls below.", optional=True)], **tr}
    tr = traffic("telegram")
    out["telegram"] = {"steps": [
        step("Bot token saved", "bot_token" in (t.get("secrets") or {}), "Create the bot with @BotFather and paste its token."),
        step("Switched on", t.get("enabled"), "Tick Telegram switched on and save."),
        step("Connection tested", t.get("bot_username"), "Press Test connection."),
        step("First message received", tr["last_in"], "Write to the bot from a staff phone."),
        step("A reply delivered", tr["last_out"], "Answer it from the Inbox.")], **tr}
    tr = traffic("email")
    mail_on = bool(mailer.cfg(db).get("enabled"))
    out["email"] = {"steps": [
        step("Shared mailbox and IMAP sign-in saved", e.get("address") and e.get("imap_host") and (e.get("auth") != "password" or "password" in (e.get("secrets") or {})),
             "Enter the mailbox address, IMAP server and sign-in, then save."),
        step("Switched on", e.get("enabled"), "Tick Email inbox switched on and save."),
        step("Outgoing mail server switched on", mail_on, "Set up System settings › Email server (SMTP) and switch it on."),
        step("First e-mail received", tr["last_in"], "Send an e-mail to the shared mailbox."),
        step("A reply delivered", tr["last_out"], "Answer it from the Inbox.")], **tr}
    tr = traffic("sms")
    why = _sms.ready(db)
    out["sms"] = {"steps": [
        step("SMS provider and keys saved", not why, (why or "") + "."),
        step("Public https address for replies", pub_ok, pub_why),
        step("Inbound address given to the provider; first text received", tr["last_in"],
             "Give the provider the inbound address below, then text FastPay's number from a staff phone."),
        step("A reply delivered", tr["last_out"], "Answer the text from the Inbox.")], **tr}
    tr = traffic("webchat")
    origins = wc.get("allowed_origins") or []
    out["webchat"] = {"steps": [
        step("Switched on", wc.get("enabled"), "Tick Chat on FastPay's website switched on and save."),
        step("Website addresses listed", origins, "Add FastPay's website addresses, one per line, with https://."),
        step("Public https address for the widget", pub_ok, pub_why),
        step("Widget on the website; first visitor chat received", tr["last_in"], "Add the line below to the website's pages (or use Try website chat), then chat once."),
        step("A reply delivered", tr["last_out"], "Answer it from the Inbox.")], **tr}
    tr = traffic("appchat")
    out["appchat"] = {"steps": [
        step("Switched on", c["appchat"].get("enabled"), "Tick Chat in the FastPay mobile app switched on and save."),
        step("Mobile-app key made", _surveys.cfg(db).get("app_key_hash"), "Make it on Quality & satisfaction › Satisfaction and give it to FastPay's app team."),
        step("Public https address for the app server", pub_ok, pub_why),
        step("First message from the app received", tr["last_in"], "FastPay's app team sends a test message (see the interface below)."),
        step("A reply delivered", tr["last_out"], "Answer it from the Inbox.")], **tr}
    for ch, v in out.items():
        need = [x for x in v["steps"] if not x["optional"]]
        v["name"] = NAMES[ch]
        v["done"] = sum(1 for x in need if x["done"])
        v["total"] = len(need)
        v["state"] = "live" if v["done"] == v["total"] else ("started" if v["done"] else "not_started")
    return {"public": {"ok": pub_ok, "detail": pub_full}, "channels": out,
            "live": sum(1 for v in out.values() if v["state"] == "live"), "base": base}
