"""Centralised credential access for FastCC (9.3 AWS-ready preparation). See service.py for the rules and catalog.py for names.

Integrations ask by name and never know where the value is kept:

    from app.secrets_service import secret
    password = secret("pbx/ari-password", purpose="dial pad")

The provider is chosen once (dependency injection) and can be swapped without touching any integration: tests inject a mock with
using(...), and a future release can inject the AWS adapter in build()."""
from __future__ import annotations

import logging
import os
import threading
from contextlib import contextmanager
from typing import Callable, Iterator

from .base import (ProviderUnavailable, SecretAccessDenied, SecretEntry, SecretError, SecretInvalid, SecretMissing,  # noqa: F401
                   SecretsProvider)
from .catalog import CATALOG, FILES  # noqa: F401
from .service import SecretsService, build_provider  # noqa: F401

_service: SecretsService | None = None
_lock = threading.Lock()


def environment() -> str:
    from ..config import get_settings
    env = (os.environ.get("CC_ENVIRONMENT") or get_settings().environment or "development").strip().lower()
    return env


def build() -> SecretsService:
    env = environment()
    return SecretsService(build_provider(os.environ.get("CC_SECRETS_PROVIDER", "local"), env), env)


_built: SecretsService | None = None        # the one build() made, so an injected service is never replaced behind a test's back


def get_secrets() -> SecretsService:
    """The process-wide service (FastAPI: Depends(get_secrets)). A built service follows CC_ENVIRONMENT: the names of one
    environment are never served to another."""
    global _service, _built
    svc = _service
    if svc is None or (svc is _built and svc.environment != environment()):
        with _lock:
            if _service is None or (_service is _built and _service.environment != environment()):
                _service = _built = build()
            svc = _service
    return svc


def set_secrets(svc: SecretsService | None) -> None:
    global _service
    _service = svc


@contextmanager
def using(provider: SecretsProvider, environment: str = "test") -> Iterator[SecretsService]:
    """Run with another provider (tests: a mock with known fake values), then put the previous service back."""
    global _service
    old = _service
    _service = SecretsService(provider, environment)
    try:
        yield _service
    finally:
        _service = old


def secret(name: str, purpose: str = "", required: bool = False) -> str:
    return get_secrets().get(name, purpose=purpose, required=required)


def keyring(name: str, purpose: str = "") -> list[str]:
    """[current, *previous] for a key that derives other keys (platform/secret-key, pbx/phone-secret, recordings/key)."""
    return get_secrets().keyring(name, purpose=purpose)


def unseal(name: str, token: str, opener: Callable[[str], str], purpose: str = "") -> str:
    return get_secrets().unseal(name, token, opener, purpose=purpose)


def redact(text):
    s = _service
    return s.redact(text) if s else text


class RedactingFilter(logging.Filter):
    """Scrubs every credential value handed out by the service from log lines and tracebacks before any handler writes them."""

    def filter(self, record: logging.LogRecord) -> bool:
        s = _service
        if s is None or not s.redact._values:
            return True
        try:
            msg = record.getMessage()
        except Exception:  # noqa: BLE001
            return True
        clean = s.redact(msg)
        if clean != msg:
            record.msg, record.args = clean, None
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = s.redact(record.exc_text)
        return True


def install_log_redaction() -> None:
    """Attach the filter to every handler that exists now (root, uvicorn); new handlers get it through logging.lastResort's absence."""
    f = RedactingFilter()
    for lg in [logging.getLogger(), *[logging.getLogger(n) for n in list(logging.root.manager.loggerDict)]]:
        for h in getattr(lg, "handlers", []):
            if not any(isinstance(x, RedactingFilter) for x in h.filters):
                h.addFilter(f)
