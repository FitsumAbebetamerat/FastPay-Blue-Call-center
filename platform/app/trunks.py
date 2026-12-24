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
    "telnyx": {"label": "Telnyx SIP trunking", "host_hint": "sip.telnyx.com", "port": 5061, "transport": "tls",
               "auth": "register", "media": "srtp", "codecs": ["g722", "ulaw", "alaw"], "dtmf": "rfc4733",
               "note": "Credential connection in the Telnyx portal; registration lets incoming calls find this server."},
    "generic": {"label": "Other SIP carrier", "host_hint": "sip.carrier.example", "port": 5061, "transport": "tls",
                "auth": "register", "media": "srtp", "codecs": ["ulaw", "alaw"], "dtmf": "rfc4733",
                "note": "Use the host, port, credentials and IP ranges your carrier gives you."},
}

DEFAULT = {"id": "", "name": "", "provider": "generic", "enabled": True, "host": "", "port": 5061, "transport": "tls", "outbound_proxy": "",
           "auth": "register", "username": "", "auth_username": "", "realm": "", "password_set": False, "register_expiry": 3600,
           "from_domain": "", "from_user": "", "media": "srtp", "codecs": ["ulaw", "alaw"], "dtmf": "rfc4733",
           "signalling_ips": [], "media_ips": [], "caller_id": "", "max_channels": 0, "inbound": True, "outbound": True}


class Invalid(ValueError):
    pass


# ------------------------------------------------------------------ secrets
def _keys() -> tuple[bytes, bytes]:
    from .pbx import secret
    s = secret().encode()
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
    """Only used by tests and the connection test; the PBX has its own copy of this (install-asterisk.sh)."""
    ke, km = _keys()
    raw = base64.urlsafe_b64decode(blob + "=" * (-len(blob) % 4))
    nonce, ct, tag = raw[:16], raw[16:-16], raw[-16:]
    if not hmac.compare_digest(tag, hmac.new(km, nonce + ct, hashlib.sha256).digest()[:16]):
        raise ValueError("secret was changed or belongs to another PHONE_SECRET")
    return bytes(a ^ b for a, b in zip(ct, _stream(ke, nonce, len(ct)))).decode()


# ------------------------------------------------------------------ storage
def stored(db: Session) -> list[dict]:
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
    t.pop("password_set", None)
    return t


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


def dialplan(db: Session) -> list[str]:
    """cc-dial-out: try each enabled outbound trunk in order; skip one that is full, unreachable or congested.
    cc-trunk-in: count incoming calls per trunk and refuse those over its limit."""
    ts = [t for t in active(db) if t["outbound"]]
    out = ["[cc-dial-out]", "; ARG1 = number (E.164), ARG2 = ring seconds, ARG3 = Dial() options. Sets DIALSTATUS; CHANUNAVAIL if no trunk could take it.",
           "exten => s,1,NoOp(Outbound ${ARG1}: " + (", ".join(t["name"] for t in ts) or "no trunk enabled") + ")"]
    for i, t in enumerate(ts):
        e, mx = endpoint(t), t["max_channels"]
        if mx:
            out.append(f' same => n,GotoIf($[${{GROUP_COUNT({e}@cc-trunks)}} >= {mx}]?next{i})')
        out += [f" same => n,Set(GROUP(cc-trunks)={e})",
                f" same => n,Set(CALLERID(num)={t['caller_id'] or '${OUTBOUND_CID}'})",
                f" same => n,Dial(PJSIP/${{ARG1}}@{e},${{ARG2}},${{ARG3}})",
                ' same => n,GotoIf($["${DIALSTATUS}" = "CHANUNAVAIL" | "${DIALSTATUS}" = "CONGESTION"]?' + f"next{i})",
                " same => n,Return()", f" same => n(next{i}),NoOp({t['name']}: ${{IF($[${{LEN(${{DIALSTATUS}})}}]?${{DIALSTATUS}}:full)}}, trying the next trunk)"]
    out += [" same => n,Set(DIALSTATUS=CHANUNAVAIL)", " same => n,Return()", ""]
    out += ["[cc-trunk-in]", "; Run first for every call from a carrier: counts it against its trunk's limit.",
            "exten => s,1,Set(GROUP(cc-trunks)=${CHANNEL(endpoint)})"]
    for t in active(db):
        if t["max_channels"]:
            e = endpoint(t)
            out.append(f' same => n,GotoIf($["${{CHANNEL(endpoint)}}" = "{e}" & ${{GROUP_COUNT({e}@cc-trunks)}} > {t["max_channels"]}]?full)')
    out += [" same => n,Return()", " same => n(full),NoOp(Trunk ${CHANNEL(endpoint)} is at its call limit)", " same => n,Hangup(34)", ""]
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
