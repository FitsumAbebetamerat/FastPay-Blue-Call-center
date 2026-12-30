"""AWS Secrets Manager adapter: PREPARED, NOT ENABLED in this release.

It is not imported by the platform at run time and cannot be selected: CC_SECRETS_PROVIDER=aws is refused (service.build_provider).
It talks to an injected client with boto3's `get_secret_value(SecretId=…)` shape, so it is exercised only by the tests with a
stand-in client. Enabling it needs, in a separate authorised release: boto3, an IAM role for the servers allowed to read
fastcc/<environment>/*, the secrets created under the names in catalog.py, and a migration and rotation plan."""
from __future__ import annotations

import json
import threading
import time
from typing import Any, Protocol

from .base import ProviderUnavailable, SecretEntry, SecretsProvider

ENABLED = False                       # flipping this is part of the future AWS release, with its own tests and approval


class SecretsManagerClient(Protocol):
    def get_secret_value(self, **kw: Any) -> dict: ...


# AWS error codes → what the service says (never the AWS message, which can name ARNs and accounts)
_NOT_FOUND = {"ResourceNotFoundException"}
_SAFE = {"AccessDeniedException": "the server's AWS role may not read this secret",
         "DecryptionFailure": "AWS could not decrypt it (KMS key permissions)",
         "InvalidRequestException": "the secret is scheduled for deletion or disabled",
         "InvalidParameterException": "the request was refused",
         "InternalServiceError": "AWS Secrets Manager had an internal error; try again",
         "ThrottlingException": "too many requests to AWS Secrets Manager; try again"}


class AwsSecretsManagerProvider(SecretsProvider):
    name = "aws-secrets-manager"

    def __init__(self, client: SecretsManagerClient, *, environment: str, cache_seconds: int = 300, json_key: str = "value"):
        self.client, self.environment, self.ttl, self.json_key = client, environment, cache_seconds, json_key
        self._cache: dict[str, tuple[float, str | None]] = {}
        self._lock = threading.Lock()

    def fetch(self, entry: SecretEntry, full_name: str) -> str | None:
        now = time.monotonic()
        with self._lock:
            hit = self._cache.get(full_name)
            if hit and hit[0] > now:
                return hit[1]
        try:
            r = self.client.get_secret_value(SecretId=full_name)
        except Exception as e:  # noqa: BLE001 - mapped to a safe sentence below
            code = str(((getattr(e, "response", None) or {}).get("Error") or {}).get("Code") or type(e).__name__)
            if code in _NOT_FOUND:
                value = None
            else:
                raise ProviderUnavailable(entry.name, _SAFE.get(code, "AWS Secrets Manager could not be reached")) from None
        else:
            value = r.get("SecretString")
            if value and value.lstrip().startswith("{"):
                try:
                    value = json.loads(value).get(self.json_key)
                except (ValueError, AttributeError):
                    raise ProviderUnavailable(entry.name, f"the secret is JSON without a \"{self.json_key}\" field") from None
            if value is None and r.get("SecretBinary") is not None:
                raise ProviderUnavailable(entry.name, "binary secrets are not used by FastCC")
        with self._lock:
            self._cache[full_name] = (now + self.ttl, value)
        return value

    def forget(self) -> None:
        with self._lock:
            self._cache.clear()

    def describe(self, entry: SecretEntry) -> str:
        return f"AWS Secrets Manager: fastcc/{self.environment}/{entry.name}"

    def health(self) -> dict:
        return {"provider": self.name, "ok": ENABLED, "detail": "prepared, not enabled in this release", "environment": self.environment}
