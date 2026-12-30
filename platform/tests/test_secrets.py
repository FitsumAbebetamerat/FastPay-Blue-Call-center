"""9.3 AWS-ready preparation: every credential goes through app/secrets_service. All values here are fake and made up per run."""
import json
import logging
import os
import re
import secrets
import shutil
import stat
import subprocess
from pathlib import Path

os.environ.setdefault("CC_DATABASE_URL", "sqlite:///./test_cc.db")
os.environ["CC_DEMO_PASSWORD"] = "Test#Pass1"
os.environ["CC_ADAPTER_URL"] = "http://adapter.test"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import secrets_service as sv  # noqa: E402
from app.main import app  # noqa: E402
from app.secrets_service import aws as awsmod  # noqa: E402
from app.secrets_service.base import SecretEntry  # noqa: E402
from app.secrets_service.catalog import CATALOG, check_catalog  # noqa: E402
from app.secrets_service.local import LocalProvider  # noqa: E402
from app.secrets_service.service import SecretsService, build_provider  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
H = {"X-Requested-With": "cc-web"}


def fake(n=20):
    return "MOCK-" + secrets.token_hex(n)


class MockProvider(sv.SecretsProvider):
    name = "mock"

    def __init__(self, values=None, boom=None):
        self.values, self.boom, self.asked = dict(values or {}), boom, []

    def fetch(self, entry, full_name):
        self.asked.append(full_name)
        if self.boom:
            raise self.boom
        return self.values.get(entry.name)


@pytest.fixture(scope="module", autouse=True)
def started():
    with TestClient(app):
        pass
    yield


def login(user):
    c = TestClient(app, raise_server_exceptions=False)
    r = c.post("/login", data={"username": user, "password": "Test#Pass1"}, headers=H, follow_redirects=False)
    assert r.status_code in (302, 303) and "error" not in r.headers.get("location", ""), r.headers.get("location")
    c.headers.update(H)
    return c


# ------------------------------------------------------------------------------------------------ names and catalog
def test_catalog_names_follow_the_convention():
    assert check_catalog() == []
    assert all(e.aws in ("ready", "needs-work", "stays-local") for e in CATALOG.values())
    svc = SecretsService(MockProvider(), "uat")
    assert svc.full_name("pbx/ari-password") == "fastcc/uat/pbx/ari-password"


def test_every_name_used_in_the_code_is_catalogued():
    used = set()
    for f in (ROOT / "app").rglob("*.py"):
        if "secrets_service" in f.parts:
            continue
        t = f.read_text()
        used |= set(re.findall(r"_sv\.(?:secret|unseal)\(\s*\"([a-z0-9/-]+)\"", t))
        used |= set(re.findall(r"_sv\.(?:secret|unseal)\(\s*'([a-z0-9/-]+)'", t))
        used |= set(re.findall(r"secret\(\"([a-z0-9-]+/[a-z0-9/-]+)\"", t))
    assert len(used) >= 15, used
    assert used <= set(CATALOG), used - set(CATALOG)
    from app import channels, integrations
    for sec, fields in integrations.SECRET_FIELDS.items():                 # names built at run time (f-strings)
        for fl in fields:
            assert f"integrations/{sec.replace('_', '-')}/{fl.replace('_', '-')}" in CATALOG
    for ch, fields in channels.SECRET_FIELDS.items():
        for fl in fields:
            assert f"channels/{ch}/{fl.replace('_', '-')}" in CATALOG
    assert set(integrations.FALLBACK_NAME.values()) <= set(CATALOG)


def test_no_credential_read_bypasses_the_service():
    """Integrations never read a credential from the environment or the settings object directly, and no value is in the code."""
    bad = []
    pat = re.compile(r"os\.environ(?:\.get)?[\(\[]\s*['\"](CC_[A-Z_]*(PASSWORD|SECRET|TOKEN|_KEY)|FASTPAY_CLIENT_SECRET)['\"]")
    for f in (ROOT / "app").rglob("*.py"):
        if "secrets_service" in f.parts:
            continue
        for i, line in enumerate(f.read_text().splitlines(), 1):
            if pat.search(line) or "secret_key.get_secret_value()" in line or "demo_password.get_secret_value()" in line:
                bad.append(f"{f.name}:{i}: {line.strip()[:100]}")
    assert not bad, "\n".join(bad)
    from app.config import Settings
    assert Settings.model_fields["secret_key"].default.get_secret_value() == ""
    assert Settings.model_fields["demo_password"].default.get_secret_value() == ""


# ------------------------------------------------------------------------------------------------ the service with mock secrets
def test_mock_values_audit_and_missing():
    v = fake()
    with sv.using(MockProvider({"pbx/ari-password": v})) as svc:
        assert sv.secret("pbx/ari-password", "dial pad") == v
        assert sv.secret("pbx/ari-password", "dial pad") == v
        assert sv.secret("meet/api-key", "video") == ""                         # not set: "", as callers expect
        with pytest.raises(sv.SecretMissing) as e:
            sv.secret("meet/api-key", "video", required=True)
        assert "meet/api-key" in str(e.value)
        use = svc.audit.uses[("pbx/ari-password", "dial pad")]
        assert use["count"] == 2 and use["outcome"] == "ok"
        assert svc.audit.uses[("meet/api-key", "video")]["outcome"] == "missing"
        assert svc.provider.asked[0] == "fastcc/test/pbx/ari-password"         # the provider is asked by full name
        inv = {r["name"]: r for r in svc.inventory()}
        assert inv["pbx/ari-password"]["status"] == "ok" and inv["pbx/ari-password"]["uses"] == 2
        assert v not in json.dumps(svc.inventory()) and v not in json.dumps(svc.audit.failures)


def test_validation_and_fatal_only_where_listed():
    with sv.using(MockProvider({"platform/secret-key": "change-me", "pbx/ari-password": "short"}), "uat") as svc:
        assert sv.secret("platform/secret-key", "x") == "change-me"            # uat: reported, not fatal (keeps servers running)
        assert svc.audit.uses[("platform/secret-key", "x")]["outcome"].startswith("invalid")
        assert sv.secret("pbx/ari-password", "x") == "short"
        assert any("pbx/ari-password" in p for p in svc.startup_check())
    weak = "dev-only-" + secrets.token_hex(4)
    with sv.using(MockProvider({"platform/secret-key": weak}), "production"):
        with pytest.raises(sv.SecretInvalid) as e:
            sv.secret("platform/secret-key", "sessions")
        assert weak not in str(e.value) and weak not in repr(e.value)
    with sv.using(MockProvider({}), "production") as svc:
        with pytest.raises(sv.SecretMissing):
            svc.startup_check()


def test_environment_separation_and_refusals():
    v = fake()
    with sv.using(MockProvider({"pbx/ami-password": v}), "uat") as svc:
        assert svc.get("fastcc/uat/pbx/ami-password") == v
        with pytest.raises(sv.SecretAccessDenied):
            svc.get("fastcc/production/pbx/ami-password")                      # another environment's name
        with pytest.raises(sv.SecretAccessDenied):
            svc.get("billing/stripe-key")                                      # not catalogued
        with pytest.raises(sv.SecretAccessDenied):
            svc.get("channels/telegram/bot-token")                             # page-entered: only through unseal()
    with pytest.raises(ValueError):
        SecretsService(MockProvider(), "staging")


def test_provider_errors_never_echo_values():
    v = fake()
    with sv.using(MockProvider(boom=RuntimeError(f"connection to db failed with password {v}"))):
        with pytest.raises(sv.ProviderUnavailable) as e:
            sv.secret("platform/database-url", "database")
        assert v not in str(e.value) and "RuntimeError" in str(e.value)
    with sv.using(MockProvider()):
        with pytest.raises(sv.SecretInvalid) as e:
            sv.unseal("channels/telegram/bot-token", "m1.garbage", lambda t: (_ for _ in ()).throw(ValueError(f"bad {v}")), "telegram")
        assert v not in str(e.value) and "Enter it again" in str(e.value)


def test_injected_provider_reaches_every_integration_unchanged():
    """Swap the provider; integrations pick the new values up without any change to their code."""
    from app import ai, integrations, meetings, pbx, phone, settings_store
    vals = {"pbx/phone-secret": fake(), "meet/api-key": fake(4), "meet/api-secret": fake(), "sms/api-key": fake(),
            "ai/anthropic-api-key": fake(), "pbx/ari-password": fake()}
    with sv.using(MockProvider(vals)):
        assert phone.secret() == vals["pbx/phone-secret"] == pbx.secret()
        assert meetings.key() == vals["meet/api-key"] and meetings._secret() == vals["meet/api-secret"]
        from app import db as dbm
        with dbm.system_session() as db:
            settings_store.put(db, "integrations", {"sms": {**(integrations.cfg(db).get("sms") or {}), "api_key": ""}}, "test")
            assert integrations.secret(db, "sms", "api_key") == vals["sms/api-key"]     # saved value empty: app.env fallback
            db.rollback()
        assert ai.AnthropicProvider("claude-test", 5).key == vals["ai/anthropic-api-key"]


# ------------------------------------------------------------------------------------------------ local provider (WSL)
def test_local_provider_sources_permissions_and_dev_generation(tmp_path):
    e = CATALOG["platform/secret-key"]
    env = {"CC_STORAGE_DIR": str(tmp_path / "st")}
    f = tmp_path / "extra.env"
    v = fake()
    f.write_text(f"# comment\nCC_SECRET_KEY='{v}'\n")
    os.chmod(f, 0o644)
    p = LocalProvider("development", secrets_file=str(f), dotenv=None, environ=env)
    with pytest.raises(sv.ProviderUnavailable) as x:
        p.fetch(e, "fastcc/development/platform/secret-key")                    # readable by others: refused
    assert "chmod 600" in str(x.value)
    os.chmod(f, 0o600)
    assert p.fetch(e, "") == v
    env["CC_SECRET_KEY"] = "from-environment-" + secrets.token_hex(16)
    assert p.fetch(e, "") == env["CC_SECRET_KEY"]                              # the environment wins
    # development: a missing marked secret is generated once, privately, and stays the same
    q = LocalProvider("development", dotenv=None, environ={"CC_STORAGE_DIR": str(tmp_path / "st2")})
    g1, g2 = q.fetch(e, ""), LocalProvider("development", dotenv=None, environ={"CC_STORAGE_DIR": str(tmp_path / "st2")}).fetch(e, "")
    assert g1 and g1 == g2 and len(g1) == 64
    gf = tmp_path / "st2" / "secrets" / "development.env"
    assert stat.S_IMODE(gf.stat().st_mode) == 0o600 and stat.S_IMODE(gf.parent.stat().st_mode) == 0o700
    assert q.fetch(CATALOG["pbx/ari-password"], "") is None                    # only entries marked dev_generate
    # uat / production: never generated
    for env_name in ("uat", "production"):
        assert LocalProvider(env_name, dotenv=None, environ={"CC_STORAGE_DIR": str(tmp_path / "st3")}).fetch(e, "") is None
    assert not (tmp_path / "st3").exists()


# ------------------------------------------------------------------------------------------------ AWS adapter (prepared, inactive)
class FakeAwsError(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.response = {"Error": {"Code": code, "Message": msg}}


class FakeSecretsManager:
    def __init__(self, store):
        self.store, self.calls = store, 0

    def get_secret_value(self, SecretId):  # noqa: N803 - boto3's argument name
        self.calls += 1
        if SecretId.endswith("denied"):
            raise FakeAwsError("AccessDeniedException", "User arn:aws:iam::123456789012:role/x is not authorized")
        if SecretId not in self.store:
            raise FakeAwsError("ResourceNotFoundException", "Secrets Manager can't find the specified secret.")
        return {"Name": SecretId, "SecretString": self.store[SecretId]}


def test_aws_adapter_with_a_stand_in_client():
    v1, v2 = fake(), fake()
    client = FakeSecretsManager({"fastcc/uat/pbx/ari-password": v1, "fastcc/uat/pbx/ami-password": json.dumps({"value": v2})})
    prov = awsmod.AwsSecretsManagerProvider(client, environment="uat", cache_seconds=60)
    svc = SecretsService(prov, "uat")
    assert svc.get("pbx/ari-password") == v1 and svc.get("pbx/ami-password") == v2
    assert svc.get("pbx/ari-password") == v1 and client.calls == 2              # cached
    assert svc.get("meet/api-key") == ""                                        # not found → not set
    denied = SecretEntry("pbx/denied", "x")
    with pytest.raises(sv.ProviderUnavailable) as e:
        prov.fetch(denied, "fastcc/uat/pbx/denied")
    assert "123456789012" not in str(e.value) and "role" in str(e.value)
    assert "fastcc/uat/pbx/ari-password" in prov.describe(CATALOG["pbx/ari-password"]) or "AWS" in prov.describe(CATALOG["pbx/ari-password"])


def test_aws_cannot_be_selected_in_this_release(monkeypatch):
    assert awsmod.ENABLED is False
    with pytest.raises(sv.ProviderUnavailable) as e:
        build_provider("aws", "production")
    assert "not enabled" in str(e.value)
    with pytest.raises(sv.ProviderUnavailable):
        build_provider("vault", "production")
    src = (ROOT / "app" / "secrets_service" / "aws.py").read_text()
    assert "import boto3" not in src                                            # no AWS library, no network path
    for f in (ROOT / "app").rglob("*.py"):
        if f.name != "aws.py" and "test" not in f.name:
            assert "AwsSecretsManagerProvider(" not in f.read_text(), f


# ------------------------------------------------------------------------------------------------ never exposed
def test_logs_are_scrubbed(caplog):
    v = fake()
    with sv.using(MockProvider({"pbx/ami-password": v})):
        sv.secret("pbx/ami-password", "ami")
        caplog.handler.addFilter(sv.RedactingFilter())
        lg = logging.getLogger("cc_platform.test")
        lg.warning("AMI login sent Secret: %s", v)
        try:
            raise RuntimeError(f"refused {v}")
        except RuntimeError:
            lg.exception("failed")
        text = caplog.text + "".join(r.exc_text or "" for r in caplog.records)
        assert v not in text and "[secret pbx/ami-password]" in text
        from app import problems
        from app import db as dbm
        with dbm.system_session() as db:
            p = problems.record(db, "PLATFORM-ERROR", f"boom with {v}")
            from app.models import SystemIssue
            from sqlalchemy import select
            row = db.scalar(select(SystemIssue).order_by(SystemIssue.id.desc()))
            assert v not in (row.detail or "") and p
            db.rollback()


def test_no_api_answer_contains_a_credential(monkeypatch):
    """Distinctive fake values in every app.env secret, then every simple GET page an administrator can open: none may appear."""
    vals = {}
    for e in CATALOG.values():
        if e.env and e.env not in ("CC_DATABASE_URL", "CC_DEMO_PASSWORD", "CC_SECRET_KEY"):
            vals[e.env] = fake(16)
    for k, v in vals.items():
        monkeypatch.setenv(k, v)
    adm = login("admin")
    for k in list(vals):
        sv.secret(next(e.name for e in CATALOG.values() if e.env == k), "leak test")      # make every one "handed out"
    def get_paths(routes, prefix=""):
        for r in routes:
            if type(r).__name__ == "_IncludedRouter":           # FastAPI keeps included routers as wrappers
                yield from get_paths(r.original_router.routes, prefix + (r.include_context.prefix or ""))
            elif "GET" in (getattr(r, "methods", None) or ()):
                yield prefix + r.path
    seen, checked = [], 0
    for path in sorted(set(get_paths(app.routes))):
        if not path.startswith("/api/") or "{" in path or "public" in path or "stream" in path or "events" in path:
            continue
        resp = adm.get(path)
        checked += 1
        body = resp.text
        for k, v in vals.items():
            if v in body:
                seen.append(f"{path} shows {k}")
    print('GET pages checked for leaks:', checked)
    assert checked > 60, checked
    assert not seen, seen
    inv = adm.get("/api/system/secrets")
    assert inv.status_code == 200
    j = inv.json()
    assert j["aws_adapter"] == {"prepared": True, "enabled": False} and j["provider"]["provider"] == "local"
    names = {c["name"]: c for c in j["credentials"]}
    assert names["pbx/ari-password"]["set"] is True and names["pbx/ari-password"]["full_name"].startswith("fastcc/development/")
    assert all(v not in inv.text for v in vals.values())
    assert login("supervisor").get("/api/system/secrets").status_code == 403


# ------------------------------------------------------------------------------------------------ git
def test_env_files_ignored_and_examples_hold_placeholders_only():
    repo = ROOT.parent
    for ex in ("infra/.env.example", "platform/.env.example", "fastpay-connect-adapter/.env.example", "infra/asterisk/pbx.env.example"):
        p = repo / ex
        assert p.is_file(), ex
        for line in p.read_text().splitlines():
            line = line.split("#", 1)[0].strip()
            if "=" not in line:
                continue
            k, v = (x.strip() for x in line.split("=", 1))
            if re.search(r"(SECRET|PASSWORD|TOKEN|_KEY|API_KEY)$", k):
                assert v == "" or v.startswith("<") or v in ("demo", "demo-secret", "CHANGE-ME"), f"{ex}: {k} has a value"
    if not shutil.which("git") or not (repo / ".git").exists():
        pytest.skip("no git checkout")
    def ignored(path):
        return subprocess.run(["git", "check-ignore", "-q", path], cwd=repo).returncode == 0
    for path in (".env", "platform/.env", "infra/.env", "app.env", "pbx.env", "infra/asterisk/pbx.env", ".env.local",
                 "platform/storage/secrets/development.env", "x.secrets", "certs/server.pem", "server.key"):
        assert ignored(path), path
    for path in ("platform/.env.example", "infra/.env.example", "platform/app/secrets_service/service.py"):
        assert not ignored(path), path
