"""Staff access control: temporary passwords, password policy, lockout, two-step sign-in, sessions, office-IP rule, admin guards."""
import os
import time

os.environ.setdefault("CC_DATABASE_URL", "sqlite:///./test_cc.db")
os.environ["CC_DEMO_PASSWORD"] = "Test#Pass1"
os.environ["CC_ADAPTER_URL"] = "http://adapter.test"

import jwt  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import access  # noqa: E402
from app.main import app  # noqa: E402

PW = "Test#Pass1"
H = {"X-Requested-With": "cc-web"}


@pytest.fixture(scope="module")
def server():
    with TestClient(app) as c:
        yield c


def signin(user, pw=PW):
    c = TestClient(app)
    r = c.post("/login", data={"username": user, "password": pw}, follow_redirects=False)
    return c, r.headers["location"]


def admin():
    c, loc = signin("admin")
    assert loc == "/admin", loc
    return c


def security(c, **v):
    r = c.post("/api/admin/security", json={"value": v}, headers=H)
    assert r.status_code == 200, r.text
    return r.json()["value"]


def new_staff(a, username, role="agent"):
    r = a.post("/api/admin/users", json={"username": username, "full_name": username.title() + " Test", "role": role, "languages": "English"}, headers=H).json()
    return r["user"], r["temporary_password"]


def first_password(username, temp, new="Fresh#Pass2026"):
    c, _ = signin(username, temp)
    r = c.post("/api/account/password", json={"current": temp, "new": new}, headers=H)
    assert r.status_code == 200, r.text
    return c


# ---------------- building blocks ----------------
def test_totp_matches_rfc6238_vector():
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"  # "12345678901234567890"
    assert access.totp(secret, 59 // 30) == "287082"  # RFC 6238 appendix B, T=59, last 6 digits
    assert access.check_totp(secret, "287082", None, now=59) == 1
    assert access.check_totp(secret, "287082", 1, now=59) is None  # same code can't be used twice


def test_secret_sealing():
    t = access.seal("ABCDEF234567", "k1")
    assert "ABCDEF" not in t and access.unseal(t, "k1") == "ABCDEF234567"
    with pytest.raises(ValueError):
        access.unseal(t, "other-key")


def test_ranges():
    assert access.ip_allowed([], "1.2.3.4") and access.ip_allowed(["10.0.0.0/8"], "10.2.3.4")
    assert not access.ip_allowed(["10.0.0.0/8"], "11.2.3.4") and not access.ip_allowed(["10.0.0.0/8"], "testclient")
    with pytest.raises(ValueError):
        access.validate_ranges(["not-an-ip"])


# ---------------- staff page and first sign-in ----------------
def test_new_staff_must_choose_own_password(server):
    a = admin()
    u, temp = new_staff(a, "newbie")
    assert u["must_change_password"] and len(temp) >= 12
    assert a.post("/api/admin/users", json={"username": "newbie", "full_name": "Dup", "role": "agent"}, headers=H).status_code == 409
    c, loc = signin("newbie", temp)
    assert loc == "/workspace"
    assert c.get("/agent", headers={"Accept": "text/html"}, follow_redirects=False).headers["location"] == "/account"
    r = c.get("/api/agent/cases")
    assert r.status_code == 428 and r.json()["fix"] == "/account"
    assert c.get("/api/account").json()["blocker"] == "change_password"
    for bad, why in [("short1A!", "at least"), ("alllowercaseletters", "three of"), ("Newbie#Pass2026", "username"), (temp, "reuse")]:
        r = c.post("/api/account/password", json={"current": temp, "new": bad}, headers=H)
        assert r.status_code == 422 and why in r.json()["error"], (bad, r.text)
    assert c.post("/api/account/password", json={"current": "wrong", "new": "Fresh#Pass2026"}, headers=H).status_code == 422
    assert c.post("/api/account/password", json={"current": temp, "new": "Fresh#Pass2026"}, headers=H).status_code == 200
    assert c.get("/api/agent/cases").status_code == 200
    rows = a.get("/api/reports/audit").json()["rows"]
    assert any(r["action"] == "user_created" and r["target"] == "newbie" for r in rows)
    assert any(r["action"] == "password_changed" and r["user"] == "newbie" for r in rows)


def test_lockout_is_stored_and_admin_can_unlock(server):
    a = admin()
    u, temp = new_staff(a, "lockee")
    first_password("lockee", temp)
    for _ in range(5):
        assert signin("lockee", "Wrong#Pass2026")[1] == "/login?error=1"
    assert signin("lockee", "Fresh#Pass2026")[1] == "/login?error=locked"
    row = next(x for x in a.get("/api/admin/users").json()["users"] if x["username"] == "lockee")
    assert row["locked"]
    from app import security
    security._fails.clear()  # forget the per-address throttle, so only the database lock remains
    assert signin("lockee", "Fresh#Pass2026")[1] == "/login?error=locked"
    a.post(f"/api/admin/users/{u['id']}/unlock", headers=H)
    assert signin("lockee", "Fresh#Pass2026")[1] == "/workspace"


def test_two_step_sign_in(server):
    a = admin()
    u, temp = new_staff(a, "twostep")
    c = first_password("twostep", temp)
    from app import db as dbm, settings_store
    with dbm._Session() as db:  # agents only, so the demo admin (no authenticator) can still run this test
        settings_store.put(db, "security", {"mfa_required_roles": ["agent"]}, "test")
        db.commit()
    try:
        assert c.get("/api/agent/cases").status_code == 428
        s = c.post("/api/account/mfa/setup", headers=H).json()
        assert s["qr_svg"].startswith("<svg") and s["uri"].startswith("otpauth://totp/")
        secret = s["secret"].replace(" ", "")
        assert c.post("/api/account/mfa/confirm", json={"code": "000000"}, headers=H).status_code == 422
        now_code = access.totp(secret, int(time.time() // 30))
        assert c.post("/api/account/mfa/confirm", json={"code": now_code}, headers=H).status_code == 200
        assert c.get("/api/agent/cases").status_code == 200
        assert c.post("/api/account/mfa/disable", json={"code": now_code}, headers=H).status_code == 403  # required for agents now
        # Next sign-in needs a code
        c2, loc = signin("twostep", "Fresh#Pass2026")
        assert loc.startswith("/login/mfa") and c2.get("/api/agent/cases").status_code == 401
        r = c2.post("/login/mfa", data={"code": now_code, "next": "/agent"}, follow_redirects=False)  # already used
        assert r.headers["location"].startswith("/login/mfa?error=1")
        nxt = access.totp(secret, int(time.time() // 30) + 1)
        r = c2.post("/login/mfa", data={"code": nxt, "next": "/agent"}, follow_redirects=False)
        assert r.headers["location"] == "/agent" and c2.get("/api/agent/cases").status_code == 200
        # A stolen session cookie without the code step is refused
        from app.config import get_settings
        data = jwt.decode(c2.cookies.get("cc_session"), __import__("app.secrets_service", fromlist=["secret"]).secret("platform/secret-key", "tests"), algorithms=["HS256"])
        forged = jwt.encode({**data, "m": False}, __import__("app.secrets_service", fromlist=["secret"]).secret("platform/secret-key", "tests"), algorithm="HS256")
        c3 = TestClient(app)
        c3.cookies.set("cc_session", forged)
        assert c3.get("/api/agent/cases").status_code == 401
        # Admin resets it (lost phone): signed out, and must set it up again
        assert a.post(f"/api/admin/users/{u['id']}/reset-mfa", headers=H).json()["mfa"] is False
        assert c2.get("/api/agent/cases").status_code == 401
    finally:
        with dbm._Session() as db:  # back to the demo default for the other test modules
            settings_store.put(db, "security", {"mfa_required_roles": []}, "test")
            db.commit()


def test_sign_out_everywhere_and_role_change(server):
    a = admin()
    u, temp = new_staff(a, "multi")
    c1 = first_password("multi", temp)
    c2, _ = signin("multi", "Fresh#Pass2026")
    assert c1.post("/api/account/signout-everywhere", headers=H).status_code == 200
    assert c2.get("/api/agent/cases").status_code == 401 and c1.get("/api/agent/cases").status_code == 200
    a.post(f"/api/admin/users/{u['id']}/role", json={"role": "supervisor"}, headers=H)
    assert c1.get("/api/agent/cases").status_code == 401  # role changes take effect at the next sign-in
    c3, loc = signin("multi", "Fresh#Pass2026")
    assert loc == "/workspace"


def test_idle_timeout(server):
    c, _ = signin("agent")
    from app.config import get_settings
    key = __import__("app.secrets_service", fromlist=["secret"]).secret("platform/secret-key", "tests")
    data = jwt.decode(c.cookies.get("cc_session"), key, algorithms=["HS256"])
    c.cookies.set("cc_session", jwt.encode({**data, "la": int(time.time()) - 16 * 60}, key, algorithm="HS256"))
    r = c.get("/api/agent/cases")
    assert r.status_code == 401 and "without activity" in r.json()["error"]


def test_background_polling_does_not_extend_session(server):
    c, _ = signin("agent")
    from app.config import get_settings
    key = __import__("app.secrets_service", fromlist=["secret"]).secret("platform/secret-key", "tests")
    data = jwt.decode(c.cookies.get("cc_session"), key, algorithms=["HS256"])
    c2 = TestClient(app)
    c2.cookies.set("cc_session", jwt.encode({**data, "la": int(time.time()) - 120}, key, algorithm="HS256"))
    r = c2.get("/api/agent/overview", headers={"X-CC-Background": "1"})
    assert r.status_code == 200 and "cc_session=" not in r.headers.get("set-cookie", "")  # polling doesn't renew
    r = c2.get("/api/agent/overview")
    assert "cc_session=" in r.headers.get("set-cookie", "")  # real activity does


def test_admin_office_ip_rule(server):
    a = admin()
    r = a.post("/api/admin/security", json={"value": {"admin_ip_allowlist": ["10.0.0.0/8"]}}, headers=H)
    assert r.status_code == 422 and "lock you out" in r.json()["error"]
    assert a.post("/api/admin/security", json={"value": {"admin_ip_allowlist": ["nope"]}}, headers=H).status_code == 422
    from app import db as dbm, settings_store
    with dbm._Session() as db:
        settings_store.put(db, "security", {"admin_ip_allowlist": ["10.0.0.0/8"]}, "test")
        db.commit()
    try:
        assert signin("admin")[1] == "/login?error=ip"
        assert a.get("/api/admin/users").status_code == 403  # an existing admin session stops working too
        assert signin("agent")[1] == "/workspace"  # the rule is for administrator accounts only
    finally:
        from app.manage import main
        assert main(["clear-admin-ip"]) == 0
    assert signin("admin")[1] == "/admin"


def test_admin_guards_and_policy_limits(server):
    a = admin()
    me = a.get("/api/admin/users").json()["me"]
    assert a.post(f"/api/admin/users/{me}/active", json={"active": False}, headers=H).status_code == 422
    assert a.post(f"/api/admin/users/{me}/role", json={"role": "agent"}, headers=H).status_code == 422
    assert a.post("/api/admin/users", json={"username": "x", "full_name": "Too Short", "role": "agent"}, headers=H).status_code == 422
    assert a.post("/api/admin/users", json={"username": "okname", "full_name": "Bad Role", "role": "king"}, headers=H).status_code == 422
    assert a.post("/api/admin/security", json={"value": {"mfa_required_roles": ["agent"]}}, headers=H).status_code == 422  # admin must stay
    assert a.post("/api/admin/security", json={"value": {"idle_minutes": 1}}, headers=H).status_code == 422
    assert a.post("/api/admin/security", json={"value": {"bogus": 1}}, headers=H).status_code == 422
    u, temp = new_staff(a, "resetme")
    r = a.post(f"/api/admin/users/{u['id']}/reset-password", headers=H).json()
    assert r["temporary_password"] != temp and r["user"]["must_change_password"]
    assert signin("resetme", temp)[1] == "/login?error=1"
    ag, _ = signin("agent")
    assert ag.get("/api/admin/users").status_code == 403 and ag.get("/staff", headers={"Accept": "text/html"}).status_code == 403
    assert ag.get("/account", headers={"Accept": "text/html"}).status_code == 200
