"""SIP trunks (carriers), managed on the Phone system page (administrators).

Each trunk becomes PJSIP endpoint/auth/aor/registration/identify sections in fastpay_pjsip.conf, an entry in the SIP
access list, and a step in the outbound failover order (cc-dial-out in fastpay_dialplan.conf).

Passwords are write-only: the page never gets them back. They are stored encrypted with a key derived from PHONE_SECRET,
and the generated file carries only the encrypted value (@@SECRET:...@@); the PBX, which holds the same PHONE_SECRET,
decrypts it when it writes Asterisk's files (install-asterisk.sh --sync). Construction (Python standard library on both
sides): HMAC-SHA256 in counter mode as the key stream, encrypt-then-MAC with a separate HMAC-SHA256 key, random nonce.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import os
import re
import secrets as _secrets
import socket
import ssl
import time
import uuid

from sqlalchemy.orm import Session

from . import settings_store
from . import secrets_service as _sv

ID_RE = re.compile(r"^[a-z][a-z0-9]{1,15}$")
HOST_RE = re.compile(r"^(?=.{1,253}$)([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$")
USER_RE = re.compile(r"^[A-Za-z0-9_.+@-]{1,64}$")
E164_RE = re.compile(r"^\+[1-9]\d{6,14}$")
TRANSPORTS = {"tls": "TLS (encrypted, recommended)", "tcp": "TCP", "udp": "UDP"}
AUTH_MODES = {"register": "Username and password, with registration", "outbound": "Username and password, no registration",
              "ip": "IP address only (no password)"}
CODECS = {"opus": "Opus", "g722": "G.722 (HD voice)", "ulaw": "G.711 u-law", "alaw": "G.711 a-law", "g729": "G.729 (pass-through only)"}
DTMF = {"rfc4733": "RFC 4733 (recommended)", "info": "SIP INFO", "inband": "In-band"}
MEDIA = {"srtp": "Encrypted (SRTP)", "rtp": "Not encrypted (RTP)"}

# Starting points only: every value can be changed. Hosts and IP ranges come from the carrier's own portal.
PRESETS = {
    "twilio": {"label": "Twilio Elastic SIP Trunking", "host_hint": "yourtrunk.pstn.twilio.com", "port": 5061, "transport": "tls",
               "auth": "outbound", "media": "srtp", "codecs": ["ulaw", "alaw"], "dtmf": "rfc4733",
               "note": "Termination URI from Twilio's console; add Twilio's signalling IP ranges for incoming calls."},
    "telnyx": {"label": "Telnyx SIP trunking", "host_hint": "sip.telnyx.me", "port": 5061, "transport": "tls",
               "auth": "register", "media": "srtp", "codecs": ["g722", "alaw", "ulaw"], "dtmf": "rfc4733",
               "note": "In the Telnyx portal: Create SIP Connection, type Credentials; set the same SIP region there; Inbound: TLS and SRTP; "
                       "assign an Outbound Voice Profile and your numbers to the connection. Enter the connection's username and password here.",
               # 8.6: Telnyx's published SIP signalling addresses and media subnets (sip.telnyx.com, checked 28 Dec 2026). Calls are
               # accepted only from these addresses; pick the region closest to the server (Middle East or Europe for East Africa).
               "regions": {
                   "me": {"label": "Middle East (sip.telnyx.me): closest to Ethiopia and Kenya", "host": "sip.telnyx.me",
                          "signalling": ["185.246.43.128", "185.246.43.129", "185.246.43.0/24", "185.246.42.128", "185.246.42.129"]},
                   "eu": {"label": "Europe (sip.telnyx.eu)", "host": "sip.telnyx.eu", "signalling": ["185.246.41.140", "185.246.41.141"]},
                   "us": {"label": "United States (sip.telnyx.com)", "host": "sip.telnyx.com", "signalling": ["192.76.120.10", "64.16.250.10"]},
                   "ca": {"label": "Canada (sip.telnyx.ca)", "host": "sip.telnyx.ca", "signalling": ["192.76.120.31", "64.16.250.13"]},
                   "au": {"label": "Australia (sip.telnyx.com.au)", "host": "sip.telnyx.com.au", "signalling": ["103.115.244.145", "103.115.244.146"]},
                   "asia": {"label": "Asia, beta (sip.telnyx.asia)", "host": "sip.telnyx.asia", "signalling": ["103.115.244.158", "103.115.244.159"]}},
               "media_ips": ["36.255.198.128/25", "50.114.136.128/25", "50.114.144.0/21", "64.16.226.0/24", "64.16.227.0/24", "64.16.228.0/24",
                             "64.16.229.0/24", "64.16.230.0/24", "64.16.248.0/24", "64.16.249.0/24", "103.115.244.128/25", "103.115.247.0/24",
                             "185.246.41.128/25", "185.246.42.128/28", "185.246.43.0/24"]},
    "generic": {"label": "Other SIP carrier", "host_hint": "sip.carrier.example", "port": 5061, "transport": "tls",
                "auth": "register", "media": "srtp", "codecs": ["ulaw", "alaw"], "dtmf": "rfc4733",
                "note": "Use the host, port, credentials and IP ranges your carrier gives you."},
}

DEFAULT = {"id": "", "name": "", "provider": "generic", "enabled": True, "host": "", "port": 5061, "transport": "tls", "outbound_proxy": "",
           "auth": "register", "username": "", "auth_username": "", "realm": "", "password_set": False, "register_expiry": 3600,
           "from_domain": "", "from_user": "", "media": "srtp", "codecs": ["ulaw", "alaw"], "dtmf": "rfc4733",
           "signalling_ips": [], "media_ips": [], "caller_id": "", "max_channels": 0, "inbound": True, "outbound": True,
           # 8.4.6: the carrier's country, which destinations it carries, and how it wants numbers written
           "country": "", "prefixes": [], "number_format": "e164_plus", "tech_prefix": ""}
NUMBER_FORMATS = {"e164_plus": "+E.164 (+251911234567)", "e164": "E.164 without + (251911234567)",
                  "national": "National for its country (0911234567), 00 + number for others", "intl00": "00 + number (00251911234567)"}


class Invalid(ValueError):
    pass


# ------------------------------------------------------------------ secrets
def _keys(phone_secret: str | None = None) -> tuple[bytes, bytes]:
    from .pbx import secret
    s = (phone_secret if phone_secret is not None else secret()).encode()
    return hmac.new(s, b"fastpay-trunk-enc", hashlib.sha256).digest(), hmac.new(s, b"fastpay-trunk-mac", hashlib.sha256).digest()


def _stream(k: bytes, nonce: bytes, n: int) -> bytes:
    out, i = b"", 0
    while len(out) < n:
        out += hmac.new(k, nonce + i.to_bytes(4, "big"), hashlib.sha256).digest()
        i += 1
    return out[:n]


def seal(plain: str) -> str:
    ke, km = _keys()
    nonce, data = _secrets.token_bytes(16), plain.encode()
    ct = bytes(a ^ b for a, b in zip(data, _stream(ke, nonce, len(data))))
    tag = hmac.new(km, nonce + ct, hashlib.sha256).digest()[:16]
    return base64.urlsafe_b64encode(nonce + ct + tag).decode().rstrip("=")


def unseal(blob: str) -> str:
    """The platform's reader (integrations, tests, rotate); the PBX has its own copy of this (install-asterisk.sh).
    9.3: tries the current phone secret, then earlier ones (CC_PHONE_SECRET_PREVIOUS); the format stays the PBX's."""
    return unseal_with_index(blob)[0]


def unseal_with_index(blob: str) -> tuple[str, int]:
    from .secrets_service import sealing
    for i, k in enumerate(sealing.phone_keys("trunks") or [""]):
        try:
            return _unseal_one(blob, k), i
        except ValueError:
            continue
    raise ValueError("secret was changed or belongs to another PHONE_SECRET")


def _unseal_one(blob: str, phone_secret: str) -> str:
    ke, km = _keys(phone_secret)
    raw = base64.urlsafe_b64decode(blob + "=" * (-len(blob) % 4))
    nonce, ct, tag = raw[:16], raw[16:-16], raw[-16:]
    if not hmac.compare_digest(tag, hmac.new(km, nonce + ct, hashlib.sha256).digest()[:16]):
        raise ValueError("secret was changed or belongs to another PHONE_SECRET")
    return bytes(a ^ b for a, b in zip(ct, _stream(ke, nonce, len(ct)))).decode()


# ------------------------------------------------------------------ storage
def stored(db: Session) -> list[dict]:
    """The session tenant's carriers. A system session working for all tenants (the phone-system bundle) gets every tenant's,
    each marked with its tenant (8.4.7: the phone system is shared, carriers are per tenant)."""
    from . import db as dbm
    if db.info.get("tenant") == dbm.ALL:
        from .tenants import active_ids
        out = []
        for t in active_ids(db) or [settings_store.TENANT]:
            out += [dict(DEFAULT, **x, tenant=t) for x in settings_store.get(db, "trunks", tenant=t).get("list", [])]
        return out
    return [dict(DEFAULT, **t) for t in settings_store.get(db, "trunks").get("list", [])]


def public(t: dict) -> dict:
    """What the page sees: everything except the encrypted password."""
    out = {k: v for k, v in t.items() if k != "secret"}
    out["password_set"] = bool(t.get("secret"))
    return out


def endpoint(t: dict) -> str:
    return f"trunk_{t['id']}"


def _ips(v, field: str) -> list[str]:
    items = v if isinstance(v, list) else re.split(r"[\s,;]+", str(v or ""))
    out = []
    for x in (i.strip() for i in items):
        if not x:
            continue
        try:
            net = ipaddress.ip_network(x, strict=False)
        except ValueError:
            raise Invalid(f"{field}: \"{x}\" is not an IP address or range (e.g. 54.172.60.0/30)")
        if net.prefixlen < (16 if net.version == 4 else 32):
            raise Invalid(f"{field}: {x} is too wide; use the carrier's published ranges")
        out.append(str(net))
    if len(out) > 40:
        raise Invalid(f"{field}: at most 40 ranges")
    return out


def validate(v: dict, existing: dict | None, others: list[dict]) -> dict:
    """A trunk as sent by the page -> the stored form. Raises Invalid with a reason a person can act on."""
    t = dict(DEFAULT, **(existing or {}))
    for k in DEFAULT:
        if k in v and k not in ("id", "password_set"):
            t[k] = v[k]
    name = str(t["name"]).strip()
    if not 1 <= len(name) <= 40 or not re.fullmatch(r"[A-Za-z0-9 ._()-]+", name):
        raise Invalid("Name: 1-40 letters, digits, spaces, dots, dashes or brackets")
    t["name"] = name
    if existing is None:
        tid = str(v.get("id") or re.sub(r"[^a-z0-9]", "", name.lower())[:12] or "trunk")
        tid = tid if tid[:1].isalpha() else "t" + tid
        tid = tid if len(tid) >= 2 else "trunk" + tid
        base, n = tid[:12], 2
        while any(o["id"] == tid for o in others):
            tid, n = f"{base}{n}", n + 1
        if not ID_RE.match(tid):
            raise Invalid("Could not make a short name for this trunk; use letters in the name")
        t["id"] = tid
    if t["provider"] not in PRESETS:
        raise Invalid("Provider: choose one from the list")
    host = str(t["host"]).strip().lower()
    if not HOST_RE.match(host):
        try:
            ipaddress.ip_address(host)
        except ValueError:
            raise Invalid("Host: the carrier's SIP host name or IP address, e.g. sip.telnyx.com")
    t["host"] = host
    try:
        t["port"] = int(t["port"])
    except (TypeError, ValueError):
        raise Invalid("Port: a number, usually 5061 for TLS or 5060 for UDP/TCP")
    if not 1 <= t["port"] <= 65535:
        raise Invalid("Port: 1-65535")
    if t["transport"] not in TRANSPORTS:
        raise Invalid("Transport: TLS, TCP or UDP")
    proxy = str(t.get("outbound_proxy") or "").strip().lower()
    if proxy and not re.fullmatch(r"[a-z0-9.-]+(:\d{1,5})?", proxy):
        raise Invalid("Outbound proxy: host or host:port, or leave empty")
    t["outbound_proxy"] = proxy
    if t["auth"] not in AUTH_MODES:
        raise Invalid("Authentication: choose one from the list")
    for f in ("username", "auth_username", "from_user"):
        t[f] = str(t.get(f) or "").strip()
        if t[f] and not USER_RE.match(t[f]):
            raise Invalid(f"{f.replace('_', ' ').capitalize()}: letters, digits and . _ + @ - only")
    t["realm"] = str(t.get("realm") or "").strip()
    if t["realm"] and not HOST_RE.match(t["realm"]):
        raise Invalid("Realm: a domain name, or leave empty")
    fd = str(t.get("from_domain") or "").strip().lower()
    if fd and not HOST_RE.match(fd):
        raise Invalid("From domain: a domain name, or leave empty")
    t["from_domain"] = fd
    pw = v.get("password")
    if isinstance(pw, str) and pw != "":
        if len(pw) > 128 or any(ord(c) < 32 for c in pw):
            raise Invalid("Password: up to 128 characters, no line breaks")
        t["secret"] = seal(pw)
    if v.get("clear_password"):
        t.pop("secret", None)
    if t["auth"] in ("register", "outbound"):
        if not t["username"]:
            raise Invalid("Username: needed for username-and-password authentication")
        if not t.get("secret"):
            raise Invalid("Password: needed for username-and-password authentication (it is stored encrypted and never shown again)")
    try:
        t["register_expiry"] = int(t["register_expiry"])
    except (TypeError, ValueError):
        raise Invalid("Registration expiry: seconds, e.g. 3600")
    if not 60 <= t["register_expiry"] <= 86400:
        raise Invalid("Registration expiry: 60-86400 seconds")
    if t["media"] not in MEDIA:
        raise Invalid("Voice encryption: choose one from the list")
    if t["transport"] != "tls" and t["media"] == "srtp":
        raise Invalid("Encrypted voice (SRTP) needs the TLS transport; choose TLS or unencrypted voice")
    codecs = [c for c in (t.get("codecs") or []) if c in CODECS]
    if not codecs or len(set(codecs)) != len(codecs):
        raise Invalid("Codecs: choose at least one, each once")
    t["codecs"] = codecs
    if t["dtmf"] not in DTMF:
        raise Invalid("Keypad tones (DTMF): choose one from the list")
    t["signalling_ips"] = _ips(t.get("signalling_ips"), "Signalling IPs")
    t["media_ips"] = _ips(t.get("media_ips"), "Media IPs")
    if t["auth"] == "ip" and not t["signalling_ips"]:
        raise Invalid("Signalling IPs: needed for IP-address authentication (the carrier's published ranges)")
    cid = str(t.get("caller_id") or "").strip().replace(" ", "")
    if cid and not E164_RE.match(cid):
        raise Invalid("Caller ID: an E.164 number such as +18005550100, or leave empty to use the default")
    t["caller_id"] = cid
    try:
        t["max_channels"] = int(t.get("max_channels") or 0)
    except (TypeError, ValueError):
        raise Invalid("Maximum calls: a number, 0 = no limit")
    if not 0 <= t["max_channels"] <= 10000:
        raise Invalid("Maximum calls: 0-10000")
    for f in ("enabled", "inbound", "outbound"):
        t[f] = bool(t[f])
    from . import dialing
    t["country"] = str(t.get("country") or "").upper()
    if t["country"] and t["country"] not in dialing.COUNTRIES:
        raise Invalid("Country: choose one from the list, or leave empty")
    pf = []
    for p in (t.get("prefixes") if isinstance(t.get("prefixes"), list) else re.split(r"[\s,;]+", str(t.get("prefixes") or ""))):
        p = str(p).strip()
        if not p:
            continue
        p = "+" + "".join(c for c in p if c.isdigit())
        if not dialing.PREFIX_RE.match(p) and not re.fullmatch(r"\+[1-9]\d{0,9}", p):
            raise Invalid(f"Destinations it carries: {p} isn't a prefix such as +251 or +1")
        if p not in pf:
            pf.append(p)
    t["prefixes"] = pf
    if t["number_format"] not in NUMBER_FORMATS:
        raise Invalid("Number format: choose one from the list")
    if t["number_format"] == "national" and not t["country"]:
        raise Invalid("Number format “national” needs the carrier's country")
    tp = str(t.get("tech_prefix") or "").strip()
    if tp and not re.fullmatch(r"[0-9#*]{1,8}", tp):
        raise Invalid("Technical prefix: up to 8 digits (some carriers want one in front of every number), or leave empty")
    t["tech_prefix"] = tp
    t.pop("password_set", None)
    return t


def carries(t: dict, number_or_prefix: str) -> bool:
    """Does this outbound trunk carry calls to this destination? An empty list = every allowed destination."""
    return not t.get("prefixes") or any(number_or_prefix.startswith(p) or p.startswith(number_or_prefix) for p in t["prefixes"])


def format_lines(t: dict, var: str = "ARG1") -> list[str]:
    """Dialplan lines that put the number in ${D} the way this carrier wants it (var holds E.164)."""
    from . import dialing
    f, tech = t.get("number_format") or "e164_plus", t.get("tech_prefix") or ""
    if f == "e164":
        expr = f"${{{var}:1}}"
    elif f == "intl00":
        expr = f"00${{{var}:1}}"
    elif f == "national":
        cc = dialing.cc_of(t["country"])
        expr = f'${{IF($["${{{var}:0:{len(cc) + 1}}}"="+{cc}"]?0${{{var}:{len(cc) + 1}}}:00${{{var}:1}})}}'
    else:
        expr = f"${{{var}}}"
    return [f" same => n,Set(D={tech}{expr})"]


# ------------------------------------------------------------------ config generation
_dns_cache: dict[str, tuple[float, list[str]]] = {}


def resolve(host: str) -> list[str]:
    """The carrier host's IPv4 addresses (cached an hour), used when no signalling ranges are given."""
    try:
        ipaddress.ip_address(host)
        return [host]
    except ValueError:
        pass
    hit = _dns_cache.get(host)
    if hit and time.time() - hit[0] < 3600:
        return hit[1]
    try:
        socket.setdefaulttimeout(3)
        ips = sorted({ai[4][0] for ai in socket.getaddrinfo(host, None, socket.AF_INET)})
    except OSError:
        ips = []
    finally:
        socket.setdefaulttimeout(None)
    _dns_cache[host] = (time.time(), ips)
    return ips


def inbound_ips(t: dict) -> list[str]:
    return t["signalling_ips"] or [f"{ip}/32" for ip in resolve(t["host"])]


def uri(t: dict) -> str:
    scheme = "sips" if t["transport"] == "tls" else "sip"
    tp = "" if t["transport"] == "udp" else f";transport={t['transport']}"
    return f"{scheme}:{t['host']}:{t['port']}{tp}"


def active(db: Session) -> list[dict]:
    return [t for t in stored(db) if t["enabled"]]


def pjsip(db: Session) -> list[str]:
    """Transports for UDP/TCP (only if a trunk uses them), the SIP access list, then each enabled trunk."""
    ts = active(db)
    out = ["; ---- SIP trunks (Phone system page > SIP trunks) and who may send SIP to this server ----"]
    for tp in ("udp", "tcp"):
        if any(t["transport"] == tp for t in ts):
            out += [f"[transport-{tp}]", "type = transport", f"protocol = {tp}", "bind = 0.0.0.0:5060", "allow_reload = yes",
                    "external_media_address = @@ENV:PBX_PUBLIC_IP@@", "external_signaling_address = @@ENV:PBX_PUBLIC_IP@@",
                    "local_net = @@ENV:AGENT_CIDR@@", ""]
    out += ["[acl-sip]", "type = acl", "deny = 0.0.0.0/0.0.0.0"]
    for t in ts:
        for ip in inbound_ips(t):
            out.append(f"permit = {ip}   ; {t['name']}")
    out += ["permit = @@ENV:AGENT_CIDR@@", "permit = @@ENV:APP_PRIVATE_IP@@/32", ""]
    for t in ts:
        e, a = endpoint(t), t["auth"] != "ip"
        out += [f"; {t['name']} ({PRESETS[t['provider']]['label']})", f"[{e}]", "type = endpoint", f"transport = transport-{t['transport']}",
                "context = from-trunk", "disallow = all", f"allow = {','.join(t['codecs'])}",
                "geoloc_outgoing_call_profile = cc-geo-out",     # sends a location only when the call carries one (emergency calls)
                f"media_encryption = {'sdes' if t['media'] == 'srtp' else 'no'}", "direct_media = no", "rtp_symmetric = yes", "force_rport = yes",
                "rewrite_contact = yes", "send_pai = yes", "trust_id_inbound = yes", "send_connected_line = no", f"dtmf_mode = {t['dtmf']}",
                f"aors = {e}", f"from_domain = {t['from_domain'] or t['host']}"]
        if t["from_user"]:
            out.append(f"from_user = {t['from_user']}")
        if t["outbound_proxy"]:
            out.append(f"outbound_proxy = sip:{t['outbound_proxy']}\\;lr")
        if a:
            out += [f"outbound_auth = {e}_auth", f"[{e}_auth]", "type = auth", "auth_type = userpass",
                    f"username = {t['auth_username'] or t['username']}", f"password = @@SECRET:{t['secret']}@@"]
            if t["realm"]:
                out.append(f"realm = {t['realm']}")
        out += [f"[{e}]", "type = aor", f"contact = {uri(t)}", "qualify_frequency = 30", "qualify_timeout = 5"]
        if t["auth"] == "register":
            out += [f"[{e}_reg]", "type = registration", f"transport = transport-{t['transport']}", f"outbound_auth = {e}_auth",
                    f"server_uri = {uri(t)}", f"client_uri = {'sips' if t['transport'] == 'tls' else 'sip'}:{t['username']}@{t['realm'] or t['host']}",
                    f"contact_user = {t['username']}", f"expiration = {t['register_expiry']}", "retry_interval = 60",
                    "forbidden_retry_interval = 600", "fatal_retry_interval = 600", "max_retries = 10000", "line = yes", f"endpoint = {e}"]
            if t["outbound_proxy"]:
                out.append(f"outbound_proxy = sip:{t['outbound_proxy']}\\;lr")
        ips = inbound_ips(t)
        if t["inbound"] and ips:
            out += [f"[{e}_identify]", "type = identify", f"endpoint = {e}"] + [f"match = {ip}" for ip in ips]
        out.append("")
    return out


def _dial_block(ts: list[dict], label: str) -> list[str]:
    out = []
    for i, t in enumerate(ts):
        e, mx = endpoint(t), t["max_channels"]
        if mx:
            out.append(f' same => n,GotoIf($[${{GROUP_COUNT({e}@cc-trunks)}} >= {mx}]?{label}{i})')
        out += [f" same => n,Set(GROUP(cc-trunks)={e})",
                f" same => n,Set(CALLERID(num)={t['caller_id'] or '${OUTBOUND_CID}'})"] + format_lines(t) + [
                f" same => n,Dial(PJSIP/${{D}}@{e},${{ARG2}},${{ARG3}})",
                ' same => n,GotoIf($["${DIALSTATUS}" = "CHANUNAVAIL" | "${DIALSTATUS}" = "CONGESTION"]?' + f"{label}{i})",
                " same => n,Return()", f" same => n({label}{i}),NoOp({t['name']}: ${{IF($[${{LEN(${{DIALSTATUS}})}}]?${{DIALSTATUS}}:full)}}, trying the next trunk)"]
    return out + [" same => n,Set(DIALSTATUS=CHANUNAVAIL)", " same => n,Return()", ""]


def tenant_dialplan(db: Session, sfx: str = "") -> list[str]:
    """cc-dial-out<sfx>: this tenant's outbound trunks in failover order (call forwarding and ring-group members outside)."""
    ts = [t for t in active(db) if t["outbound"]]
    return [f"[cc-dial-out{sfx}]", "; ARG1 = number (E.164), ARG2 = ring seconds, ARG3 = Dial() options. Sets DIALSTATUS; CHANUNAVAIL if no trunk could take it.",
            "exten => s,1,NoOp(Outbound ${ARG1}: " + (", ".join(t["name"] for t in ts) or "no trunk enabled") + ")"] + _dial_block(ts, "next")


def dialplan(db: Session) -> list[str]:
    """Kept for callers of the old name: this tenant's part and the shared part."""
    return tenant_dialplan(db) + global_dialplan(db)


def global_dialplan(db: Session) -> list[str]:
    """Shared by every tenant (8.4.7).
    cc-outbound / cc-out: every outside call asks the platform first (AGI fastpay-outbound, app/dialing_policy.py): destinations,
    blocked prefixes, rules by role/department/queue/person, calls at once, budgets, longest call, carriers in order and the
    number in each carrier's format. Refused or platform unreachable = no call (emergency numbers never come here).
    cc-trunk-in / cc-e164: count incoming calls per trunk, refuse those over its limit, and write the called number (DID) and
    the caller's number in E.164 whatever format the carrier uses. cc-trunk-test: one test call through one trunk."""
    from . import dialing
    out = ["[cc-outbound]", "; Outside numbers: the platform decides each call (app/dialing_policy.py). 6+ digits, + or 00.",
           "exten => _+X.,1,Gosub(cc-out,s,1(${EXTEN}))", " same => n,Hangup()",
           "exten => _XXXXXX.,1,Gosub(cc-out,s,1(${EXTEN}))", " same => n,Hangup()", "",
           "[cc-out]", "; ARG1 = the number as dialled. The platform answers with CC_OUT_* (see dialing_policy.decide).",
           "exten => s,1,NoOp(Outbound ${ARG1} by ${CHANNEL(endpoint)} tenant ${CC_TENANT})",
           " same => n,Set(CC_OUT_OK=0)", " same => n,Set(CC_OUT_REASON=The platform didn't answer)",
           " same => n,AGI(${OUT_POLICY},number=${ARG1},ext=${IF($[\"${ARG2}\" != \"\"]?${ARG2}:${CHANNEL(endpoint)})})",
           ' same => n,GotoIf($["${CC_OUT_OK}" != "1"]?refused)',
           " same => n,Set(CC_T0=${EPOCH})", " same => n,Set(CC_DIR=out)", " same => n,Set(__CC_OUT_ID=${CC_OUT_ID})",
           " same => n,Set(CC_AGENT_EXT=${CHANNEL(endpoint)})", " same => n,Set(CHANNEL(hangup_handler_push)=cc-report,s,1)",
           ' same => n,GosubIf($["${RECORD_CALLS}"="yes"]?cc-record,s,1)',
           " same => n,AGI(${CALL_EVENT},event=dialing,caller=${CC_OUT_NUMBER},agent_ext=${CC_AGENT_EXT})", " same => n,Set(CDR(userfield)=${CC_CALL_ID})",
           " same => n,Set(LIMIT_WARNING_FILE=cc-one-minute-left)",
           ' same => n,Set(OPTS=T${IF($[${CC_OUT_LIMIT} > 0]?L(${CC_OUT_LIMIT}:60000):)})',
           " same => n,Set(I=1)",
           " same => n(next),GotoIf($[${I} > ${CC_OUT_N}]?failed)",
           ' same => n,ExecIf($["${CC_OUT_CID_${I}}" != ""]?Set(CALLERID(num)=${CC_OUT_CID_${I}}):Set(CALLERID(num)=${OUTBOUND_CID}))',
           " same => n,Set(GROUP(cc-trunks)=${CC_OUT_TRUNK_${I}})",
           " same => n,Dial(${CC_OUT_DIAL_${I}},60,${OPTS})",
           ' same => n,GotoIf($["${DIALSTATUS}" = "CHANUNAVAIL" | "${DIALSTATUS}" = "CONGESTION"]?retry)',
           " same => n,Hangup()",
           " same => n(retry),Set(I=$[${I} + 1])", " same => n,Goto(next)",
           " same => n(failed),Playback(cc-all-carriers-busy)", " same => n,Hangup(34)",
           " same => n(refused),NoOp(Refused: ${CC_OUT_REASON})", " same => n,Answer()", " same => n,Playback(cc-call-not-allowed)", " same => n,Hangup(21)", ""]
    # inbound: limits and number formats
    out += ["", "[cc-trunk-in]", "; Run first for every call from a carrier: counts it against its trunk's limit, then sets CC_DID and the caller's",
            "; number in E.164 (ARG1 = the number the carrier sent). Carriers that write national numbers get their country's code.",
            "exten => s,1,Set(GROUP(cc-trunks)=${CHANNEL(endpoint)})", " same => n,Set(CC_NCC=)"]
    for t in active(db):
        e = endpoint(t)
        if t["max_channels"]:
            out.append(f' same => n,GotoIf($["${{CHANNEL(endpoint)}}" = "{e}" & ${{GROUP_COUNT({e}@cc-trunks)}} > {t["max_channels"]}]?full)')
        if t.get("country"):
            out.append(f' same => n,ExecIf($["${{CHANNEL(endpoint)}}" = "{e}"]?Set(CC_NCC={dialing.cc_of(t["country"])}))')
    out += [" same => n,Gosub(cc-e164,s,1(${ARG1},${CC_NCC}))", " same => n,Set(CC_DID=${GOSUB_RETVAL})",
            ' same => n,ExecIf($["${CALLERID(num)}" != ""]?Gosub(cc-e164,s,1(${CALLERID(num)},${CC_NCC})))',
            ' same => n,ExecIf($["${CALLERID(num)}" != ""]?Set(CALLERID(num)=${GOSUB_RETVAL}))',
            " same => n,Return()", " same => n(full),NoOp(Trunk ${CHANNEL(endpoint)} is at its call limit)", " same => n,Hangup(34)", "",
            "[cc-e164]", "; ARG1 = a number as a carrier wrote it, ARG2 = the carrier's country code (or empty). Returns E.164.",
            "exten => s,1,Set(LOCAL(N)=${FILTER(+0123456789,${ARG1})})", ' same => n,GotoIf($["${N:0:1}" = "+"]?done)',
            ' same => n,GotoIf($["${N:0:2}" = "00"]?intl)', ' same => n,GotoIf($["${ARG2}" != "" & "${N:0:1}" = "0"]?nat)',
            ' same => n,GotoIf($["${ARG2}" != "" & ${LEN(${N})} <= 10 & "${N:0:${LEN(${ARG2})}}" != "${ARG2}"]?bare)',
            ' same => n,GotoIf($["${ARG2}" = "" & ${LEN(${N})} = 10]?nanp)', " same => n,Set(LOCAL(N)=+${N})", " same => n,Goto(done)",
            " same => n(intl),Set(LOCAL(N)=+${N:2})", " same => n,Goto(done)", " same => n(nat),Set(LOCAL(N)=+${ARG2}${N:1})", " same => n,Goto(done)",
            " same => n(bare),Set(LOCAL(N)=+${ARG2}${N})", " same => n,Goto(done)", " same => n(nanp),Set(LOCAL(N)=+1${N})",
            " same => n(done),Return(${N})", ""]
    # test calls (Phone system > SIP trunks > Test call): Local/<id>*<trunk>*<digits>@cc-trunk-test
    out += ["[cc-trunk-test]", "; One test call through one trunk. The result goes into the global CCTEST_<id>, which the platform reads (ARI).",
            "exten => _X.,1,Set(TID=${CUT(EXTEN,*,1)})", " same => n,Set(TT=${CUT(EXTEN,*,2)})", " same => n,Set(N=+${CUT(EXTEN,*,3)})",
            " same => n,Set(GLOBAL(CCTEST_${TID})=dialing)", " same => n,Set(D=)"]
    for t in stored(db):
        if not t["enabled"] or not t["outbound"]:
            continue
        out += [f' same => n,GotoIf($["${{TT}}" != "{t["id"]}"]?not_{t["id"]})'] + [x.replace("ARG1", "N") for x in format_lines(t, "N")] + [
                f" same => n,Set(EP={endpoint(t)})", f" same => n,Set(CALLERID(num)={t['caller_id'] or '${OUTBOUND_CID}'})", " same => n,Goto(dial)",
                f" same => n(not_{t['id']}),NoOp()"]
    out += [' same => n,Set(GLOBAL(CCTEST_${TID})=NOTRUNK||0|)', " same => n,Hangup()",
            " same => n(dial),Set(CHANNEL(hangup_handler_push)=cc-trunk-test-done,s,1(${TID}))   ; also when the 6-second limit ends the call",
            " same => n,Dial(PJSIP/${D}@${EP},30,gL(6000))", " same => n,Hangup()", "",
            "[cc-trunk-test-done]", "exten => s,1,Set(K=${HANGUPCAUSE_KEYS()})",
            " same => n,Set(GLOBAL(CCTEST_${ARG1})=${IF($[${LEN(${DIALSTATUS})}]?${DIALSTATUS}:CANCEL)}|${HANGUPCAUSE}|${ANSWEREDTIME}|${HANGUPCAUSE(${K},tech)})",
            " same => n,Return()", "",
            "[cc-trunk-test-hold]", "; The other end of a test call: silence until the test cuts it.", "exten => s,1,Answer()", " same => n,Wait(10)", " same => n,Hangup()", ""]
    return out


def firewall_ips(db: Session) -> dict:
    ts = active(db)
    sig = sorted({ip for t in ts for ip in inbound_ips(t)})
    med = sorted({ip for t in ts for ip in (t["media_ips"] or inbound_ips(t))})
    return {"signalling": sig, "media": med}


# ------------------------------------------------------------------ status from the PBX
REG_RE = re.compile(r"^\s*(trunk_[a-z0-9]+)_reg/\S+\s+\S+\s+(\w+)", re.M)
CONTACT_RE = re.compile(r"^\s*Contact:\s+(trunk_[a-z0-9]+)/\S+\s+\S+\s+(Avail|Unavail|NonQual|Unknown|Created|Removed|Reachable|Unreachable)\s*([\d.]+)?", re.M)


def parse_status(registrations: str, contacts: str) -> dict:
    out: dict[str, dict] = {}
    for e, state in REG_RE.findall(registrations or ""):
        out.setdefault(e, {})["registration"] = state
    for e, state, rtt in CONTACT_RE.findall(contacts or ""):
        d = out.setdefault(e, {})
        d["reachable"] = state in ("Avail", "Reachable")
        d["contact"] = state
        if rtt:
            d["rtt_ms"] = round(float(rtt))
    return out


def status_for(t: dict, st: dict | None) -> dict:
    """One line a person can act on."""
    if not t["enabled"]:
        return {"level": "off", "text": "Switched off"}
    if not st or not st.get("at"):
        return {"level": "unknown", "text": "Waiting for the phone server (updates every minute)"}
    s = (st.get("trunks") or {}).get(endpoint(t), {})
    reg, reach = s.get("registration"), s.get("reachable")
    rtt = f" · {s['rtt_ms']} ms" if s.get("rtt_ms") is not None else ""
    if t["auth"] == "register":
        if reg == "Registered":
            return {"level": "good", "text": "Registered" + (", reachable" + rtt if reach else "")}
        if reg in ("Rejected",):
            return {"level": "bad", "text": "Registration refused: check the username, password and realm"}
        if reg:
            return {"level": "warn", "text": f"Registration {reg.lower()}: the carrier hasn't accepted it yet"}
    if reach:
        return {"level": "good", "text": "Reachable" + rtt}
    if reach is False:
        return {"level": "bad", "text": "Not answering: check the host, port, transport and firewall"}
    return {"level": "unknown", "text": "No answer yet from the phone server about this trunk"}


# ------------------------------------------------------------------ connection test (from this server)
def test(t: dict) -> list[dict]:
    """DNS, network connection (and TLS certificate), then a SIP OPTIONS request. Each step: ok/warn/fail + a sentence."""
    steps: list[dict] = []
    host, port, tp = t["host"], t["port"], t["transport"]
    try:
        ips = [ai[4][0] for ai in socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_DGRAM if tp == "udp" else socket.SOCK_STREAM)]
        ips = sorted(set(ips))
        steps.append({"step": "Name lookup", "result": "ok", "detail": f"{host} is {', '.join(ips[:4])}"})
    except OSError as e:
        steps.append({"step": "Name lookup", "result": "fail", "detail": f"{host} could not be found ({e.strerror or e}). Check the spelling."})
        return steps
    ip = ips[0]
    call_id, branch, tag = uuid.uuid4().hex, "z9hG4bK" + uuid.uuid4().hex[:16], uuid.uuid4().hex[:10]
    scheme = "sips" if tp == "tls" else "sip"
    msg = (f"OPTIONS {scheme}:{host}:{port} SIP/2.0\r\nVia: SIP/2.0/{tp.upper()} 0.0.0.0:5060;branch={branch};rport\r\n"
           f"Max-Forwards: 70\r\nFrom: <{scheme}:test@{t['from_domain'] or host}>;tag={tag}\r\nTo: <{scheme}:{host}>\r\n"
           f"Call-ID: {call_id}\r\nCSeq: 1 OPTIONS\r\nUser-Agent: PBX\r\nAccept: application/sdp\r\nContent-Length: 0\r\n\r\n").encode()
    t0 = time.monotonic()
    try:
        if tp == "udp":
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(4)
            s.sendto(msg, (ip, port))
            steps.append({"step": "Network", "result": "ok", "detail": f"UDP packet sent to {ip}:{port} (UDP has no connection to check)"})
            data = s.recv(4096)
        else:
            raw = socket.create_connection((ip, port), timeout=5)
            if tp == "tls":
                ctx = ssl.create_default_context()
                try:
                    s = ctx.wrap_socket(raw, server_hostname=host)
                    cert = s.getpeercert() or {}
                    steps.append({"step": "Network and TLS", "result": "ok",
                                  "detail": f"Connected to {ip}:{port}; certificate valid for {host} until {cert.get('notAfter', '?')}"})
                except ssl.SSLCertVerificationError as e:
                    raw.close()
                    raw = socket.create_connection((ip, port), timeout=5)
                    ctx2 = ssl.create_default_context()
                    ctx2.check_hostname, ctx2.verify_mode = False, ssl.CERT_NONE
                    s = ctx2.wrap_socket(raw, server_hostname=host)
                    steps.append({"step": "Network and TLS", "result": "warn",
                                  "detail": f"Connected to {ip}:{port}, but the certificate isn't trusted ({e.verify_message}). Carriers normally have a trusted one."})
            else:
                s = raw
                steps.append({"step": "Network", "result": "ok", "detail": f"Connected to {ip}:{port} over TCP"})
            s.settimeout(5)
            s.sendall(msg)
            data = s.recv(4096)
        ms = round((time.monotonic() - t0) * 1000)
        line = data.split(b"\r\n", 1)[0].decode(errors="replace")
        m = re.match(r"SIP/2\.0 (\d{3}) ?(.*)", line)
        if not m:
            steps.append({"step": "SIP", "result": "fail", "detail": f"Answered, but not with SIP: {line[:80]}"})
        else:
            code = int(m.group(1))
            if code < 300:
                steps.append({"step": "SIP", "result": "ok", "detail": f"The carrier answered {code} {m.group(2)} in {ms} ms"})
            elif code in (401, 403, 404, 405, 407, 488, 501):
                steps.append({"step": "SIP", "result": "ok", "detail": f"The carrier's SIP server answered ({code} {m.group(2)}, {ms} ms): it is alive and reachable. "
                                                                    "Some carriers refuse test requests from unknown addresses; registration and calls use your credentials."})
            else:
                steps.append({"step": "SIP", "result": "warn", "detail": f"The carrier answered {code} {m.group(2)} ({ms} ms)"})
        s.close()
    except socket.timeout:
        steps.append({"step": "SIP" if tp == "udp" else "Network", "result": "fail",
                      "detail": f"No answer from {ip}:{port} within 5 seconds. Check the port and transport, and that this server's public IP is allowed in the carrier's portal."})
    except ConnectionRefusedError:
        steps.append({"step": "Network", "result": "fail", "detail": f"{ip}:{port} refused the connection: wrong port or transport?"})
    except OSError as e:
        steps.append({"step": "Network", "result": "fail", "detail": f"Could not reach {ip}:{port}: {e.strerror or e}"})
    return steps


def render_number(t: dict, n: str) -> str:
    """How this carrier receives the E.164 number n (same rules as format_lines)."""
    from . import dialing
    f, tech = t.get("number_format") or "e164_plus", t.get("tech_prefix") or ""
    if f == "e164":
        return tech + n[1:]
    if f == "intl00":
        return tech + "00" + n[1:]
    if f == "national":
        cc = dialing.cc_of(t["country"])
        return tech + ("0" + n[1 + len(cc):] if n.startswith("+" + cc) else "00" + n[1:])
    return tech + n


DIALSTATUS_TEXT = {"ANSWER": "Answered: the carrier connected the call", "BUSY": "Busy: the carrier reached the number and it was busy",
                   "NOANSWER": "Rang with no answer: the carrier reached the number", "CANCEL": "Cancelled",
                   "CONGESTION": "Refused by the carrier", "CHANUNAVAIL": "The carrier couldn't be reached, or refused the call",
                   "NOTRUNK": "This trunk isn't in the phone system yet (it applies changes within a minute)"}
CAUSES = {1: "unallocated number", 3: "no route to destination", 16: "normal clearing", 17: "user busy", 18: "no user responding",
          19: "no answer", 21: "call rejected (often: not allowed, or caller ID refused)", 27: "destination out of order", 28: "invalid number format",
          34: "no circuit available (carrier capacity)", 38: "network out of order", 41: "temporary failure", 42: "switching equipment congestion",
          50: "facility not subscribed (destination not on the carrier's plan)", 57: "bearer capability not authorized", 58: "bearer capability not available",
          65: "codec not supported", 88: "incompatible destination", 102: "timeout", 127: "interworking, unspecified"}


async def test_call(t: dict, n: str, wait_s: int = 45) -> dict:
    """One real call through this trunk via ARI (Local channel into [cc-trunk-test]); answered calls are cut after 6 seconds.
    The dialplan writes DIALSTATUS|cause|seconds|SIP reason into the global CCTEST_<id>, which this polls."""
    import asyncio

    import httpx
    url = os.environ.get("CC_ARI_URL", "").rstrip("/")
    if not url:
        return {"ok": False, "result": "not_connected", "detail": "The phone system isn't connected to the platform (CC_ARI_URL)."}
    auth = (os.environ.get("CC_ARI_USER", ""), _sv.secret("pbx/ari-password", "trunks"))
    tid = str(int(time.time() * 1000) % 10 ** 10) + f"{_secrets.randbelow(100):02d}"
    ext = f"{tid}*{t['id']}*{n[1:]}"
    t0 = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=6) as c:
            r = await c.post(f"{url}/ari/channels", auth=auth, params={"endpoint": f"Local/{ext}@cc-trunk-test/n", "context": "cc-trunk-test-hold",
                                                                         "extension": "s", "priority": 1, "timeout": 40,
                                                                         "callerId": f"Trunk test <{t.get('caller_id') or ''}>"})
            if r.status_code >= 400:
                return {"ok": False, "result": "refused", "detail": f"The phone system refused the test call (HTTP {r.status_code}): {r.text[:120]}"}
            val, ring_at = "", None
            while time.monotonic() - t0 < wait_s:
                await asyncio.sleep(1)
                g = await c.get(f"{url}/ari/asterisk/variable", auth=auth, params={"variable": f"CCTEST_{tid}"})
                val = (g.json().get("value") or "") if g.status_code == 200 else ""
                if val and val != "dialing":
                    break
            await c.post(f"{url}/ari/asterisk/variable", auth=auth, params={"variable": f"CCTEST_{tid}", "value": ""})
    except httpx.HTTPError as e:
        return {"ok": False, "result": "not_connected", "detail": f"The phone system isn't answering ({type(e).__name__})."}
    secs = round(time.monotonic() - t0, 1)
    if not val or val == "dialing":
        return {"ok": False, "result": "timeout", "detail": f"No result after {wait_s} s: the call may still be ringing at the carrier."}
    st, cause, talk, sip = (val.split("|") + ["", "", "", ""])[:4]
    try:
        cause_i = int(cause or 0)
    except ValueError:
        cause_i = 0
    words = DIALSTATUS_TEXT.get(st, st)
    extra = []
    if sip:
        extra.append(sip.strip())
    if cause_i and st != "ANSWER":
        extra.append(f"cause {cause_i}: {CAUSES.get(cause_i, 'see Q.850')}")
    return {"ok": st == "ANSWER", "result": st.lower(), "detail": words + (f" ({'; '.join(extra)})" if extra else "") + ".",
            "sent_as": render_number(t, n), "number": n, "seconds": secs, "answered_seconds": int(talk or 0) if str(talk or "").isdigit() else 0}
