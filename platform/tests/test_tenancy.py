"""8.4.7: strict tenant isolation. A second tenant is created through the API; then every GET endpoint is called as each tenant
and must never show the other tenant's data; ids of the other tenant are refused; the ORM filter and write guard hold."""
import os
import re
from datetime import datetime

os.environ.setdefault("CC_DATABASE_URL", "sqlite:///./test_cc.db")
os.environ["CC_DEMO_PASSWORD"] = "Test#Pass1"
os.environ["CC_ADAPTER_URL"] = "http://adapter.test"
os.environ.setdefault("CC_TELEPHONY_TOKEN", "tel-token-for-tests-0123456789")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select, update  # noqa: E402

from app import db as dbm  # noqa: E402
from app import settings_store  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Case, Conversation, Customer, Setting, User  # noqa: E402
from app.security import hash_password  # noqa: E402

H = {"X-Requested-With": "cc-web"}
ACME = "acme-tenant"
ACME_MARK = ["Zebedee Acmeperson", "ACME0000001", "Acme Voice Desk", "acme-secret-note-7731", "Acmecontact Zed"]


@pytest.fixture(scope="module", autouse=True)
def started():
    with TestClient(app):
        pass


def login(user, host=None):
    c = TestClient(app)
    if host:
        c.headers["host"] = host
    r = c.post("/login", data={"username": user, "password": "Test#Pass1"}, headers=H, follow_redirects=False)
    assert r.status_code in (302, 303), r.text
    assert "error" not in r.headers.get("location", ""), r.headers.get("location")
    return c


@pytest.fixture(scope="module")
def tenants():
    admin = login("admin")
    r = admin.post("/api/tenants", json={"id": ACME, "name": "Acme Remit", "domain": "cc.acme-remit.test", "timezone": "Africa/Nairobi",
                                         "currency": "KES", "language": "sw", "admin": {"username": "acme.admin", "full_name": "Acme Admin"}}, headers=H)
    assert r.status_code == 200, r.text
    assert r.json()["one_time_password"]
    assert admin.post("/api/tenants", json={"id": ACME, "name": "Again", "admin": {"username": "x.y"}}, headers=H).status_code == 409
    with dbm.system_session(ACME) as db:
        a = db.scalar(select(User).where(User.username == "acme.admin"))
        a.password_hash, a.must_change_password = hash_password("Test#Pass1"), False
        for u, role in (("acme.agent", "agent"), ("acme.super", "supervisor"), ("acme.manager", "manager")):
            db.add(User(username=u, full_name=f"Acme {role}", role=role, password_hash=hash_password("Test#Pass1"), active=True))
        db.add(Customer(id="ACME0000001", full_name="Zebedee Acmeperson", phone="+254700000001", country="KE",
                        kyc_status="verified", account_status="active"))
        db.flush()
        db.add(Case(id="ACMECASE0001", customer_id="ACME0000001", category="Customer complaints", priority="P3", status="open",
                    department="Customer Care", transfer_ref="acme-secret-note-7731", opened_at=datetime.utcnow(), due_at=datetime.utcnow()))
        db.add(Conversation(id="acmeconv1", channel="telegram", contact_key="tg:999", contact_name="Acmecontact Zed", status="open",
                            unread=1, last_message_at=datetime.utcnow(), created_at=datetime.utcnow()))
        settings_store.put(db, "branding", {"product_name": "Acme Voice Desk", "short_name": "Acme Voice"}, "test")
        settings_store.put(db, "security", {"mfa_required_roles": []}, "test")
        db.commit()
    with dbm.system_session("fastpay") as db:
        cust = list(db.scalars(select(Customer).limit(40)))
        cases = list(db.scalars(select(Case).limit(5)))
        convs = list(db.scalars(select(Conversation).limit(5)))
    fast_mark = [c.id for c in cust] + [c.full_name for c in cust if len(c.full_name) > 9]
    return {"fast_mark": fast_mark, "fast_customer": cust[0].id, "fast_case": cases[0].id if cases else None,
            "fast_conv": convs[0].id if convs else None}


def _all_get_paths():
    return sorted(p for p, ops in app.openapi()["paths"].items() if "get" in ops and p.startswith("/api/"))


def _get_routes():
    return [p for p in _all_get_paths() if "{" not in p]


def test_every_get_endpoint_is_isolated(tenants):
    fast = {"admin": login("admin"), "manager": login("manager"), "supervisor": login("supervisor")}
    acme = {"admin": login("acme.admin"), "manager": login("acme.manager"), "supervisor": login("acme.super")}
    paths = _get_routes()
    assert len(paths) > 40
    checked = 0
    for path in paths:
        for role in fast:
            ra = acme[role].get(path)
            if ra.status_code == 200:
                leaked = [m for m in tenants["fast_mark"] if m in ra.text]
                assert not leaked, f"{path} as acme {role} shows FastPay data {leaked[:3]}"
                checked += 1
            else:
                assert ra.status_code < 500, f"{path} as acme {role}: {ra.status_code} {ra.text[:200]}"
            rf = fast[role].get(path)
            if rf.status_code == 200:
                leaked = [m for m in ACME_MARK if m in rf.text]
                assert not leaked, f"{path} as fastpay {role} shows Acme data {leaked}"
    assert checked > 40


def test_ids_of_another_tenant_are_refused(tenants):
    acme = login("acme.admin")
    fast = login("admin")
    paths = [p for p in _all_get_paths() if "{" in p]
    ids = {"customer_id": tenants["fast_customer"], "cid": tenants["fast_customer"], "case_id": tenants["fast_case"],
           "conv_id": tenants["fast_conv"], "cid_": tenants["fast_conv"]}
    tried = 0
    for p in paths:
        names = re.findall(r"{(\w+)(?::[^}]*)?}", p)
        if len(names) != 1:
            continue
        val = ids.get(names[0])
        if val is None:
            continue
        r = acme.get(re.sub(r"{[^}]+}", str(val), p))
        assert r.status_code in (403, 404, 422) or not any(m in r.text for m in tenants["fast_mark"]), f"{p}: {r.status_code} {r.text[:200]}"
        tried += 1
    assert tried >= 3
    # writes on another tenant's rows
    assert acme.post(f"/api/cases/{tenants['fast_case']}/notes", json={"note": "x"}, headers=H).status_code in (403, 404, 422)
    for who in (fast, login("manager"), login("supervisor"), login("agent")):
        r = who.get("/api/customers/ACME0000001")
        assert r.status_code in (403, 404) and "Zebedee" not in r.text


def test_orm_filter_and_write_guard(tenants):
    with dbm.system_session(ACME) as db:
        assert db.get(Customer, tenants["fast_customer"]) is None
        assert db.scalar(select(Customer).where(Customer.id == tenants["fast_customer"])) is None
        n = db.execute(update(Customer).where(Customer.id == tenants["fast_customer"]).values(full_name="hacked")).rowcount
        assert n == 0
        db.add(Customer(id="XX1", tenant_id="fastpay", full_name="Wrong tenant", phone="+1", country="US", kyc_status="pending"))
        with pytest.raises(dbm.TenantError):
            db.flush()
        db.rollback()
        assert {c.id for c in db.scalars(select(Customer))} == {"ACME0000001"}
    with dbm.system_session("fastpay") as db:
        assert db.get(Customer, tenants["fast_customer"]).full_name != "hacked"
        assert db.get(Customer, "ACME0000001") is None
    with dbm.system_session(dbm.NONE) as db:     # before sign-in: nothing at all
        assert db.scalar(select(Customer)) is None
        db.add(Case(id="NOPE1", category="x", priority="P3", status="open", department="x", opened_at=datetime.utcnow(), due_at=datetime.utcnow()))
        with pytest.raises(dbm.TenantError):
            db.flush()


def test_settings_branding_and_domain_are_per_tenant(tenants):
    with dbm.system_session(ACME) as db:
        assert settings_store.get(db, "branding")["product_name"] == "Acme Voice Desk"
        assert settings_store.get(db, "regional")["currency"] == "KES"
    with dbm.system_session("fastpay") as db:
        assert settings_store.get(db, "branding")["product_name"] != "Acme Voice Desk"
        assert {r.tenant_id for r in db.scalars(select(Setting).execution_options(all_tenants=True))} >= {"fastpay", ACME}
    page = TestClient(app, headers={"host": "cc.acme-remit.test"}).get("/login").text
    assert "Acme Voice" in page
    assert "Acme Voice" not in TestClient(app).get("/login").text
    a = login("acme.admin")
    t = a.get("/api/tenant").json()
    assert t["id"] == ACME and t["currency"] == "KES" and not t["platform_admin"]
    assert a.get("/api/tenants").status_code == 403
    lst = login("admin").get("/api/tenants").json()["tenants"]
    assert {x["id"] for x in lst} >= {"fastpay", ACME}
    # suspend: the tenant's people are signed out at once
    admin = login("admin")
    assert admin.post(f"/api/tenants/{ACME}", json={"active": False}, headers=H).status_code == 200
    assert a.get("/api/tenant").status_code == 401
    assert admin.post(f"/api/tenants/{ACME}", json={"active": True}, headers=H).status_code == 200
    assert admin.post("/api/tenants/fastpay", json={"active": False}, headers=H).status_code == 422


def test_postgres_row_level_security_is_a_second_wall(tenants):
    """On PostgreSQL the database itself refuses other tenants' rows, even for raw SQL that skips the ORM filter."""
    from sqlalchemy import text
    eng = dbm.engine()
    if eng.dialect.name != "postgresql":
        pytest.skip("row-level security is PostgreSQL only (laptop installs use SQLite and the ORM filter)")
    with eng.begin() as c:
        c.execute(text("SELECT set_config('app.tenant', :t, true)"), {"t": ACME})
        assert c.execute(text("SELECT count(*) FROM customers WHERE tenant_id = 'fastpay'")).scalar() == 0
        assert c.execute(text("SELECT count(*) FROM customers")).scalar() == 1
    with eng.begin() as c:
        c.execute(text("SELECT set_config('app.tenant', '-none-', true)"))
        assert c.execute(text("SELECT count(*) FROM users")).scalar() == 0
    with pytest.raises(Exception):
        with eng.begin() as c:
            c.execute(text("SELECT set_config('app.tenant', :t, true)"), {"t": ACME})
            c.execute(text("INSERT INTO notices (tenant_id, kind, severity, title, created_at) VALUES ('fastpay','x','info','x', now())"))
