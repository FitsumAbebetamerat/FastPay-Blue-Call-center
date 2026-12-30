"""Platform settings from environment variables (prefix CC_). See infra/.env.example."""
from functools import lru_cache

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="CC_", env_file=".env", extra="ignore")

    environment: str = "development"  # development | uat | production
    database_url: str = "sqlite:///./cc_platform.db"
    # 9.3: credentials are read through app/secrets_service (catalog.py), never from here; no values are written in the code.
    # These two fields stay only so older code and .env files still parse.
    secret_key: SecretStr = SecretStr("")
    session_hours: int = 8
    cookie_secure: bool = False  # True behind HTTPS (always in uat/production)

    # Demo users and sample data. Refused in production.
    seed_demo_data: bool = True
    demo_password: SecretStr = SecretStr("")

    # FastPay adapter (internal network only; never exposed to browsers directly)
    adapter_url: str = "http://adapter:8080"
    adapter_timeout_seconds: float = 10.0

    company_name: str = "FastPay"
    timezone: str = "Africa/Nairobi"

    @property
    def is_production(self) -> bool:
        return self.environment == "production"


@lru_cache
def get_settings() -> Settings:
    return Settings()
