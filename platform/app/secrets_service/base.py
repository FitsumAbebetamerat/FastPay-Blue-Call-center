"""The provider interface every secrets back end implements, and the errors the service raises.

Errors carry the secret's NAME and a plain sentence, never its value, so they are safe to show, log or return in an API answer."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field


class SecretError(Exception):
    """Base error. str(e) is safe: it names the secret and what to do, never the value."""

    def __init__(self, name: str, message: str):
        self.name, self.message = name, message
        super().__init__(f"{name}: {message}")

    def __repr__(self) -> str:                       # never the value, even in a traceback's repr
        return f"{type(self).__name__}({self.name!r})"


class SecretMissing(SecretError, LookupError):
    """A required secret is not set anywhere the provider looks."""


class SecretInvalid(SecretError, ValueError):
    """The secret is set but fails its rule (too short, a placeholder, a development value in production …)."""


class SecretAccessDenied(SecretError):
    """The name is not in the catalog, or belongs to another environment."""


class ProviderUnavailable(SecretError):
    """The back end can't be asked (not enabled in this release, network, permissions). The cause is summarised, never echoed."""


@dataclass(frozen=True)
class SecretEntry:
    """One credential FastCC uses. `name` is the logical name (domain/what, kebab case); the full name adds product and environment:
    fastcc/<environment>/<name>, which is also the name it will have in AWS Secrets Manager."""
    name: str
    description: str
    env: str | None = None                  # where the local provider finds it (app.env, pbx.env via the service unit, or .env)
    kind: str = "deployment"                # deployment (one per server) | stored (entered by an administrator, kept encrypted in the database)
    used_by: tuple[str, ...] = ()
    min_length: int = 0
    pattern: str | None = None              # a regular expression the value must match
    required_in: tuple[str, ...] = ()       # environments where it must be set
    fatal_in: tuple[str, ...] = ()          # environments where an invalid or missing value stops the platform from starting
    dev_generate: int = 0                   # development only: create a random value of this many bytes when unset
    rotation: str = ""
    aws: str = "ready"                      # ready | needs-work | stays-local (what moving it to AWS Secrets Manager involves)
    notes: str = ""
    tags: tuple[str, ...] = field(default_factory=tuple)


class SecretsProvider(ABC):
    """Where secret values come from. The service asks by entry and full name; a provider returns the value or None (not set).
    A provider never logs or audits; the service does both, the same way for every provider."""

    name: str = "provider"

    @abstractmethod
    def fetch(self, entry: SecretEntry, full_name: str) -> str | None:
        ...

    def describe(self, entry: SecretEntry) -> str:
        """Where this provider looks for the entry, in words for the inventory (no values)."""
        return self.name

    def health(self) -> dict:
        return {"provider": self.name, "ok": True}
