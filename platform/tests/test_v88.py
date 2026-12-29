"""8.8: the eleven roles, single sign-on (a stand-in OpenID provider that signs real tokens), security monitoring, Security page."""
import json
import os
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

os.environ.setdefault("CC_DATABASE_URL", "sqlite:///./test_cc.db")
os.environ["CC_DEMO_PASSWORD"] = "Test#Pass1"
os.environ["CC_ADAPTER_URL"] = "http://adapter.test"
os.environ.setdefault("CC_TELEPHONY_TOKEN", "tel-token-for-tests-0123456789")
os.environ.pop("CC_AMI_PASSWORD", None)

import httpx  # noqa: E402
import jwt  # noqa: E402
import pytest  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import delete, select  # noqa: E402

from app import access, db as dbm, secmon, sso  # noqa: E402
from app.main import app  # noqa: E402
from app.models import AuditLog, Setting, SystemIssue, User  # noqa: E402

H = {"X-Requested-With": "cc-web"}
PW = "Test#Pass1-role"
MADE = []


@pytest.fixture(scope="module", autouse=True)
def started():
    with TestClient(app):
        pass
    yield
    with dbm.system_session() as db:
        db.execute(delete(SystemIssue))
        db.execute(delete(Setting).where(Setting.key.in_(("sso", "security_monitor"))))
        db.execute(delete(User).where(User.username.in_(MADE)))
        db.commit()


def make(username, profile, email=None):
    from app import roles
    base, job = roles.split(profile)
    with dbm.system_session() as db:
        u = db.scalar(select(User).where(User.username == username))
        if u is None:
            u = User(username=username, full_name=username.title(), role=base, job_role=job, password_hash="", status="available", email=email)
            db.add(u)
            MADE.append(username)
        u.role, u.job_role, u.email, u.active, u.sso_subject = base, job, email, True, None
        access.set_password(db, u, PW, must_change=False)
        u.mfa_enabled, u.locked_until, u.failed_logins = False, None, 0
        db.commit()


def login(user, pw=PW):
    c = TestClient(app, raise_server_exceptions=False)
    r = c.post("/login", data={"username": user, "password": pw}, headers=H, follow_redirects=False)
    assert r.status_code in (302, 303) and "error" not in r.headers.get("location", ""), (user, r.headers.get("location"))
    c.headers.update(H)
    return c


# ------------------------------------------------------------------ roles
def test_telephony_admin_is_an_admin_for_the_phone_system_only():
    make("t_tel", "telephony_admin")
    c = login("t_tel")
    assert c.get("/pbx").status_code == 200
    assert c.get("/staff").status_code == 403
    assert c.get("/settings").status_code == 403
    assert c.get("/api/pbx/numbers").status_code != 403
    assert c.post("/api/admin/users", json={"username": "x_new", "full_name": "X New", "role": "agent"}).status_code == 403
    me = c.get("/api/me").json()
    assert me["profile"] == "telephony_admin" and me["home"] == "/pbx" and me["role_label"] == "Telephony administrator"


def test_security_admin_manages_people_but_not_administrator_roles():
    make("t_sec", "security_admin")
    c = login("t_sec")
    assert c.get("/staff").status_code == 200 and c.get("/security").status_code == 200
    assert c.get("/pbx").status_code == 403
    r = c.post("/api/admin/users", json={"username": "t_newagent", "full_name": "New Agent", "role": "agent"})
    assert r.status_code == 200, r.text
    MADE.append("t_newagent")
    r = c.post("/api/admin/users", json={"username": "t_newtel", "full_name": "New Tel", "role": "telephony_admin"})
    assert r.status_code == 403 and "system administrator" in r.text
    a = login("admin", "Test#Pass1")
    r = a.post("/api/admin/users", json={"username": "t_newtel", "full_name": "New Tel", "role": "telephony_admin"})
    assert r.status_code == 200 and r.json()["user"]["role"] == "telephony_admin" and r.json()["user"]["base_role"] == "admin"
    MADE.append("t_newtel")


def test_auditor_and_management_look_but_do_not_change():
    make("t_aud", "auditor")
    c = login("t_aud")
    assert c.get("/security").status_code == 200
    assert c.get("/api/security").status_code == 200
    r = c.post("/api/security/monitor", json={"value": secmon.DEFAULT})
    assert r.status_code == 403 and "look but not change" in r.text
    assert c.post("/api/account/language", json={"lang": "en"}).status_code != 403    # own account still works
    page = c.get("/compliance").text
    assert '"read_only": true' in page
    make("t_mgmt", "management")
    m = login("t_mgmt")
    assert m.get("/analytics").status_code == 200 and m.get("/pbx").status_code == 403
    assert m.post("/api/cases", json={}).status_code == 403


def test_kyc_officer_sees_kyc_not_screening():
    make("t_kyc", "kyc_officer")
    c = login("t_kyc")
    assert c.get("/compliance").status_code == 200
    assert c.get("/api/compliance/hits").status_code == 403
    assert c.get("/api/compliance/alerts").status_code == 403
    assert c.get("/api/compliance/overview").status_code != 403


def test_last_full_administrator_rule_ignores_narrowed_admins():
    with dbm.system_session() as db:
        n = access.active_admins(db)
        assert n == db.query(User).filter(User.role == "admin", User.job_role.is_(None), User.active.is_(True)).count()


# ------------------------------------------------------------------ single sign-on
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
ISS = "https://idp.test/tenant"
CLIENT = "fastcc-client"


class Idp:
    """A stand-in OpenID provider: discovery, keys, token endpoint."""
    def __init__(self):
        self.claims, self.nonce, self.code, self.status = {}, None, "the-code", 200

    def handler(self, req: httpx.Request):
        u = str(req.url)
        if u.endswith("/.well-known/openid-configuration"):
            return httpx.Response(200, json={"issuer": ISS, "authorization_endpoint": ISS + "/authorize", "token_endpoint": ISS + "/token",
                                             "jwks_uri": ISS + "/keys"})
        if u.endswith("/keys"):
            jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key()))
            return httpx.Response(200, json={"keys": [{**jwk, "kid": "k1", "use": "sig", "alg": "RS256"}]})
        if u.endswith("/token"):
            form = parse_qs(req.content.decode())
            assert form["client_secret"] == ["s3cret-value"] and form["code"] == [self.code] and form["code_verifier"]
            if self.status != 200:
                return httpx.Response(self.status, json={"error": "invalid_grant", "error_description": "code expired"})
            now = datetime.now(timezone.utc)
            c = {"iss": ISS, "aud": CLIENT, "sub": "sub-" + self.claims.get("email", "x"), "iat": now, "exp": now + timedelta(minutes=5), "nonce": self.nonce, **self.claims}
            return httpx.Response(200, json={"id_token": jwt.encode(c, KEY, algorithm="RS256", headers={"kid": "k1"}), "access_token": "a"})
        return httpx.Response(404)


@pytest.fixture()
def idp(monkeypatch):
    p = Idp()
    monkeypatch.setattr(sso, "_client", lambda: httpx.Client(transport=httpx.MockTransport(p.handler)))
    sso._cache.clear()
    a = login("admin", "Test#Pass1")
    r = a.post("/api/sso", json={"value": {"enabled": True, "provider": "oidc", "issuer": ISS, "client_id": CLIENT, "client_secret": "s3cret-value"}})
    assert r.status_code == 200, r.text
    assert "s3cret" not in json.dumps(a.get("/api/sso").json())
    yield p
    with dbm.system_session() as db:
        db.execute(delete(Setting).where(Setting.key == "sso"))
        db.commit()


def sso_login(p: Idp, claims: dict, tamper=None):
    c = TestClient(app, raise_server_exceptions=False)
    assert "/auth/sso/start" in c.get("/login").text
    r = c.get("/auth/sso/start?next=/workspace", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith(ISS + "/authorize")
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert q["code_challenge_method"] == ["S256"] and q["client_id"] == [CLIENT]
    p.nonce, p.claims = q["nonce"][0], claims
    state = q["state"][0] if tamper != "state" else "forged"
    r = c.get(f"/auth/sso/callback?code={p.code}&state={state}", follow_redirects=False)
    c.headers.update(H)
    return c, r


def test_sso_signs_in_the_matching_account_and_links_it(idp):
    make("t_ssoagent", "agent", email="Abebe.K@fastpay.test")
    c, r = sso_login(idp, {"email": "abebe.k@fastpay.test", "amr": ["pwd", "mfa"], "name": "Abebe K"})
    assert r.status_code == 303 and r.headers["location"] == "/workspace", r.headers["location"]
    me = c.get("/api/me").json()
    assert me["username"] == "t_ssoagent"
    with dbm.system_session() as db:
        u = db.scalar(select(User).where(User.username == "t_ssoagent"))
        assert u.sso_subject == f"{ISS}|sub-abebe.k@fastpay.test"
        a = db.scalar(select(AuditLog).where(AuditLog.username == "t_ssoagent", AuditLog.action == "login").order_by(AuditLog.id.desc()))
        assert "single sign-on" in a.detail and "provider MFA" in a.detail and "id_token" not in a.detail


def test_sso_refuses_unknown_people_forged_state_and_other_audiences(idp):
    c, r = sso_login(idp, {"email": "stranger@elsewhere.test"})
    assert "error=sso" in r.headers["location"] and "No+active+FastCC+account" in r.headers["location"].replace("%20", "+")
    c, r = sso_login(idp, {"email": "abebe.k@fastpay.test"}, tamper="state")
    assert "error=sso" in r.headers["location"]
    c, r = sso_login(idp, {"email": "abebe.k@fastpay.test", "aud": "someone-else"})
    assert "error=sso" in r.headers["location"] and "another" in r.headers["location"]
    idp.status = 400
    c, r = sso_login(idp, {"email": "abebe.k@fastpay.test"})
    assert "error=sso" in r.headers["location"] and "refused" in r.headers["location"]


def test_sso_groups_set_roles_and_create_accounts_when_allowed(idp):
    a = login("admin", "Test#Pass1")
    r = a.post("/api/sso", json={"value": {"group_roles": {"grp-supervisors": "supervisor", "grp-agents": "agent"}, "create_accounts": True,
                                           "create_domains": "fastpay.test", "group_claim": "groups"}})
    assert r.status_code == 200, r.text
    c, r = sso_login(idp, {"email": "new.person@fastpay.test", "name": "New Person", "groups": ["grp-agents", "grp-supervisors"]})
    assert r.status_code == 303 and "error" not in r.headers["location"], r.headers["location"]
    me = c.get("/api/me").json()
    MADE.append(me["username"])
    assert me["profile"] == "supervisor" and me["username"] == "new.person"
    c, r = sso_login(idp, {"email": "outsider@other.test", "groups": ["grp-agents"]})
    assert "error=sso" in r.headers["location"]


def test_passwords_for_administrators_only(idp):
    a = login("admin", "Test#Pass1")
    assert a.post("/api/sso", json={"value": {"passwords": "admins_only"}}).status_code == 200
    make("t_pwagent", "agent")
    c = TestClient(app, raise_server_exceptions=False)
    r = c.post("/login", data={"username": "t_pwagent", "password": PW}, headers=H, follow_redirects=False)
    assert "error=sso" in r.headers["location"]
    login("admin", "Test#Pass1")          # break-glass still works


def test_sso_settings_are_checked():
    a = login("admin", "Test#Pass1")
    r = a.post("/api/sso", json={"value": {"enabled": True, "provider": "entra", "tenant": "common", "client_id": "x123"}})
    assert r.status_code == 422 and "common" in r.text
    r = a.post("/api/sso", json={"value": {"group_roles": {"g": "emperor"}}})
    assert r.status_code == 422


# ------------------------------------------------------------------ monitoring
def test_attacks_exports_and_backups_raise_and_close_alerts(tmp_path, monkeypatch):
    now = datetime.utcnow()
    log = tmp_path / "security.log"
    tv = datetime.now(timezone.utc).isoformat()
    log.write_text("".join(f'[Dec 29 16:00:0{i % 10}] SECURITY[1] res_security_log.c: SecurityEvent="InvalidAccountID",EventTV="{tv}",Severity="Error",'
                           f'Service="PJSIP",EventVersion="1",AccountID="100{i}",SessionID="x",LocalAddress="IPV4/TLS/10.0.0.1/5061",'
                           f'RemoteAddress="IPV4/TLS/203.0.113.9/5{i:03d}"\n' for i in range(25)))
    monkeypatch.setenv("CC_ASTERISK_SECURITY_LOG", str(log))
    st = tmp_path / "backup.json"
    st.write_text(json.dumps({"state": "failed", "message": "disk full", "last_ok_at": (now - timedelta(hours=50)).isoformat() + "Z"}))
    monkeypatch.setenv("CC_BACKUP_STATUS", str(st))
    with dbm.system_session() as db:
        db.execute(delete(AuditLog).where((AuditLog.ip == "198.51.100.7") | (AuditLog.username == "t_exporter")))
        for _ in range(12):
            db.add(AuditLog(username="anonymous", role="-", action="login_failed", target="admin", ip="198.51.100.7", at=now))
        for _ in range(21):
            db.add(AuditLog(username="t_exporter", role="manager", action="report_export", at=now))
        db.commit()
        out = secmon.check(db)
        db.commit()
        assert out["signin"]["198.51.100.7"] == 12 and out["sip"] == {"203.0.113.9": 25} and "t_exporter" in out["SEC-BULK-EXPORT"]
        open_codes = {(i.code, i.key) for i in db.scalars(select(SystemIssue).where(SystemIssue.status == "open"))}
        assert {("SEC-SIGNIN-ATTACK", "198.51.100.7"), ("SEC-SIP-ATTACK", "203.0.113.9"), ("SEC-BULK-EXPORT", "t_exporter"),
                ("BACKUP-FAILED", ""), ("BACKUP-OLD", "")} <= open_codes
        db.execute(delete(AuditLog).where(AuditLog.ip == "198.51.100.7"))
        db.execute(delete(AuditLog).where(AuditLog.username == "t_exporter"))
        db.commit()
    log.write_text("")
    st.write_text(json.dumps({"state": "ok", "last_ok_at": now.isoformat() + "Z", "file": "fastcc-x.tar.gz.enc"}))
    with dbm.system_session() as db:
        secmon.check(db)
        db.commit()
        left = {(i.code, i.key) for i in db.scalars(select(SystemIssue).where(SystemIssue.status == "open"))}
        assert not left & {("SEC-SIGNIN-ATTACK", "198.51.100.7"), ("SEC-SIP-ATTACK", "203.0.113.9"), ("SEC-BULK-EXPORT", "t_exporter"),
                           ("BACKUP-FAILED", ""), ("BACKUP-OLD", "")}


def test_security_page_audit_log_and_csv_export_is_recorded():
    make("t_aud", "auditor")
    c = login("t_aud")
    o = c.get("/api/security").json()
    assert {"kpis", "alerts", "privileged", "changes", "backup", "protect"} <= set(o) and o["can_edit"] is False
    r = c.get("/api/security/audit?action=login&days=1").json()
    assert r["rows"] and all(x["action"].startswith("login") for x in r["rows"])
    r = c.get("/api/security/audit.csv?days=1")
    assert r.status_code == 200 and r.text.startswith("time_utc,username")
    with dbm.system_session() as db:
        assert db.scalar(select(AuditLog).where(AuditLog.username == "t_aud", AuditLog.action == "security_audit_export"))
    ag = login("agent", "Test#Pass1")
    assert ag.get("/api/security").status_code == 403 and ag.get("/security").status_code == 403
