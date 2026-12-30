"""The local provider (WSL laptop and the current servers): reads the process environment, then an optional secrets file, then
`.env` in the working folder. In development and test only, a missing value marked dev_generate is created once, at random, in a
private file under the storage folder, so no credential is ever written into the code."""
from __future__ import annotations

import os
import secrets as _rand
import stat
from pathlib import Path

from .base import ProviderUnavailable, SecretEntry, SecretsProvider

DEV_ENVIRONMENTS = ("development", "test")


def parse_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip().removeprefix("export ").strip(), v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        out[k] = v
    return out


def private_enough(path: Path) -> bool:
    """Owner-only (no group or other access), as chmod 600 leaves it."""
    return not (path.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO))


class LocalProvider(SecretsProvider):
    name = "local"

    def __init__(self, environment: str, *, secrets_file: str | None = None, dotenv: str | None = ".env",
                 dev_file: str | None = None, environ: dict | None = None):
        self.environment = environment
        self.environ = os.environ if environ is None else environ
        self.secrets_file = Path(secrets_file) if secrets_file else None
        self.dotenv = Path(dotenv) if dotenv else None
        store = self.environ.get("CC_STORAGE_DIR") or "storage"
        self.dev_file = Path(dev_file) if dev_file else Path(store) / "secrets" / f"{environment}.env"
        self._files: dict[Path, tuple[float, dict]] = {}

    # -------------------------------------------------------------- sources
    def _file(self, path: Path | None, must_be_private: bool) -> dict[str, str]:
        if not path or not path.is_file():
            return {}
        if must_be_private and not private_enough(path):
            raise ProviderUnavailable("local", f"{path.name} can be read by other users: run chmod 600 on it")
        m = path.stat().st_mtime
        hit = self._files.get(path)
        if not hit or hit[0] != m:
            hit = (m, parse_env_file(path))
            self._files[path] = hit
        return hit[1]

    def fetch(self, entry: SecretEntry, full_name: str) -> str | None:
        if not entry.env:
            return None
        v = self.environ.get(entry.env)
        if v:
            return v
        v = self._file(self.secrets_file, True).get(entry.env)
        if v:
            return v
        v = self._file(self.dotenv, False).get(entry.env)
        if v:
            return v
        if entry.dev_generate and self.environment in DEV_ENVIRONMENTS:
            return self._generated(entry)
        return None

    def _generated(self, entry: SecretEntry) -> str:
        import fcntl
        self.dev_file.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dev_file.parent, 0o700)
        fd = os.open(self.dev_file, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)              # several workers may start at once: one writes, the others read it
            os.fchmod(fd, 0o600)
            have = parse_env_file(self.dev_file)
            if not have.get(entry.env):
                with open(self.dev_file, "a", encoding="utf-8") as f:
                    f.write(f"{entry.env}={_rand.token_hex(entry.dev_generate)}\n")
                have = parse_env_file(self.dev_file)
            self._files.pop(self.dev_file, None)
            return have[entry.env]
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def describe(self, entry: SecretEntry) -> str:
        if entry.kind == "stored":
            return "database (encrypted, entered on a page)"
        where = ["environment (app.env)"]
        if self.secrets_file:
            where.append(self.secrets_file.name)
        if entry.dev_generate and self.environment in DEV_ENVIRONMENTS:
            where.append("generated for development")
        return f"{entry.env} in " + " or ".join(where)

    def health(self) -> dict:
        ok, why = True, ""
        try:
            self._file(self.secrets_file, True)
        except ProviderUnavailable as e:
            ok, why = False, e.message
        return {"provider": self.name, "ok": ok, "detail": why, "environment": self.environment}
