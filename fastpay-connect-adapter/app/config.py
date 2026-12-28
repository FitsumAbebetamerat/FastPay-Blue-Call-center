"""Adapter settings, read from environment variables (see .env.example).

Secrets (client id / secret) are injected by the secret store at deploy time.
They are never logged and never returned by any endpoint.
"""
import json
import os

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="FASTPAY_", env_file=".env", extra="ignore")

    # Fastpay Connect UAT / sandbox. Production URL to be supplied by FastPay.
    base_url: str = "https://gateway.fastpayet.com/b2b-test"
    environment: str = "sandbox"  # sandbox | production
    client_id: str = ""
    client_secret: SecretStr = SecretStr("")
    scope: str = "unified_fastpay_payout_scope"

    timeout_seconds: float = 8.0
    # Refresh the access token this many seconds before it expires (tokens last ~300 s).
    token_refresh_margin_seconds: int = 30
    # How long to cache reference data (payout channels, error codes).
    reference_cache_seconds: int = 900
    # Tell the agent to raise a case if a transfer is still not final after this many hours.
    stuck_transfer_hours: int = 24

    # Admin console served at /admin (the API setup wizard). Protect /admin at the API gateway.
    admin_page: str = "admin/fastpay-config-console.html"
    # Extra browser origins allowed to call the adapter (comma separated), e.g. an admin site.
    # Leave empty when the console is opened from /admin on the adapter itself.
    admin_origins: str = ""


_cache: dict = {"key": None, "settings": None}


def _config_file() -> str:
    return os.environ.get("FASTPAY_CONFIG_FILE", "")


def config_stamp() -> float:
    """When the platform's Integrations page last wrote the settings file (0 when there is none)."""
    try:
        return os.stat(_config_file()).st_mtime if _config_file() else 0.0
    except OSError:
        return 0.0


def get_settings() -> Settings:
    """Environment variables, overlaid with the file the platform writes from System settings › Integrations
    (FASTPAY_CONFIG_FILE, readable by this service only). A change in the file is picked up on the next request."""
    stamp = config_stamp()
    if _cache["settings"] is not None and _cache["key"] == stamp:
        return _cache["settings"]
    over = {}
    if stamp:
        try:
            with open(_config_file()) as fh:
                data = json.load(fh)
            over = {k: v for k, v in data.items() if k in ("base_url", "environment", "client_id", "client_secret", "scope", "timeout_seconds") and v not in (None, "")}
        except (OSError, ValueError):
            over = {}
    s = Settings(**over)
    _cache.update(key=stamp, settings=s)
    return s
