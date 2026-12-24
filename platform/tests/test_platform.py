import os
import re

import httpx
import pytest
import respx

os.environ.setdefault("CC_DATABASE_URL", "sqlite:///./test_cc.db")  # set CC_DATABASE_URL to run the suite on PostgreSQL
os.environ["CC_DEMO_PASSWORD"] = "Test#Pass1"
os.environ["CC_ADAPTER_URL"] = "http://adapter.test"
if os.environ["CC_DATABASE_URL"].endswith("test_cc.db") and os.path.exists("test_cc.db"):
    os.remove("test_cc.db")

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

PW = "Test#Pass1"
H = {"X-Requested-With": "cc-web"}


@pytest.fixture(scope="module")
def server():
    with TestClient(app) as c:
        yield c


def login(server, user):
    c = TestClient(app)
    r = c.post("/login", data={"username": user, "password": PW}, follow_redirects=False)
    assert r.status_code == 303 and "error" not in r.headers["location"], r.headers["location"]
    return c, r.headers["location"]


# ---------------- sign-in and pages ----------------
def test_login_sends_each_role_home(server):
    for user, home in [("agent", "/workspace"), ("supervisor", "/workspace"), ("manager", "/workspace"), ("compliance", "/compliance"), ("admin", "/admin")]:
        _, loc = login(server, user)
        assert loc == home


def test_wrong_password_and_lockout(server):
    c = TestClient(app)
    from app import db as dbm
    from app.models import User
    from app.security import hash_password
    with dbm._Session() as db:
        db.add(User(username="lockme", full_name="Lock Test", role="agent", password_hash=hash_password(PW)))
        db.commit()
    for _ in range(5):
        r = c.post("/login", data={"username": "lockme", "password": "nope"}, follow_redirects=False)
        assert r.headers["location"] == "/login?error=1"
    r = c.post("/login", data={"username": "lockme", "password": PW}, follow_redirects=False)
    assert r.headers["location"] == "/login?error=locked"


def test_pages_need_sign_in(server):
    c = TestClient(app)
    r = c.get("/manager", headers={"Accept": "text/html"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")
    assert c.get("/api/reports").status_code == 401


@pytest.mark.parametrize("user,allowed,denied", [
    ("agent", ["/agent"], ["/supervisor", "/manager", "/admin"]),
    ("supervisor", ["/agent", "/supervisor", "/manager"], ["/admin"]),
    ("manager", ["/supervisor", "/manager"], ["/agent", "/admin"]),
    ("compliance", ["/manager"], ["/agent", "/supervisor", "/admin"]),
    ("admin", ["/manager", "/admin"], ["/agent", "/supervisor"]),
])
def test_role_pages(server, user, allowed, denied):
    c, _ = login(server, user)
    for p in allowed:
        r = c.get(p, headers={"Accept": "text/html"})
        assert r.status_code == 200 and "window.CC=" in r.text, p
    for p in denied:
        assert c.get(p, headers={"Accept": "text/html"}).status_code == 403, p


def test_session_cookie_flags(server):
    c = TestClient(app)
    r = c.post("/login", data={"username": "agent", "password": PW}, follow_redirects=False)
    sc = r.headers["set-cookie"].lower()
    assert "httponly" in sc and "samesite=strict" in sc


# ---------------- reports ----------------
def test_report_catalogue_depends_on_role(server):
    ids = lambda u: {r["id"] for r in login(server, u)[0].get("/api/reports").json()}  # noqa: E731
    assert "risk_high" in ids("compliance") and "risk_high" not in ids("manager")
    assert ids("agent") == set()
    assert "kyc_disabled" in ids("supervisor") and "audit" in ids("admin")


def test_every_report_runs_for_its_roles(server):
    from app.reports import REPORTS
    for r in REPORTS.values():
        role = sorted(r.roles)[0]
        c, _ = login(server, role)
        res = c.get(f"/api/reports/{r.id}")
        assert res.status_code == 200, (r.id, res.text)
        body = res.json()
        assert body["columns"] and isinstance(body["rows"], list)


def test_report_forbidden_for_wrong_role(server):
    c, _ = login(server, "manager")
    assert c.get("/api/reports/risk_high").status_code == 403
    c, _ = login(server, "agent")
    assert c.get("/api/reports/kyc_disabled").status_code == 403


def test_kyc_disabled_masking(server):
    sup, _ = login(server, "supervisor")
    comp, _ = login(server, "compliance")
    a = sup.get("/api/reports/kyc_disabled").json()
    b = comp.get("/api/reports/kyc_disabled").json()
    assert a["summary"]["Accounts"] == b["summary"]["Accounts"] > 0
    assert all("***" in r["phone"] for r in a["rows"])
    assert all(re.search(r"\b[A-Z]\.$", r["name"]) for r in a["rows"])  # initials
    assert not any("***" in r["phone"] for r in b["rows"])
    # compliance-only reasons are hidden from supervisors
    assert not any(r["reason"] in ("Screening match under review", "Fraud investigation") for r in a["rows"])


def test_kyc_disabled_filters(server):
    c, _ = login(server, "compliance")
    rows = c.get("/api/reports/kyc_disabled?reason=kyc_expired&min_days=10").json()["rows"]
    assert rows and all(r["reason"] == "ID document expired" and r["days"] >= 10 for r in rows)
    assert c.get("/api/reports/kyc_disabled?min_days=abc").status_code == 422


def test_date_range_and_csv(server):
    c, _ = login(server, "manager")
    r = c.get("/api/reports/cc_daily?from=2026-01-01&to=2026-01-02")
    assert r.status_code == 200
    bad = c.get("/api/reports/cc_daily?from=yesterday")
    assert bad.status_code == 422
    csv = c.get("/api/reports/kyc_disabled.csv")
    assert csv.status_code == 200 and csv.headers["content-type"].startswith("text/csv")
    assert "attachment" in csv.headers["content-disposition"]
    assert csv.text.lstrip("﻿").startswith("Customer ID,Name,Phone")


def test_csv_formula_injection_guard():
    from app.reports import to_csv
    out = to_csv({"columns": [{"key": "n", "label": "N", "type": "text"}], "rows": [{"n": "=HYPERLINK(1)"}]})
    assert "'=HYPERLINK" in out


def test_dashboard(server):
    c, _ = login(server, "manager")
    d = c.get("/api/dashboard").json()
    assert d["kpi"]["calls"] > 0 and len(d["daily"]) >= 28 and d["intents"]


def test_reports_are_audited(server):
    m, _ = login(server, "manager")
    m.get("/api/reports/kyc_disabled.csv")
    a, _ = login(server, "admin")
    rows = a.get("/api/reports/audit").json()["rows"]
    assert any(r["action"] == "report_exported" and r["target"] == "kyc_disabled" and r["user"] == "manager" for r in rows)


# ---------------- supervisor actions ----------------
def test_supervisor_overview(server):
    c, _ = login(server, "supervisor")
    d = c.get("/api/supervisor/overview").json()
    assert d["agents"] and d["approvals"] and "today" in d


def test_post_needs_same_site(server):
    c, _ = login(server, "supervisor")
    rid = c.get("/api/supervisor/overview").json()["approvals"][0]["id"]
    r = c.post(f"/api/requests/{rid}/decision", json={"decision": "rejected"}, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403


def test_four_eyes_and_limits(server):
    from sqlalchemy import select

    from app import db as dbm
    from app.models import ServiceRequest, User
    with dbm._Session() as db:
        sup = db.scalar(select(User).where(User.username == "supervisor"))
        mine = db.scalar(select(ServiceRequest).where(ServiceRequest.status == "pending"))
        mine.requested_by = sup.id
        big = db.scalars(select(ServiceRequest).where(ServiceRequest.status == "pending", ServiceRequest.id != mine.id)).first()
        big.amount_usd, big.type = 5000, "refund"
        db.commit()
        mine_id, big_id = mine.id, big.id
    c, _ = login(server, "supervisor")
    r = c.post(f"/api/requests/{mine_id}/decision", json={"decision": "approved"}, headers=H)
    assert r.status_code == 403 and "own request" in r.json()["error"]
    r = c.post(f"/api/requests/{big_id}/decision", json={"decision": "approved"}, headers=H)
    assert r.status_code == 403 and "manager" in r.json()["error"]
    m, _ = login(server, "manager")
    assert m.post(f"/api/requests/{big_id}/decision", json={"decision": "approved", "note": "Checked"}, headers=H).json()["status"] == "approved"
    assert m.post(f"/api/requests/{big_id}/decision", json={"decision": "rejected"}, headers=H).status_code == 409


def test_assign_and_review(server):
    c, _ = login(server, "supervisor")
    d = c.get("/api/supervisor/overview").json()
    case_id, staff = d["at_risk"][0]["id"], d["staff"][0]["id"]
    assert c.post(f"/api/cases/{case_id}/assign", json={"assignee_id": staff}, headers=H).json()["assignee_id"] == staff
    call = d["review"][0]["id"]
    assert c.post(f"/api/calls/{call}/reviewed", headers=H).json()["reviewed"] is True
    a, _ = login(server, "agent")
    assert a.post(f"/api/calls/{call}/reviewed", headers=H).status_code == 403


def test_agent_cases(server):
    c, _ = login(server, "agent")
    assert isinstance(c.get("/api/agent/cases").json(), list)


def test_agent_overview_and_status(server):
    c, _ = login(server, "agent")
    d = c.get("/api/agent/overview").json()
    assert set(d["today"]) == {"calls", "aht_s", "csat", "fcr_pct"} and d["languages"] and len(d["queues"]) == len(d["languages"])
    assert d["cases"]["open"] >= d["cases"]["overdue"] >= 0
    assert c.post("/api/agent/status", json={"status": "break"}, headers=H).json()["status"] == "break"
    assert c.get("/api/agent/overview").json()["status"] == "break"
    assert c.post("/api/agent/status", json={"status": "on_call"}, headers=H).status_code == 422  # only the phone system sets on_call
    assert c.post("/api/agent/status", json={"status": "available"}, headers=H).json()["status"] == "available"
    m, _ = login(server, "manager")
    assert m.get("/api/agent/overview").status_code == 403
    a, _ = login(server, "admin")
    assert any(r["action"] == "agent_status" and r["user"] == "agent" for r in a.get("/api/reports/audit").json()["rows"])


def _customers_by_phone():
    from sqlalchemy import select

    from app import db as dbm
    from app.models import Customer
    with dbm._Session() as db:
        us = next(c for c in db.scalars(select(Customer)) if c.phone and c.phone.startswith("+1") and c.phone[2] not in "01" and c.phone[5] not in "01")
        if not db.get(Customer, "C-UKTEST"):
            db.add(Customer(id="C-UKTEST", full_name="Test Person", phone="+442079460958", country="GB", kyc_status="verified"))
            db.commit()
        return (us.id, us.phone), ("C-UKTEST", "+442079460958")


def test_dial_pad_directory_and_practice_calls(server, monkeypatch):
    monkeypatch.delenv("CC_ARI_URL", raising=False)
    c, _ = login(server, "agent")
    d = c.get("/api/telephony/directory").json()
    assert d["connected"] is False and d["my_extension"].isdigit() and d["departments"] and d["staff"]
    assert all(s["ext"].isdigit() for s in d["staff"])
    (us_id, us_phone), (other_id, _) = _customers_by_phone()
    r = c.post("/api/telephony/dial", json={"target_type": "customer", "value": us_id, "purpose": "Callback"}, headers=H).json()
    assert r["mode"] == "practice" and r["kind"] == "customer"
    assert us_phone[-4:] in r["shown"] and us_phone not in str(r)  # the full number never reaches the browser
    assert c.post("/api/telephony/dial", json={"target_type": "customer", "value": other_id}, headers=H).status_code == 422  # not US/Canada
    assert c.post("/api/telephony/dial", json={"target_type": "customer", "value": "C-NOPE"}, headers=H).status_code == 404
    dep = d["departments"][0]["ext"]
    assert c.post("/api/telephony/dial", json={"target_type": "extension", "value": dep}, headers=H).json()["kind"] == "department"
    other_staff = next(s for s in d["staff"] if s["ext"] != d["my_extension"])
    assert c.post("/api/telephony/dial", json={"target_type": "extension", "value": other_staff["ext"]}, headers=H).json()["label"] == other_staff["name"]
    assert c.post("/api/telephony/dial", json={"target_type": "extension", "value": d["my_extension"]}, headers=H).status_code == 422
    assert c.post("/api/telephony/dial", json={"target_type": "extension", "value": "99999"}, headers=H).status_code == 422
    ok = c.post("/api/telephony/dial", json={"target_type": "number", "value": "(415) 555-0134"}, headers=H).json()
    assert ok["shown"] == "+14155550134"
    for bad in ("+44 20 7946 0958", "+1 876 555 0134", "+1 900 555 0134", "12345"):  # UK, Jamaica, premium rate, too short
        assert c.post("/api/telephony/dial", json={"target_type": "number", "value": bad}, headers=H).status_code == 422, bad
    m, _ = login(server, "manager")   # managers have a phone now; only call-center roles call customers by ID
    assert m.post("/api/telephony/dial", json={"target_type": "number", "value": "4155550134"}, headers=H).status_code == 200
    assert m.post("/api/telephony/dial", json={"target_type": "customer", "value": us_id}, headers=H).status_code == 403
    a, _ = login(server, "admin")
    assert a.post("/api/telephony/dial", json={"target_type": "number", "value": "4155550134"}, headers=H).status_code == 403
    assert any(r["action"] == "outbound_call" and r["user"] == "agent" for r in a.get("/api/reports/audit").json()["rows"])


def test_dial_uses_asterisk_ari_when_configured(server, monkeypatch):
    monkeypatch.setenv("CC_ARI_URL", "http://pbx.test:8088")
    monkeypatch.setenv("CC_ARI_USER", "cc")
    monkeypatch.setenv("CC_ARI_PASSWORD", "secret")
    c, _ = login(server, "agent")
    with respx.mock(assert_all_called=True) as mock:
        route = mock.post("http://pbx.test:8088/ari/channels").mock(return_value=httpx.Response(200, json={"id": "chan-1"}))
        r = c.post("/api/telephony/dial", json={"target_type": "number", "value": "4155550134"}, headers=H).json()
        assert r["mode"] == "live" and r["state"] == "ringing_agent"
        q = route.calls[0].request.url.params
        assert q["extension"] == "+14155550134" and q["context"] == "from-agents" and q["endpoint"] == "PJSIP/" + r["from_extension"]
    with respx.mock() as mock:
        mock.post("http://pbx.test:8088/ari/channels").mock(return_value=httpx.Response(500))
        assert c.post("/api/telephony/dial", json={"target_type": "number", "value": "4155550134"}, headers=H).status_code == 503


# ---------------- FastPay proxy ----------------
def test_fastpay_proxy_sets_scopes_from_role(server):
    with respx.mock() as mock:
        route = mock.get("http://adapter.test/v1/transactions/TXN1").respond(200, json={"customerFacingStatus": "paid"})
        c, _ = login(server, "agent")
        r = c.get("/api/fastpay/v1/transactions/TXN1", headers={"X-User-Scopes": "compliance:read pii:unmasked"})
        assert r.json()["customerFacingStatus"] == "paid"
        sent = route.calls[0].request.headers["X-User-Scopes"]
        assert "compliance:read" not in sent and "pii:unmasked" not in sent and "transactions:read" in sent


def test_fastpay_proxy_blocks_other_paths_and_handles_outage(server):
    c, _ = login(server, "agent")
    assert c.get("/api/fastpay/admin").status_code == 404
    with respx.mock() as mock:
        mock.get("http://adapter.test/v1/health").mock(side_effect=httpx.ConnectError("down"))
        r = c.get("/api/fastpay/v1/health")
        assert r.status_code == 503 and r.json()["code"] == "ADAPTER_UNREACHABLE"


def test_health_and_metrics(server):
    c = TestClient(app)
    assert c.get("/healthz").json()["status"] == "ok"
    assert "cc_kyc_blocked_accounts" in c.get("/metrics").text


def test_production_refuses_dev_secret(monkeypatch):
    from app.config import get_settings
    monkeypatch.setenv("CC_ENVIRONMENT", "production")
    get_settings.cache_clear()
    try:
        with pytest.raises(RuntimeError):
            with TestClient(app):
                pass
    finally:
        monkeypatch.delenv("CC_ENVIRONMENT")
        get_settings.cache_clear()


def test_manage_create_user_and_sign_in(server):
    from app.manage import main
    assert main(["create-user", "ops.admin", "admin", "Ops Admin"], password_reader=lambda: "Long#Password123") == 0
    assert main(["create-user", "ops.admin", "admin", "Ops Admin"], password_reader=lambda: "x" * 12) == 1
    assert main(["create-user", "bad", "superuser", "X"], password_reader=lambda: "x" * 12) == 1
    c = TestClient(app)
    r = c.post("/login", data={"username": "ops.admin", "password": "Long#Password123"}, follow_redirects=False)
    assert r.headers["location"] == "/admin"
    assert main(["disable-user", "ops.admin"]) == 0
    r = TestClient(app).post("/login", data={"username": "ops.admin", "password": "Long#Password123"}, follow_redirects=False)
    assert "error" in r.headers["location"]


def test_call_forecast(server):
    c, _ = login(server, "manager")
    d = c.get("/api/analytics/forecast?days=7").json()
    assert len(d["days"]) == 7 and len(d["grid"]) == 7 * 24 and len(d["recent"]) == 28
    for day in d["days"]:
        assert day["low"] <= day["calls"] <= day["high"] and day["person_calls"] <= day["calls"] + 1
    a = d["accuracy"]
    assert a["daily_error_pct"] is not None and a["naive_daily_error_pct"] is not None and "weekday" in d["method"].lower()
    ag, _ = login(server, "agent")
    assert ag.get("/api/analytics/forecast").status_code == 403


def test_forecast_learns_weekly_pattern():
    """On a clean weekly pattern (busy Mondays, quiet Sundays) the forecast reproduces it and beats 'same as last week' or ties it."""
    from datetime import date, datetime, timedelta
    from app.analytics import _predict
    start = date(2026, 11, 2)  # a Monday
    series = {}
    for k in range(1, 9):
        for i in range(7):
            d = start - timedelta(days=7 * k) + timedelta(days=i)
            for h in range(8, 18):
                series[(d, h)] = 20 if d.weekday() == 0 else (2 if d.weekday() == 6 else 10)
    p = _predict(series, start, 7, 6, 0.75)
    assert round(p[(start, 10)]) == 20 and round(p[(start + timedelta(days=6), 10)]) == 2 and p[(start, 3)] == 0
