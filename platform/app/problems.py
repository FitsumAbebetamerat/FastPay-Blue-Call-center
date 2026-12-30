"""Problems explained (8.6.1): every error from a connected system, a customer's status or a process says, in plain words,
  what happened · which system · the likely causes · what to do, step by step · who should act · a reference
so that the person who sees it can act at once and the person who fixes it can find it (Admin › System issues).

Problems from connected systems are also kept as system issues: one open issue per problem (a repeat raises its count),
closed by itself when the system works again. A new issue is announced to the people who must act, in their Updates.
No customer data is stored in an issue: only the system, the code and the technical reason.
"""
from __future__ import annotations

import logging
import secrets
from datetime import datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

log = logging.getLogger("cc_problems")

SYSTEMS = {"fastpay_connect": "Fastpay Connect (payouts)", "customer_api": "Customer & KYC system", "sms": "Text messages (SMS)", "ai": "AI",
           "speech": "Speech", "email": "Email (SMTP)", "whatsapp": "WhatsApp", "telegram": "Telegram", "email_inbox": "Email inbox", "sip": "Phone carrier (SIP trunk)",
           "phone_system": "Phone system", "campaigns": "Outbound campaigns", "customer": "Customer account", "platform": "FastCC", "dialing": "Outside calls", "security": "Security"}
ADMINS = ("admin", "manager")
LEADS = ("admin", "manager", "supervisor")

# code: system, severity, title, what happened, likely causes, what to do, who acts, who is told
C = {
    # ---------------- Fastpay Connect
    "FPC-UNREACHABLE": ("fastpay_connect", "critical", "Fastpay Connect can't be reached",
        "Transfer status, rates and payout channels can't be looked up, by agents or by the AI.",
        ["The adapter service on this server is stopped", "The server has no internet connection or the firewall blocks FastPay's address", "FastPay's API is down"],
        ["Tell the customer you can't see the transfer right now and offer a call-back or a case", "Administrator: check System settings › Integrations › Fastpay Connect › Test",
         "IT: restart FastCC (sudo fastpay-blue restart) and check the adapter log (/var/log/fastpay-blue/adapter.log)"], "IT / administrator", LEADS),
    "FPC-AUTH": ("fastpay_connect", "critical", "Fastpay Connect refused our sign-in",
        "FastPay rejected the contact center's client ID or secret, so no transfer can be looked up.",
        ["The client secret was changed or has expired at FastPay", "Sandbox keys used against production (or the reverse)", "The client ID was typed wrongly"],
        ["Administrator: check the client ID, secret and environment in System settings › Integrations › Fastpay Connect, then Test",
         "Ask FastPay's API team to confirm the keys are active for this environment"], "Administrator with FastPay's API team", LEADS),
    "FPC-UNAVAILABLE": ("fastpay_connect", "warning", "Fastpay Connect isn't answering in time",
        "FastPay's API is slow or failing; lookups may work again in a minute.",
        ["FastPay's service is busy or partly down", "Network problems between this server and FastPay"],
        ["Try again in a minute", "If it lasts more than 10 minutes, raise a case and tell FastPay's API team the reference shown"], "FastPay API team", LEADS),
    "FPC-NOT-FOUND": ("fastpay_connect", "info", "No transfer with that reference",
        "Fastpay Connect has no transfer with this reference.",
        ["The reference was mistyped (letters and digits only, no spaces)", "The transfer was made in another system or is very new"],
        ["Read the reference back to the customer and try again", "Search by the customer instead (customer ID or phone)"], "Agent", ()),
    "FPC-NOT-PROVIDED": ("fastpay_connect", "info", "FastPay doesn't offer this yet",
        "Fastpay Connect has no service for this request.",
        ["This feature needs an API that FastPay hasn't provided"], ["Use the FastPay back-office for this, or raise a case"], "FastPay API team", ()),
    # ---------------- customer & KYC API
    "KYC-API-UNREACHABLE": ("customer_api", "critical", "FastPay's customer & KYC system can't be reached",
        "Callers can't be matched to their KYC status; the caller check uses this system's own customer records instead (they may be out of date).",
        ["The address in Integrations › Customer & KYC check is wrong", "The customer system is down", "A firewall blocks the connection"],
        ["Agents: check the customer's identity with your security questions before helping", "Administrator: Integrations › Customer & KYC check › Test lookup",
         "IT: check that this server can reach the address (HTTPS) and the certificate is trusted"], "IT / FastPay core-system team", LEADS),
    "KYC-API-AUTH": ("customer_api", "critical", "FastPay's customer system refused our sign-in",
        "The caller check can't read KYC status because the sign-in (OAuth, API key or certificate) was refused.",
        ["The client secret or API key is wrong or expired", "The client certificate expired", "The scope isn't allowed for this client"],
        ["Administrator: replace the secret or key in Integrations › Customer & KYC check, then Test", "Ask the core-system team to confirm the client is active"], "Administrator", LEADS),
    "KYC-API-TIMEOUT": ("customer_api", "warning", "FastPay's customer system is too slow",
        "It didn't answer within the time allowed, so the call went on without its answer.",
        ["The customer system is busy", "The time allowed is too short"], ["Raise 'Give up after' to 5-6 seconds if it happens often", "Ask the core-system team to check response times"], "Administrator", ADMINS),
    "KYC-API-BAD-ANSWER": ("customer_api", "warning", "FastPay's customer system sent an answer we can't read",
        "The reply wasn't in the expected shape, so the caller's KYC status is unknown.",
        ["The API changed", "The field mapping doesn't match the API"], ["Administrator: check 'Field names in FastPay's answer' and Test lookup with a test customer"], "Administrator", ADMINS),
    # ---------------- SMS
    "SMS-OFF": ("sms", "info", "Text messages are switched off",
        "No text was sent because no SMS provider is set up.", ["SMS hasn't been set up yet"],
        ["Administrator: choose a provider in System settings › Integrations › Text messages"], "Administrator", ()),
    "SMS-AUTH": ("sms", "critical", "The SMS provider refused our sign-in",
        "Texts (waiting-line, call-back and one-time codes) aren't being sent. Callers are asked for their date of birth instead of a code.",
        ["Wrong API key or account name", "The key was revoked at the provider"], ["Administrator: replace the API key in Integrations › Text messages and send a test"], "Administrator", LEADS),
    "SMS-BALANCE": ("sms", "critical", "The SMS account has no credit",
        "The provider refused to send because the account balance is empty.", ["The prepaid SMS balance ran out"],
        ["Top up the SMS account with the provider", "Then send a test from Integrations › Text messages"], "Finance / administrator", LEADS),
    "SMS-NUMBER": ("sms", "info", "The phone number can't receive texts",
        "The provider refused this one number.", ["Not a mobile number, or not in international format", "The country isn't enabled on the SMS account"],
        ["Check the customer's number (international format, e.g. +251911234567)", "Administrator: enable the country with the SMS provider"], "Agent / administrator", ()),
    "SMS-FAILED": ("sms", "warning", "A text message wasn't sent",
        "The SMS provider didn't accept the message.", ["The provider is down or returned an error", "Sender name not approved in that country"],
        ["See the provider's reason in the technical details", "Administrator: send a test from Integrations › Text messages"], "Administrator", ADMINS),
    # ---------------- AI
    "AI-KEY": ("ai", "critical", "The AI has no valid key",
        "AI replies to customers, suggested answers and summaries aren't available; customers go to people instead.",
        ["No Anthropic key entered", "The key was revoked or mistyped"], ["Administrator: enter the key in System settings › Integrations › AI and press Test"], "Administrator", LEADS),
    "AI-LIMIT": ("ai", "warning", "The AI provider is limiting our requests",
        "Too many AI requests in a short time; some were refused.", ["A traffic peak", "The account's rate limit is low"],
        ["Nothing to do for a short peak: customers go to people", "Administrator: ask Anthropic for a higher limit if it repeats"], "Administrator", ADMINS),
    "AI-UNAVAILABLE": ("ai", "warning", "The AI service isn't answering",
        "AI replies and suggestions are paused; customers go to people.", ["The AI service is down or slow", "No internet from this server"],
        ["Nothing for agents to do: conversations come to you", "IT: check the server can reach api.anthropic.com"], "IT", ADMINS),
    "AI-BUDGET": ("ai", "warning", "Today's AI budget is used up",
        "The AI stops answering customers until midnight; conversations go to people.", ["More AI traffic than planned"],
        ["Supervisors: expect more conversations in the Inbox", "Administrator: raise the daily budget in AI agent & safety › Safety limits if this is normal traffic"], "Administrator", LEADS),
    "AI-STOPPED": ("ai", "warning", "AI replies are stopped (emergency stop)",
        "An administrator stopped every AI reply to customers. All conversations and AI calls go to people.", ["Someone pressed Stop all AI replies"],
        ["Supervisors: expect more conversations and calls", "Administrator: press 'Let the AI answer again' in AI agent & safety when ready"], "Administrator", LEADS),
    # ---------------- speech
    "SPEECH-AUTH": ("speech", "critical", "The speech service refused our key",
        "The voice AI can't hear or speak; callers get the keypad menu and people.", ["Wrong Azure key or region"],
        ["Administrator: check key and region in Integrations › Speech and press Test"], "Administrator", ADMINS),
    "SPEECH-UNAVAILABLE": ("speech", "warning", "The speech service isn't answering",
        "The voice AI hands callers to people.", ["The speech service is down", "No internet from this server"], ["IT: check the speech service and the server's connection"], "IT", ADMINS),
    # ---------------- email
    "EMAIL-AUTH": ("email", "critical", "The email server refused our sign-in",
        "Voicemail, alerts, reports and password-reset emails aren't going out; they wait and are retried.",
        ["Wrong username or password", "Gmail/Microsoft need an app password or OAuth", "The mailbox is locked"],
        ["Administrator: System settings › Email server › Test connection", "Use an app password, or OAuth for Microsoft 365 / Google"], "Administrator", ADMINS),
    "EMAIL-UNREACHABLE": ("email", "critical", "The email server can't be reached",
        "Emails wait in the queue and are retried.", ["Wrong host or port", "The firewall blocks port 587/465", "The mail server is down"],
        ["Administrator: check host, port and encryption with Test connection", "IT: allow this server to reach the mail server"], "IT / administrator", ADMINS),
    "EMAIL-REJECTED": ("email", "warning", "An email was refused by the mail server",
        "The mail server wouldn't accept one message.", ["The sender address isn't allowed for this account", "The recipient address doesn't exist", "Message too large"],
        ["See the server's reason in the technical details", "Administrator: check the From address is allowed by the mail server"], "Administrator", ADMINS),
    # ---------------- messaging channels
    "WA-SEND": ("whatsapp", "warning", "A WhatsApp message wasn't delivered",
        "WhatsApp refused or couldn't take the message.", ["More than 24 hours since the customer's last message (only templates allowed)", "The access token expired",
                                                           "The number isn't on WhatsApp"],
        ["Agents: use an approved template if the 24-hour window is closed", "Administrator: check System settings › Messaging channels › WhatsApp › Test connection"], "Agent / administrator", ADMINS),
    "TG-SEND": ("telegram", "warning", "A Telegram message wasn't delivered",
        "Telegram refused or couldn't take the message.", ["The customer blocked the bot", "The bot token changed"],
        ["Administrator: Messaging channels › Telegram › Test connection"], "Administrator", ADMINS),
    "EMAIL-INBOX": ("email_inbox", "warning", "The shared email inbox can't be read",
        "New customer emails aren't arriving in the Inbox.", ["Wrong IMAP password", "The mailbox server is down"],
        ["Administrator: Messaging channels › Email inbox › Test connection"], "Administrator", ADMINS),
    # ---------------- phone
    "SIP-DOWN": ("sip", "critical", "A phone carrier isn't working",
        "Calls through this carrier fail; outgoing calls move to the next carrier if there is one.",
        ["Wrong username, password or realm (registration refused)", "Wrong host, port or transport", "The firewall blocks SIP or the carrier's address", "The carrier is down"],
        ["Administrator: Phone system › SIP carriers & trunks › Test connection; the status says which part fails", "Check the carrier's portal for the connection's status",
         "IT: open the SIP and media ports for the carrier's addresses"], "Administrator / IT", LEADS),
    "PHONE-SILENT": ("phone_system", "critical", "The phone server isn't reporting",
        "FastCC hasn't heard from the phone server for 5 minutes: calls may not be reaching agents.",
        ["The phone server (Asterisk) stopped", "The server restarted", "The phone server can't reach the platform"],
        ["IT: sudo fastpay-blue restart, then Phone system › Get calls working", "Supervisors: check agents' phones say 'Phone ready'"], "IT", LEADS),
    "PBX-NUMBER-CLASH": ("phone_system", "warning", "A phone number is set up twice",
        "The same FastPay number is in two organisations' Phone system › Numbers. Calls to it go to the first organisation only.",
        ["A number was copied into a second organisation (tenant)", "A test organisation still has a live number"],
        ["Administrator: remove the number from the organisation that shouldn't have it (Phone system › Numbers)"], "Administrator", ADMINS),
    "REC-PROCESS": ("phone_system", "warning", "A call recording couldn't be processed",
        "The recording is still on the phone server as it was recorded, but it wasn't compressed, encrypted or fingerprinted yet. FastCC tries again.",
        ["ffmpeg is missing on this server", "The recordings folder is full or not writable by FastCC", "The file is damaged"],
        ["IT: check free disk space and that FastCC can write to the recordings folder", "IT: install ffmpeg (sudo apt install ffmpeg)"], "IT", ADMINS),
    "REC-PAUSE": ("phone_system", "warning", "The recording couldn't be paused",
        "The phone system didn't accept the pause, so the recording continued. Ask the customer not to read card details aloud, or use the payment link instead.",
        ["The phone system's management connection isn't set up (CC_AMI_PASSWORD)", "The call ended or moved"],
        ["Try again", "IT: check Phone system › Get calls working"], "IT", ADMINS),
    "DIAL-REFUSED": ("dialing", "info", "This call wasn't allowed",
        "The outside call was refused by the calling rules.", ["The country or number type isn't allowed for your role", "A calling budget is used up", "The number is on the do-not-call list"],
        ["Read the reason shown", "Ask your supervisor if you need to call this number"], "Agent / supervisor", ()),
    # ---------------- customers
    "CUST-KYC-EXPIRED": ("customer", "info", "The customer's KYC has expired",
        "The customer can't send money until they renew their documents.", ["Their ID document passed its expiry date"],
        ["Ask them to update their documents in the app or at an agent", "Don't make changes to the account until KYC is valid"], "Agent", ()),
    "CUST-BLOCKED": ("customer", "info", "The customer's account is restricted or closed",
        "No transfers or changes are possible on this account.", ["The account was restricted, disabled or closed"],
        ["Follow the restricted-account script", "Don't tell the customer about any internal review; offer a case if they need help"], "Agent", ()),
    # ---------------- platform
    "SEC-SIGNIN-ATTACK": ("security", "critical", "Many failed sign-ins from one address",
        "Someone may be guessing passwords. FastCC slows them down and locks accounts; the server blocks the address for a while.",
        ["Password guessing from the internet", "A shared office address with several people who forgot their passwords"],
        ["Security administrator: check the address on the Security page; if it is your office, add it to PROTECT_IGNOREIP",
         "If it isn't yours: no action needed while it stays blocked; consider single sign-on with MFA for everyone"], "Security administrator", ADMINS),
    "SEC-SIP-ATTACK": ("security", "critical", "Many failed SIP sign-ins from one address",
        "Someone is trying phone extension passwords, usually to make expensive calls (toll fraud). The server blocks the address for a while.",
        ["Automated SIP scanning from the internet", "A desk phone or softphone with an old password, retrying"],
        ["Telephony administrator: if the address is one of your phones, give it the right password (Staff & access › phone sign-in)",
         "Otherwise: keep port 5061 open only to carriers and staff networks on the firewall"], "Telephony / security administrator", ADMINS),
    "SEC-BULK-EXPORT": ("security", "warning", "One person exported a lot of data in an hour",
        "Many exports or recording downloads by one account in an hour. It may be normal month-end work, or data leaving FastPay.",
        ["Month-end or audit work", "A shared or stolen account"],
        ["Security administrator: check with the person and their manager; the audit log on the Security page lists every export"], "Security administrator", ADMINS),
    "SEC-MASS-VIEWING": ("security", "warning", "One person opened an unusual number of customer records",
        "Far more customer records were opened by one account in an hour than the limit set on the Security page.",
        ["A busy shift", "Someone browsing customers without a reason", "A shared or stolen account"],
        ["Security administrator: check the audit log for that person; raise the limit on the Security page if this is normal"], "Security administrator", ADMINS),
    "BACKUP-FAILED": ("platform", "critical", "Last night's backup failed",
        "Nothing new is protected until a backup works again.", ["The backup folder is full", "The database couldn't be read", "The copy destination is unreachable"],
        ["IT: on the server run sudo fastpay-blue backup and read its message; log: /var/log/fastpay-blue/backup.log"], "IT", ADMINS),
    "BACKUP-OLD": ("platform", "critical", "No recent backup",
        "There is no good backup for longer than the limit on the Security page.", ["Backups are switched off", "The server was off at backup time", "Backups keep failing"],
        ["IT: sudo fastpay-blue backup now, then check /etc/fastpay-blue/backup.env (BACKUP_ENABLED=yes)"], "IT", ADMINS),
    "HA-PEER-DOWN": ("platform", "critical", "The second server can't be reached",
        "High availability: if this server fails now, nothing takes over.", ["The other server is off or restarting", "The network between the servers is down"],
        ["IT: on both servers run sudo fastpay-blue ha status", "Start the other server, then check that its database follows this one"], "IT", ADMINS),
    "HA-STANDBY-LAG": ("platform", "critical", "The standby server isn't up to date",
        "High availability: the standby's database is behind or not connected, so a failover now would lose recent changes.",
        ["The standby is off or its database stopped", "The network between the servers is slow", "The standby needs to rejoin after a failover"],
        ["IT: sudo fastpay-blue ha status on both servers", "After a failover: on the repaired server run sudo fastpay-blue ha rejoin"], "IT", ADMINS),
    "HA-SYNC-FAILED": ("platform", "warning", "Files aren't reaching the standby server",
        "Recordings, documents and settings added since the last good copy are only on this server.",
        ["The other server is off", "Its disk is full", "The servers no longer trust each other's key"],
        ["IT: read /var/log/fastpay-blue/ha-sync.log; sudo fastpay-blue ha status"], "IT", ADMINS),
    "HA-REJOIN": ("platform", "warning", "A server must rejoin after a failover",
        "This server was active before a failover. It stays stopped until it rejoins as the standby, so the two databases never both take changes.",
        ["A failover or drill happened"], ["IT: on this server run sudo fastpay-blue ha rejoin"], "IT", ADMINS),
    "HTTPS-CERT": ("platform", "warning", "The website's certificate needs attention",
        "Browsers warn staff, and WhatsApp (messages and calls) won't connect, while the certificate isn't trusted or is about to end.",
        ["The server still uses the placeholder address and a temporary certificate", "The renewal didn't work (the domain no longer points here, or port 80 is closed)"],
        ["IT: on the server run sudo fastpay-blue https --show", "To get a free trusted certificate: sudo fastpay-blue https --domain cc.yourdomain.com --letsencrypt"], "IT", ADMINS),
    "HTTPS-EXPIRED": ("platform", "critical", "The website's certificate has expired",
        "Browsers block FastCC for staff and WhatsApp stops delivering messages and calls.",
        ["The renewal didn't work (the domain no longer points here, or port 80 is closed)", "Your own certificate wasn't replaced in time"],
        ["IT: on the server run sudo fastpay-blue https --show, then sudo fastpay-blue https", "Log: /var/log/fastpay-blue/letsencrypt.log"], "IT", ADMINS),
    "PLATFORM-BUSY": ("platform", "warning", "FastCC was busy for a moment",
        "Another change was being saved at the same time, so this one wasn't. Nothing was lost.", ["Many changes at the same moment (on a laptop installation with the built-in database)"],
        ["Try again in a few seconds", "If it happens often, IT: move to the PostgreSQL database (installation guide, section 'Bigger sites')"], "You; IT if it repeats", ()),
    "PLATFORM-ERROR": ("platform", "critical", "Something went wrong in FastCC",
        "The request couldn't be completed. The error is recorded with its reference.", ["An unexpected error in FastCC"],
        ["Try again once", "If it happens again, give your supervisor the reference shown", "Administrator: Admin › System issues shows the technical details"], "Administrator / IT", ADMINS),
}


class Problem(HTTPException):
    """An error for the person on screen, explained. Raised from any API; the handler in main.py shapes the answer."""
    def __init__(self, status: int, code: str, detail: str = "", ref: str | None = None, **ctx):
        super().__init__(status, explain(code, detail, ref, **ctx))


def explain(code: str, detail: str = "", ref: str | None = None, **ctx) -> dict:
    sys_, sev, title, what, causes, fixes, who, _ = C.get(code, C["PLATFORM-ERROR"])
    fmt = lambda s: s.format(**ctx) if ctx else s  # noqa: E731
    out = {"code": code if code in C else "PLATFORM-ERROR", "system": sys_, "system_name": SYSTEMS[sys_], "severity": sev, "title": fmt(title), "what": fmt(what),
           "causes": [fmt(c) for c in causes], "fixes": [fmt(f) for f in fixes], "who": who, "detail": (detail or "")[:500], "ref": ref}
    out["message"] = f"{out['title']}. {out['what']}" + (f" (ref {ref})" if ref else "")
    return out


def notify_roles(code: str) -> tuple:
    return C.get(code, C["PLATFORM-ERROR"])[7]


# ------------------------------------------------------------------ system issues
def record(db: Session, code: str, detail: str = "", key: str = "", context: dict | None = None) -> dict:
    """Keep the problem as a system issue (one open issue per code and key) and tell the people who must act.
    Returns the explained problem with its reference. Never raises."""
    from .models import SystemIssue
    from .secrets_service import redact
    detail = redact(detail)                    # 9.3: a credential that slipped into an error message never reaches the issue list
    try:
        now = datetime.utcnow()
        k = (key or "")[:80]
        row = db.scalar(select(SystemIssue).where(SystemIssue.code == code, SystemIssue.key == k, SystemIssue.status == "open"))
        new = row is None
        if new:
            row = SystemIssue(code=code, key=k, system=C.get(code, C["PLATFORM-ERROR"])[0], severity=C.get(code, C["PLATFORM-ERROR"])[1],
                              ref=secrets.token_hex(3).upper(), count=0, first_seen=now, status="open")
            db.add(row)
        row.count = (row.count or 0) + 1
        row.last_seen = now
        row.detail = (_scrub(detail) or row.detail or "")[:1000]
        row.context = {**(row.context or {}), **(context or {})}
        db.flush()
        p = explain(code, detail, row.ref)
        if new and notify_roles(code) and row.severity != "info":
            from . import updates
            updates.post(db, "system", p["title"] + (f": {k}" if k and code == "SIP-DOWN" else ""), p["what"], roles=notify_roles(code), severity=row.severity,
                         link="/admin#issues", details={"code": code, "ref": row.ref, "causes": p["causes"], "fixes": p["fixes"], "who": p["who"], "system": p["system_name"]})
        return p
    except Exception:  # noqa: BLE001 - reporting a problem must never cause one
        log.exception("could not record problem %s", code)
        return explain(code, detail)


def _scrub(t: str) -> str:
    """No phone numbers, emails or long account numbers in an issue (it is about the system, not a customer)."""
    import re
    t = re.sub(r"[\w.+-]+@[\w-]+\.[\w.]+", "[email]", t or "")
    return re.sub(r"\+?\d[\d \-]{6,}\d", lambda m: "[number …" + re.sub(r"\D", "", m.group())[-2:] + "]", t)


def resolve(db: Session, code: str, key: str = "", by: str = "system") -> bool:
    """The system works again: close the open issue and say so."""
    from .models import SystemIssue
    try:
        row = db.scalar(select(SystemIssue).where(SystemIssue.code == code, SystemIssue.key == (key or "")[:80], SystemIssue.status == "open"))
        if not row:
            return False
        row.status, row.resolved_at, row.resolved_by = "resolved", datetime.utcnow(), by
        if notify_roles(code) and row.severity != "info":
            from . import updates
            p = explain(code)
            updates.post(db, "system", f"Working again: {SYSTEMS[row.system]}" + (f" ({row.key})" if row.key else ""),
                         f"Resolved: {p['title'].lower()}. It lasted {_dur(row.last_seen - row.first_seen)} and happened {row.count} time(s).",
                         roles=notify_roles(code), severity="good", link="/admin#issues", details={"code": code, "ref": row.ref})
        db.flush()
        return True
    except Exception:  # noqa: BLE001
        log.exception("could not resolve %s", code)
        return False


def resolve_any(db: Session, codes: tuple | list, key: str = "", by: str = "system") -> None:
    """After a successful call: close whichever of these issues is open (one query when nothing is)."""
    from .models import SystemIssue
    try:
        open_codes = [c for (c,) in db.execute(select(SystemIssue.code).where(SystemIssue.code.in_(list(codes)), SystemIssue.key == (key or "")[:80],
                                                                              SystemIssue.status == "open"))]
    except Exception:  # noqa: BLE001
        return
    for c in open_codes:
        resolve(db, c, key, by)


def status_of(e: Exception) -> int | None:
    """The HTTP status in an error such as 'Customer API answered 401' or an httpx.HTTPStatusError."""
    import re
    r = getattr(e, "response", None)
    if r is not None and getattr(r, "status_code", None):
        return int(r.status_code)
    m = re.search(r"answered (\d{3})|status(?: code)? (\d{3})|\b(4\d\d|5\d\d)\b", str(e))
    return int(next(g for g in m.groups() if g)) if m else None


def _dur(d: timedelta) -> str:
    m = int(d.total_seconds() // 60)
    return f"{m // 60} h {m % 60} min" if m >= 60 else f"{max(1, m)} min"


# ------------------------------------------------------------------ classifying errors from each system
def http_code(system: str, status: int | None, text: str = "", exc: Exception | None = None) -> str:
    """Pick the catalogue code for a failed call to an outside system."""
    t = (text or "").lower()
    timeout = exc is not None and "timeout" in type(exc).__name__.lower()
    unreachable = exc is not None and not timeout
    if system == "customer_api":
        if timeout:
            return "KYC-API-TIMEOUT"
        if unreachable or status is None or status >= 500:
            return "KYC-API-UNREACHABLE"
        if status in (401, 403):
            return "KYC-API-AUTH"
        return "KYC-API-BAD-ANSWER"
    if system == "sms":
        if status in (401, 403) or "auth" in t or "unauthori" in t or "invalid api key" in t:
            return "SMS-AUTH"
        if "balance" in t or "insufficient" in t or "credit" in t:
            return "SMS-BALANCE"
        if "invalid" in t and ("number" in t or "phone" in t or "recipient" in t):
            return "SMS-NUMBER"
        return "SMS-FAILED"
    if system == "ai":
        if status in (401, 403) or "no ai key" in t or "api key" in t:
            return "AI-KEY"
        if status == 429 or "rate" in t:
            return "AI-LIMIT"
        return "AI-UNAVAILABLE"
    if system == "speech":
        return "SPEECH-AUTH" if status in (401, 403) else "SPEECH-UNAVAILABLE"
    if system == "fastpay_connect":
        if unreachable or timeout:
            return "FPC-UNREACHABLE"
        if status == 404:
            return "FPC-NOT-FOUND"
        if status == 501:
            return "FPC-NOT-PROVIDED"
        if status in (401, 403) or "auth" in t:
            return "FPC-AUTH"
        return "FPC-UNAVAILABLE"
    if system == "email":
        if "auth" in t or "535" in t or "534" in t or "password" in t:
            return "EMAIL-AUTH"
        if "connect" in t or "timed out" in t or "refused" in t or "resolve" in t or "unreachable" in t:
            return "EMAIL-UNREACHABLE"
        return "EMAIL-REJECTED"
    return "PLATFORM-ERROR"


# ------------------------------------------------------------------ everyday errors, explained
PLAIN = {
    400: ("Check what you entered", ["Correct the value named in the message and try again"]),
    401: ("You're signed out", ["Sign in again; your work on this page may need to be repeated"]),
    403: ("You don't have permission for this", ["Ask a supervisor or administrator if your role should allow it"]),
    404: ("Not found", ["It may have been removed or renamed: reload the page", "Check the reference or name and try again"]),
    409: ("This clashes with something that already exists", ["Read the message, change the clashing value and try again"]),
    413: ("The file is too large", ["Use a smaller file"]),
    422: ("Check what you entered", ["Correct the fields named in the message"]),
    423: ("This is locked", ["Wait until it is unlocked or ask your supervisor"]),
    429: ("Too many attempts", ["Wait a minute and try again"]),
    502: ("A connected system answered with an error", ["Try again in a minute", "If it repeats, tell your supervisor the time and what you were doing"]),
    503: ("A connected system isn't available", ["Try again in a minute", "Administrator: Admin › System issues shows which system"]),
    504: ("A connected system took too long", ["Try again in a minute"]),
}


def plain(status: int, detail, path: str = "") -> dict:
    """Shape a plain error message the same way as a catalogued problem, so every screen can show what to do."""
    title, fixes = PLAIN.get(status, ("This couldn't be done", ["Read the message and try again", "If it repeats, tell your supervisor"]))
    msg = detail if isinstance(detail, str) else str(detail)
    return {"code": f"HTTP-{status}", "system": "platform", "system_name": SYSTEMS["platform"], "severity": "warning" if status >= 500 else "info",
            "title": title, "what": msg, "causes": [], "fixes": fixes, "who": "You" if status < 500 else "Administrator", "detail": "", "ref": None, "message": msg}


FIELD_WORDS = {"missing": "is required", "string_too_short": "is too short", "string_too_long": "is too long", "greater_than_equal": "is too small",
               "less_than_equal": "is too large", "int_parsing": "must be a whole number", "float_parsing": "must be a number", "bool_parsing": "must be yes or no",
               "date_from_datetime_parsing": "must be a date (YYYY-MM-DD)", "date_parsing": "must be a date (YYYY-MM-DD)", "string_pattern_mismatch": "isn't in the right format",
               "literal_error": "isn't one of the allowed values", "enum": "isn't one of the allowed values", "json_invalid": "isn't valid"}


def validation(errors: list) -> dict:
    """FastAPI's field errors in plain words: 'Amount is too large (at most 5000)'."""
    lines = []
    for e in errors[:8]:
        loc = [str(x) for x in e.get("loc", []) if x not in ("body", "query", "path")]
        name = (loc[-1] if loc else "value").replace("_", " ").capitalize()
        words = FIELD_WORDS.get(e.get("type", ""), (e.get("msg") or "isn't valid").lower())
        ctx = e.get("ctx") or {}
        lim = next((f"{k.replace('_', ' ')} {v}" for k, v in ctx.items() if k in ("ge", "le", "min_length", "max_length", "gt", "lt")), "")
        lim = lim.replace("ge ", "at least ").replace("le ", "at most ").replace("min length ", "at least ").replace("max length ", "at most ").replace("gt ", "more than ").replace("lt ", "less than ")
        lines.append(f"{name} {words}" + (f" ({lim}{' characters' if 'length' in str(ctx) else ''})" if lim else ""))
    msg = "; ".join(lines) or "Check what you entered"
    return {"code": "HTTP-422", "system": "platform", "system_name": SYSTEMS["platform"], "severity": "info", "title": "Check what you entered", "what": msg,
            "causes": [], "fixes": ["Correct the fields named and try again"], "who": "You", "detail": "", "ref": None, "message": msg}


def https_state(cert_file: str | None = None, settings_file: str | None = None) -> tuple[str, str] | None:
    """The server's web certificate: ("ok" | "temporary" | "ending" | "expired", detail). None on a laptop (no HTTPS)."""
    import os
    from pathlib import Path
    from cryptography import x509
    f = Path(cert_file or os.environ.get("CC_TLS_CERT", "/etc/fastpay-blue/tls/fullchain.pem"))
    try:
        cert = x509.load_pem_x509_certificate(f.read_bytes())
    except (OSError, ValueError):
        return None
    conf = {}
    try:
        for line in Path(settings_file or f.parent.parent / "https.env").read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                conf[k.strip()] = v.strip()
    except OSError:
        pass
    end = cert.not_valid_after_utc.replace(tzinfo=None)
    days = (end - datetime.utcnow()).days
    domain = conf.get("DOMAIN", "")
    if end <= datetime.utcnow():
        return "expired", f"ended {end:%d %b %Y %H:%M} UTC"
    if cert.issuer == cert.subject or domain == "fastcc.local":
        where = "the placeholder address fastcc.local" if domain == "fastcc.local" else (domain or "this server")
        return "temporary", f"a temporary self-signed certificate for {where}"
    renews = conf.get("CERT_SOURCE") == "letsencrypt"
    # certbot renews with about a third of the lifetime left (30 days of 90): under a sixth means renewals are failing
    life = (cert.not_valid_after_utc - cert.not_valid_before_utc).days
    if days < (max(3, life // 6) if renews else 14):
        return "ending", f"ends in {days} days ({end:%d %b %Y})" + ("; the automatic renewal hasn't worked" if renews else "")
    return "ok", f"valid until {end:%d %b %Y}"


def check_health(db: Session) -> dict:
    """Every minute (jobs): problems nobody would otherwise notice — a silent phone server, the AI stopped or out of budget."""
    from . import ai_safety, settings_store
    out = {}
    st = settings_store.get(db, "pbx_status") or {}
    if st.get("at"):
        try:
            age = datetime.utcnow() - datetime.fromisoformat(st["at"])
        except ValueError:
            age = timedelta(0)
        if age > timedelta(minutes=5):
            record(db, "PHONE-SILENT", f"last report from the phone server {int(age.total_seconds() // 60)} min ago ({st['at']} UTC)")
            out["phone"] = "silent"
        else:
            resolve(db, "PHONE-SILENT")
    https = https_state()
    if https:
        state, detail = https
        if state == "expired":
            record(db, "HTTPS-EXPIRED", detail)
        else:
            resolve(db, "HTTPS-EXPIRED")
        if state in ("temporary", "ending"):
            record(db, "HTTPS-CERT", detail)
        else:
            resolve(db, "HTTPS-CERT")
        out["https"] = state
    a = ai_safety.cfg(db)
    if a.get("kill_switch"):
        record(db, "AI-STOPPED", "emergency stop is on (AI agent & safety)")
        out["ai"] = "stopped"
    else:
        resolve(db, "AI-STOPPED")
    if a.get("enabled") and not a.get("kill_switch"):
        if not ai_safety.budget_left(db):
            record(db, "AI-BUDGET", f"daily budget {a.get('daily_token_budget')} tokens used", key=datetime.utcnow().date().isoformat())
            out["ai"] = "budget"
        else:
            resolve_any(db, ("AI-BUDGET",), key=datetime.utcnow().date().isoformat())
    return out
