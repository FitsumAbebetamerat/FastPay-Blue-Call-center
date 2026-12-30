"""The one place FastCC code gets a credential from.

  get(name)          a deployment secret (app.env today; AWS Secrets Manager after the migration)
  unseal(name, …)    decrypt a secret an administrator saved on a page, through the same checks and audit
  inventory()        names, where each lives, set or not, valid or not, last use: never a value

Every access is counted per name and purpose; the first use and every failure are logged on the "fastcc.secrets" logger without
the value. Every value handed out is remembered (in memory only) so logs and error answers can be scrubbed of it (redact)."""
from __future__ import annotations

import hashlib
import logging
import re
import threading
import time
from datetime import datetime, timezone
from typing import Callable

from . import catalog as _cat
from .base import (ProviderUnavailable, SecretAccessDenied, SecretEntry, SecretError, SecretInvalid, SecretMissing,
                   SecretsProvider)

log = logging.getLogger("fastcc.secrets")
PLACEHOLDER = re.compile(r"^(change[-_ ]?me.*|placeholder|example|your[-_ ].*|x{3,}|<.*>|\*+|dev-only.*|todo|tbd|secret|password|"
                         r"test|demo|demo-secret|none|null|undefined)$", re.I)


class Redactor:
    """Values handed out this process, to scrub from text. Short values (under 8 characters) are not tracked: they would
    match ordinary words."""

    def __init__(self):
        self._values: dict[str, str] = {}
        self._lock = threading.Lock()

    def add(self, name: str, value: str) -> None:
        if value and len(value) >= 8 and value not in self._values:
            with self._lock:
                self._values[value] = name

    def __call__(self, text):
        if not isinstance(text, str) or not self._values:
            return text
        for v, n in sorted(self._values.items(), key=lambda kv: -len(kv[0])):
            if v in text:
                text = text.replace(v, f"[secret {n}]")
        return text


class AccessAudit:
    """Who asked for which credential, how often, and what went wrong; kept in memory, shown on the inventory, failures logged."""

    def __init__(self, keep: int = 100):
        self.uses: dict[tuple[str, str], dict] = {}
        self.failures: list[dict] = []
        self.keep = keep
        self._lock = threading.Lock()
        self._warned: dict[tuple[str, str], float] = {}

    def record(self, name: str, purpose: str, outcome: str) -> None:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._lock:
            u = self.uses.get((name, purpose))
            first = u is None
            if first:
                u = self.uses[(name, purpose)] = {"name": name, "purpose": purpose, "count": 0, "first": now, "last": now, "outcome": outcome}
            u["count"] += 1
            u["last"], u["outcome"] = now, outcome
            if outcome != "ok":
                self.failures.append({"name": name, "purpose": purpose, "outcome": outcome, "at": now})
                del self.failures[:-self.keep]
        if outcome == "ok":
            if first:
                log.info("credential %s first used by %s", name, purpose or "platform")
            return
        if outcome == "missing":                       # optional ones are often unset (fallbacks); required ones raise or are reported
            if first:
                log.debug("credential %s not set (asked by %s)", name, purpose or "platform")
            return
        k, t = (name, outcome), time.monotonic()
        if t - self._warned.get(k, -1e9) > 600:            # at most one warning per name and outcome every 10 minutes
            self._warned[k] = t
            log.warning("credential %s for %s: %s", name, purpose or "platform", outcome)

    def last(self, name: str) -> dict:
        rows = [u for (n, _), u in self.uses.items() if n == name]
        if not rows:
            return {"uses": 0, "last_used": None, "purposes": []}
        return {"uses": sum(r["count"] for r in rows), "last_used": max(r["last"] for r in rows),
                "purposes": sorted({r["purpose"] for r in rows if r["purpose"]}), "outcome": max(rows, key=lambda r: r["last"])["outcome"]}


class SecretsService:
    def __init__(self, provider: SecretsProvider, environment: str, *, catalog: dict[str, SecretEntry] | None = None):
        if environment not in _cat.ENVIRONMENTS:
            raise ValueError(f"CC_ENVIRONMENT must be one of {', '.join(_cat.ENVIRONMENTS)}")
        self.provider, self.environment = provider, environment
        self.catalog = catalog if catalog is not None else _cat.CATALOG
        self.audit, self.redact = AccessAudit(), Redactor()
        self._valid: dict[tuple[str, str], tuple[str, ...]] = {}

    # -------------------------------------------------------------- names
    def entry(self, name: str) -> SecretEntry:
        """A logical name, or a full name of THIS environment. Anything else is refused (environment separation)."""
        if name.startswith("fastcc/"):
            sp = _cat.split_full_name(name)
            if not sp:
                raise SecretAccessDenied(name, "not a FastCC secret name")
            env, name = sp
            if env != self.environment:
                self.audit.record(name, "", "refused: other environment")
                raise SecretAccessDenied(name, f"belongs to {env}; this platform runs as {self.environment}")
        e = self.catalog.get(name)
        if e is None:
            raise SecretAccessDenied(name, "not in the credential catalog (app/secrets_service/catalog.py)")
        return e

    def full_name(self, name: str) -> str:
        return _cat.full_name(self.environment, self.entry(name).name)

    # -------------------------------------------------------------- rules
    def problems(self, e: SecretEntry, value: str) -> tuple[str, ...]:
        key = (e.name, hashlib.sha256(value.encode()).hexdigest())
        hit = self._valid.get(key)
        if hit is not None:
            return hit
        out = []
        if "keyring" in e.tags:
            parts = [x.strip() for x in value.split(",") if x.strip()]
            bad_parts = [x for x in parts if len(x) < 16 or PLACEHOLDER.match(x)]
            hit = self._valid[key] = (("an earlier key is too short or a placeholder",) if bad_parts else ())
            return hit
        if e.min_length and len(value) < e.min_length:
            out.append(f"shorter than {e.min_length} characters")
        if e.pattern and not re.match(e.pattern, value):
            out.append("not in the expected format")
        if PLACEHOLDER.match(value.strip()) or "change-me" in value.lower() or value.lower().startswith("dev-only"):
            out.append("a placeholder or development value")
        if any(c.isspace() for c in value) and e.name != "platform/database-url":
            out.append("contains spaces or line breaks")
        hit = self._valid[key] = tuple(out)
        return hit

    # -------------------------------------------------------------- access
    def get(self, name: str, *, purpose: str = "", required: bool = False) -> str:
        """The value, or "" when it is not set (callers already treat "" as "not connected"). required=True raises instead.
        In environments listed in the entry's fatal_in, an invalid value raises SecretInvalid; elsewhere it is reported."""
        e = self.entry(name)
        if e.kind == "stored":
            raise SecretAccessDenied(e.name, "is entered on a page and kept in the database: use unseal()")
        try:
            v = self.provider.fetch(e, _cat.full_name(self.environment, e.name))
        except SecretError as x:
            self.audit.record(e.name, purpose, "provider error")
            raise type(x)(e.name, x.message) from None
        except Exception as x:  # noqa: BLE001 - the provider's own message could contain anything
            self.audit.record(e.name, purpose, "provider error")
            raise ProviderUnavailable(e.name, f"the {self.provider.name} secrets store could not be read ({type(x).__name__})") from None
        if not v:
            self.audit.record(e.name, purpose, "missing")
            if required or self.environment in e.fatal_in:
                raise SecretMissing(e.name, f"is not set ({self.provider.describe(e)})")
            return ""
        self.redact.add(e.name, v)
        bad = self.problems(e, v)
        if bad:
            self.audit.record(e.name, purpose, "invalid: " + ", ".join(bad))
            if self.environment in e.fatal_in:
                raise SecretInvalid(e.name, "; ".join(bad))
        else:
            self.audit.record(e.name, purpose, "ok")
        return v

    def keyring(self, name: str, *, purpose: str = "") -> list[str]:
        """The current key first, then the earlier ones still accepted for reading (<name>-previous, comma separated).
        Writing always uses the first; reading tries each, so a key can be rotated without making stored data unreadable."""
        cur = self.get(name, purpose=purpose)
        prev_name = name + "-previous"
        prev = self.get(prev_name, purpose=purpose) if prev_name in self.catalog else ""
        keys = [cur] if cur else []
        for k in (x.strip() for x in prev.split(",")):
            if k and k not in keys:
                self.redact.add(prev_name, k)
                keys.append(k)
        return keys

    def is_set(self, name: str) -> bool:
        """Whether a deployment secret has a value, without handing it out."""
        e = self.entry(name)
        try:
            return bool(self.provider.fetch(e, _cat.full_name(self.environment, e.name)))
        except Exception:  # noqa: BLE001
            return False

    def unseal(self, name: str, token: str, opener: Callable[[str], str], *, purpose: str = "") -> str:
        """Decrypt a secret saved on a page (sealed in the database) through the service: audited, scrubbed from logs, and a
        failure becomes a safe sentence. The token itself stays where it is (no migration in this release)."""
        e = self.entry(name)
        if not token:
            self.audit.record(e.name, purpose, "missing")
            return ""
        try:
            v = opener(token)
        except Exception:  # noqa: BLE001 - e.g. the key that sealed it changed
            self.audit.record(e.name, purpose, "unreadable")
            raise SecretInvalid(e.name, "the saved value can't be decrypted (the platform or phone secret changed?). Enter it again on its page.") from None
        self.redact.add(e.name, v)
        self.audit.record(e.name, purpose, "ok")
        return v

    # -------------------------------------------------------------- reports
    def inventory(self, stored_state: dict[str, bool] | None = None) -> list[dict]:
        """Every catalogued credential, never a value. stored_state: name → saved or not, for the database-kept ones."""
        rows = []
        for e in self.catalog.values():
            if e.kind == "stored":
                is_set, bad = (stored_state or {}).get(e.name), ()
            else:
                try:
                    v = self.provider.fetch(e, _cat.full_name(self.environment, e.name))
                except Exception:  # noqa: BLE001
                    v = None
                is_set, bad = bool(v), (self.problems(e, v) if v else ())
            need = self.environment in e.required_in
            rows.append({"name": e.name, "full_name": _cat.full_name(self.environment, e.name), "description": e.description,
                         "kind": e.kind, "source": self.provider.describe(e), "set": is_set, "required": need,
                         "status": ("missing" if need else "not set") if is_set is False else ("invalid" if bad else ("ok" if is_set else "unknown")),
                         "problems": list(bad), "used_by": list(e.used_by), "aws": e.aws, "rotation": e.rotation, "notes": e.notes,
                         **self.audit.last(e.name)})
        return rows

    def startup_check(self) -> list[str]:
        """Run when the platform starts. Raises for what is fatal in this environment; returns the other problems to report."""
        out = []
        for e in self.catalog.values():
            if e.kind == "stored":
                continue
            try:
                v = self.get(e.name, purpose="startup check")
            except SecretError:
                if self.environment in e.fatal_in:
                    raise
                out.append(f"{e.name}: can't be read")
                continue
            if not v and self.environment in e.required_in:
                out.append(f"{e.name}: not set")
            elif v and self.problems(e, v):
                out.append(f"{e.name}: " + ", ".join(self.problems(e, v)))
        return out


def build_provider(kind: str, environment: str) -> SecretsProvider:
    """CC_SECRETS_PROVIDER: local (default). aws is prepared but refused in this release."""
    import os
    kind = (kind or "local").strip().lower()
    if kind == "local":
        from .local import LocalProvider
        return LocalProvider(environment, secrets_file=os.environ.get("CC_SECRETS_FILE") or None)
    if kind == "aws":
        from . import aws
        if not aws.ENABLED:
            raise ProviderUnavailable("CC_SECRETS_PROVIDER", "AWS Secrets Manager is prepared but not enabled in this release; use local")
    raise ProviderUnavailable("CC_SECRETS_PROVIDER", f"unknown secrets provider {kind!r}; use local")
