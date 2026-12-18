"""Adapter settings, read from environment variables (see .env.example).

Secrets (client id / secret) are injected by the secret store at deploy time.
They are never logged and never returned by any endpoint.
"""
from functools import lru_cache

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


@lru_cache
def get_settings() -> Settings:
    return Settings()
