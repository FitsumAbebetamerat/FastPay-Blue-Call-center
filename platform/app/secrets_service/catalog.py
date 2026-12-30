"""Every credential FastCC uses: its name, where it lives today, who uses it, the rule it must meet and what moving it to AWS involves.

Naming convention
  logical name   <domain>/<what>, lower-case kebab: "pbx/ari-password", "integrations/sms/api-key"
  full name      fastcc/<environment>/<logical name>: "fastcc/production/pbx/ari-password"
  environment    development | test | uat | production (CC_ENVIRONMENT); a service only reads its own environment's names
  stored         secrets an administrator enters on a page are kept encrypted in the database per tenant; their logical
                 name is <area>/<section>/<field> and they pass through the service when they are decrypted
"""
from __future__ import annotations

import re

from .base import SecretEntry

ENVIRONMENTS = ("development", "test", "uat", "production")
NAME_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*(/[a-z0-9]+(-[a-z0-9]+)*){1,3}$")
PROD = ("uat", "production")
HEX = r"^[0-9A-Fa-f]+$"

_D = [
    # ---------------------------------------------------------------- platform
    SecretEntry("platform/secret-key", "Signs sessions and links; the key every stored secret, MFA seed and recording key is derived from",
                env="CC_SECRET_KEY", used_by=("sessions", "mfa", "mailer", "channels", "sso", "recordings", "reports", "surveys", "ai"),
                min_length=32, required_in=PROD, fatal_in=("production",), dev_generate=32,
                rotation="sudo fastpay-blue rotate-key platform: the old key moves to CC_SECRET_KEY_PREVIOUS (still read), saved secrets "
                         "and MFA seeds are re-sealed with the new one, sessions stay valid until they expire",
                aws="ready", notes="Keyring and re-seal tool (9.3): moving it means moving one value; derived data follows by re-sealing"),
    SecretEntry("platform/secret-key-previous", "Earlier platform keys (comma separated), still accepted for reading during a rotation",
                env="CC_SECRET_KEY_PREVIOUS", used_by=("keyring", "rotate"), aws="ready", tags=("keyring",),
                rotation="Written by fastpay-blue rotate-key; clear it once rotate reports nothing left on the old key"),
    SecretEntry("platform/database-url", "Database connection, including the application account's password",
                env="CC_DATABASE_URL", used_by=("database", "migrations"), required_in=PROD,
                rotation="Change the cc_app password in PostgreSQL and here together", aws="ready",
                notes="AWS: store the URL, or the password alone and build the URL (RDS-managed credentials)"),
    SecretEntry("platform/db-password", "PostgreSQL password of the application account (installer copy)",
                env="CC_DB_PASSWORD", used_by=("installer",), min_length=16, aws="ready", tags=("installer-only",)),
    SecretEntry("platform/demo-password", "Password of the fictional demo users (laptop and test systems only)",
                env="CC_DEMO_PASSWORD", used_by=("seed",), min_length=8, dev_generate=9, aws="stays-local",
                notes="Demo users are refused in production"),
    # ---------------------------------------------------------------- phone system
    SecretEntry("pbx/ari-password", "Asterisk REST interface (dial pad, transfers, monitoring)", env="CC_ARI_PASSWORD",
                used_by=("telephony", "phone", "pbx", "trunks", "workspace"), min_length=12, aws="ready",
                rotation="Also in the PBX's ari.conf (written by the installer)"),
    SecretEntry("pbx/ami-password", "Asterisk manager interface (moving calls between agents)", env="CC_AMI_PASSWORD",
                used_by=("ami", "workspace"), min_length=12, aws="ready", rotation="Also in the PBX's manager.conf"),
    SecretEntry("pbx/phone-secret", "Derives every phone's SIP password and seals carrier and WhatsApp SIP passwords for the PBX",
                env="CC_PHONE_SECRET", used_by=("phone", "pbx", "trunks", "integrations", "channels", "api"), min_length=32, aws="ready",
                rotation="sudo fastpay-blue rotate-key phone: app.env and pbx.env change together, carrier, WhatsApp SIP and integration "
                         "secrets are re-sealed, the PBX is re-applied; desk phones need their new password",
                notes="The PBX host reads its own copy (pbx.env): the AWS release renders pbx.env from the same secret"),
    SecretEntry("pbx/phone-secret-previous", "Earlier phone secrets (comma separated), still accepted for reading during a rotation",
                env="CC_PHONE_SECRET_PREVIOUS", used_by=("keyring", "rotate"), aws="ready", tags=("keyring",)),
    SecretEntry("telephony/token", "Shared token the PBX sends to the platform (X-Telephony-Token)", env="CC_TELEPHONY_TOKEN",
                used_by=("telephony", "api"), min_length=24, aws="ready", rotation="Also in the PBX's dial plan settings"),
    SecretEntry("recordings/key", "Encrypts call recordings (base64, 32 bytes); derived from the platform key when unset",
                env="CC_RECORDING_KEY", used_by=("recordings",), pattern=r"^[A-Za-z0-9+/=_-]{43,44}$", aws="ready",
                rotation="sudo fastpay-blue rotate-key recording: new recordings use the new key; old ones stay readable with "
                         "CC_RECORDING_KEY_PREVIOUS (optionally re-encrypted with python -m app.rotate --apply --recordings)",
                notes="Each recording names its key (9.3 format), so any number of old keys can stay readable"),
    SecretEntry("recordings/key-previous", "Earlier recording keys (comma separated, base64)", env="CC_RECORDING_KEY_PREVIOUS",
                used_by=("recordings", "rotate"), aws="ready", tags=("keyring",)),
    # ---------------------------------------------------------------- video
    SecretEntry("meet/api-key", "Video server (LiveKit) API key", env="CC_MEET_API_KEY", used_by=("meetings",), min_length=8, aws="ready",
                rotation="Also in livekit.yaml"),
    SecretEntry("meet/api-secret", "Video server (LiveKit) API secret", env="CC_MEET_API_SECRET", used_by=("meetings",), min_length=32,
                aws="ready", rotation="Also in livekit.yaml"),
    SecretEntry("meet/turn-secret", "TURN relay shared secret (time-limited relay passwords)", env="CC_TURN_SECRET", used_by=("meetings",),
                min_length=24, aws="ready", rotation="Also in turnserver.conf"),
    # ---------------------------------------------------------------- outside services set in app.env
    SecretEntry("fastpay-connect/client-secret", "Fastpay Connect OAuth client secret (adapter; platform fallback)",
                env="FASTPAY_CLIENT_SECRET", used_by=("adapter", "integrations"), aws="ready",
                notes="The adapter is a separate process with its own environment: it moves with the platform"),
    SecretEntry("idv/api-key", "Identity-verification vendor API key", env="CC_IDV_API_KEY", used_by=("idv",), aws="ready"),
    SecretEntry("idv/webhook-secret", "Signs the identity-verification vendor's callbacks", env="CC_IDV_WEBHOOK_SECRET", used_by=("idv",),
                min_length=32, aws="ready"),
    SecretEntry("screening/adverse-media-api-key", "Adverse-media screening provider", env="CC_ADVERSE_MEDIA_API_KEY",
                used_by=("adverse_media",), aws="ready"),
    SecretEntry("ai/anthropic-api-key", "Claude API key (fallback when none is saved on Integrations › AI)", env="CC_ANTHROPIC_API_KEY",
                used_by=("ai", "integrations"), aws="ready"),
    SecretEntry("speech/azure-key", "Azure Speech key (fallback)", env="CC_AZURE_SPEECH_KEY", used_by=("speech", "integrations"), aws="ready"),
    SecretEntry("speech/http-token", "Speech bridge token (fallback)", env="CC_SPEECH_HTTP_TOKEN", used_by=("speech", "integrations"), aws="ready"),
    SecretEntry("customer-api/api-key", "Customer system API key (fallback)", env="CC_CUSTOMER_API_KEY", used_by=("customer_api", "integrations"),
                aws="ready"),
    SecretEntry("sms/api-key", "SMS provider key, e.g. Twilio or Africa's Talking (fallback)", env="CC_SMS_API_KEY",
                used_by=("sms", "integrations"), aws="ready"),
    # ---------------------------------------------------------------- entered on pages, kept encrypted in the database
    *[SecretEntry(f"integrations/{s.replace('_', '-')}/{f.replace('_', '-')}", f"{s.replace('_', ' ')}: {f.replace('_', ' ')} (Integrations page)",
                  kind="stored", used_by=(s,), aws="ready", notes="Stays in the database per tenant, sealed with the phone secret (from the provider)")
      for s, fs in {"fastpay_connect": ("client_secret",), "customer_api": ("client_secret", "api_key", "hmac_secret", "mtls_cert", "mtls_key"),
                    "sms": ("api_key",), "ai": ("api_key",), "speech": ("azure_key", "http_token")}.items() for f in fs],
    SecretEntry("channels/whatsapp/access-token", "WhatsApp Cloud API system-user token", kind="stored", used_by=("channels",), aws="ready",
                notes="Stays in the database per tenant, sealed (AES-256-GCM, key id) with the platform key from the provider"),
    SecretEntry("channels/whatsapp/app-secret", "Meta app secret (checks webhook signatures)", kind="stored", used_by=("channels",), aws="ready"),
    SecretEntry("channels/whatsapp/sip-password", "Meta's SIP password for WhatsApp calls", kind="stored", used_by=("channels", "pbx"),
                aws="ready", notes="Sealed with the phone secret so the PBX can read it; re-sealed by rotate"),
    SecretEntry("channels/telegram/bot-token", "Telegram bot token", kind="stored", used_by=("channels",), aws="ready"),
    SecretEntry("channels/email/password", "Shared support mailbox (IMAP) password", kind="stored", used_by=("channels",), aws="ready"),
    SecretEntry("email/smtp/password", "Outgoing mail server password", kind="stored", used_by=("mailer",), aws="ready"),
    SecretEntry("email/oauth/client-secret", "Outgoing mail OAuth client secret (Microsoft 365 / Google)", kind="stored", used_by=("mailer",),
                aws="ready"),
    SecretEntry("email/oauth/refresh-token", "Outgoing mail OAuth refresh token", kind="stored", used_by=("mailer",), aws="stays-local",
                notes="Issued per sign-in and renewed by the provider; keep in the database"),
    SecretEntry("sso/oidc/client-secret", "Single sign-on (OIDC) client secret", kind="stored", used_by=("sso",), aws="ready"),
    SecretEntry("users/mfa/seed", "Each user's two-step sign-in seed", kind="stored", used_by=("access",), aws="stays-local",
                notes="Per-user data encrypted with the platform key, not an integration credential"),
]

CATALOG: dict[str, SecretEntry] = {e.name: e for e in _D}

# Files that hold credentials outside the process environment (inventory only: the platform does not read them through the service)
FILES = [
    {"file": "/etc/fastpay-blue/app.env", "holds": "platform and integration secrets (CC_*)", "protection": "root, chmod 600", "aws": "source of migration"},
    {"file": "/etc/fastpay-blue/pbx.env", "holds": "PHONE_SECRET, ARI and AMI passwords for the PBX", "protection": "root, chmod 600", "aws": "PBX host reads it: moves with the PBX"},
    {"file": "/etc/fastpay-blue/livekit.yaml, turnserver.conf", "holds": "video API key/secret, TURN secret", "protection": "chmod 600", "aws": "rendered from app.env"},
    {"file": "/etc/fastpay-blue/backup.key, backup.env", "holds": "backup encryption key, off-site target credentials", "protection": "chmod 600", "aws": "keep a copy off the server; Secrets Manager optional"},
    {"file": "/etc/fastpay-blue/tls, /etc/letsencrypt", "holds": "TLS private keys (web, PBX)", "protection": "root", "aws": "ACM or Secrets Manager; out of scope"},
    {"file": "/etc/fastpay-blue/security.env, https.env, media.env", "holds": "settings (no passwords)", "protection": "chmod 600", "aws": "configuration"},
    {"file": "fastpay-connect-adapter environment", "holds": "FASTPAY_CLIENT_ID / FASTPAY_CLIENT_SECRET", "protection": "systemd EnvironmentFile", "aws": "ready"},
]


def entry(name: str) -> SecretEntry | None:
    return CATALOG.get(name)


def full_name(environment: str, name: str) -> str:
    return f"fastcc/{environment}/{name}"


def split_full_name(full: str) -> tuple[str, str] | None:
    p = full.split("/", 2)
    if len(p) == 3 and p[0] == "fastcc" and p[1] in ENVIRONMENTS:
        return p[1], p[2]
    return None


def check_catalog() -> list[str]:
    """Names follow the convention and are unique (used by the tests)."""
    bad = [e.name for e in _D if not NAME_RE.match(e.name)]
    seen: set[str] = set()
    dup = [e.name for e in _D if e.name in seen or seen.add(e.name)]
    return bad + [f"duplicate {d}" for d in dup]
