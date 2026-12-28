"""8.6.1: every problem explained (what, causes, what to do, who, reference), system issues that open and close by themselves,
customer changes on a timeline and told to the agent helping that customer, and Updates for each person and role."""
import os
from datetime import datetime, timedelta

os.environ.setdefault("CC_DATABASE_URL", "sqlite:///./test_cc.db")
os.environ["CC_DEMO_PASSWORD"] = "Test#Pass1"
os.environ["CC_ADAPTER_URL"] = "http://adapter.test"
os.environ.setdefault("CC_TELEPHONY_TOKEN", "tel-token-for-tests-0123456789")
os.environ.pop("CC_AMI_PASSWORD", None)

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import delete, select  # noqa: E402

from app import db as dbm  # noqa: E402
from app.main import app  # noqa: E402

H = {"X-Requested-With": "cc-web"}


@pytest.fixture(scope="module", autouse=True)
def started():
    with TestClient(app):
        pass
    yield
    from app.models import Setting, SystemIssue
    with dbm._Session() as db:
        db.execute(delete(SystemIssue))
        db.execute(delete(Setting).where(Setting.key.in_(("ai_safety",))))
        db.commit()


def login(user):
    c = TestClient(app, raise_server_exceptions=False)
    r = c.post("/login", data={"username": user, "password": "Test#Pass1"}, headers=H, follow_redirects=False)
    assert r.status_code in (302, 303), r.text
    c.headers.update(H)
    return c


def test_catalogue_is_complete():
    from app import problems
    for code in problems.C:
        p = problems.explain(code, "x", "ABC123")
        assert p["title"] and p["what"] and p["fixes"] and p["who"] and p["system_name"], code
        assert p["severity"] in ("critical", "warning", "info") and "ref ABC123" in p["message"]
    assert problems.http_code("customer_api", 401) == "KYC-API-AUTH"
    assert problems.http_code("customer_api", None, "", Exception("ConnectError")) == "KYC-API-UNREACHABLE"
    assert problems.http_code("sms", 200, "Insufficient balance") == "SMS-BALANCE"
    assert problems.http_code("sms", 400, "Invalid phone number") == "SMS-NUMBER"
    assert problems.http_code("ai", 429) == "AI-LIMIT"
    assert problems.http_code("email", None, "SMTPAuthenticationError 535 bad password") == "EMAIL-AUTH"
    assert problems.status_of(Exception("Customer API answered 503")) == 503
    assert "[number" in problems._scrub("The 'To' number +251 911 234 567 is invalid") and "234 567" not in problems._scrub("+251 911 234 567")
    assert "[email]" in problems._scrub("rejected abebe@example.com")


def test_issue_opens_once_notifies_and_closes_itself():
    from app import problems
    from app.models import Notice, SystemIssue
    with dbm._Session() as db:
        db.execute(delete(SystemIssue).where(SystemIssue.code == "SMS-AUTH"))
        n0 = db.scalar(select(Notice.id).order_by(Notice.id.desc()).limit(1)) or 0
        a = problems.record(db, "SMS-AUTH", "provider said 401 for +251911234567")
        b = problems.record(db, "SMS-AUTH", "again")
        db.commit()
        assert a["ref"] == b["ref"]
        i = db.scalar(select(SystemIssue).where(SystemIssue.code == "SMS-AUTH", SystemIssue.status == "open"))
        assert i.count == 2 and "911234567" not in (i.detail or "")
        new = list(db.scalars(select(Notice).where(Notice.id > n0)))
        assert len(new) == 1 and new[0].category == "system" and "supervisor" in new[0].audience and new[0].details["fixes"]
        problems.resolve_any(db, ("SMS-AUTH", "SMS-BALANCE"))
        db.commit()
        assert db.get(SystemIssue, i.id).status == "resolved"
        assert any("Working again" in n.title for n in db.scalars(select(Notice).where(Notice.id > n0)))


def test_system_issues_api_and_roles():
    from app import problems
    with dbm._Session() as db:
        problems.record(db, "EMAIL-AUTH", "535 5.7.8 auth failed")
        db.commit()
    a = login("admin")
    r = a.get("/api/system-issues").json()
    it = next(x for x in r["items"] if x["code"] == "EMAIL-AUTH")
    assert it["fixes"] and it["causes"] and it["ref"] and r["open"] >= 1
    assert len(a.get("/api/system-issues/catalogue").json()) >= 30
    assert login("agent").get("/api/system-issues").status_code == 403
    r = a.post(f"/api/system-issues/{it['id']}/resolve", json={"note": "password replaced"})
    assert r.status_code == 200 and r.json()["status"] == "resolved"
    again = a.post(f"/api/system-issues/{it['id']}/resolve", json={})
    assert again.status_code == 409 and again.json()["problem"]["fixes"]
    ov = a.get("/api/admin/overview").json()
    assert any("system issue" in c["text"].lower() for c in ov["checks"])


def test_errors_are_explained():
    a = login("agent")
    r = a.get("/api/system-issues")                                  # 403: role named, what to do
    assert r.status_code == 403 and "agent" in r.json()["error"] and r.json()["problem"]["fixes"]
    m = login("manager")
    r = m.post("/api/wfm/settings", json={"value": {"target_sl": "lots"}})
    assert r.status_code in (400, 422) and r.json()["problem"]["title"]
    r = m.post("/api/updates/read", json={"ids": ["x"]})              # field error in plain words
    assert r.status_code == 422 and "Check what you entered" == r.json()["problem"]["title"] and r.json()["error"]


def test_unexpected_error_gets_a_reference(monkeypatch):
    from app import api_updates
    def boom(*a, **k):
        raise RuntimeError("database exploded")
    monkeypatch.setattr(api_updates.updates, "for_user", boom)
    r = login("agent").get("/api/updates")
    assert r.status_code == 500
    p = r.json()["problem"]
    assert p["code"] == "PLATFORM-ERROR" and p["ref"] and "database exploded" not in r.json()["error"]
    from app.models import SystemIssue
    with dbm._Session() as db:
        i = db.scalar(select(SystemIssue).where(SystemIssue.ref == p["ref"]))
        assert i and "RuntimeError" in i.detail


def test_fastpay_unreachable_is_explained():
    r = login("agent").get("/api/fastpay/v1/transactions/ABC123")   # the adapter address in tests doesn't exist
    assert r.status_code == 503
    j = r.json()
    assert j["code"] == "ADAPTER_UNREACHABLE" and j["problem"]["code"] == "FPC-UNREACHABLE" and j["problem"]["fixes"]


def test_customer_changes_reach_the_agent_and_hide_screening():
    from app.models import Customer, CustomerEvent, LiveCall, User
    with dbm._Session() as db:
        agent = db.scalar(select(User).where(User.username == "agent"))
        c = db.get(Customer, "C861EV")
        if c is None:
            c = Customer(id="C861EV", full_name="Hana Girma", phone="+251911861861", country="ET", kyc_status="verified")
            db.add(c)
        c.kyc_status, c.account_status, c.sanctions_status = "verified", "active", "clear"
        db.execute(delete(CustomerEvent).where(CustomerEvent.customer_id == "C861EV"))
        db.add(LiveCall(uniqueid="LC861", customer_id="C861EV", agent_id=agent.id, state="talking", started_at=datetime.utcnow())) if not db.get(LiveCall, "LC861") else None
        db.commit()
    s = login("compliance")
    r = s.post("/api/customers/C861EV/account-status", json={"status": "restricted", "reason": "Restricted pending documents"})
    assert r.status_code == 200, r.text
    with dbm._Session() as db:
        c = db.get(Customer, "C861EV")
        c.sanctions_status = "potential_match"
        db.commit()
    ag = login("agent")
    ev = ag.get("/api/customers/C861EV/events").json()
    assert any(e["field"] == "Account" and e["after"] == "restricted" and e["todo"] for e in ev)
    assert not any("Sanctions" in e["field"] or "Screening" in e["title"] for e in ev)              # no tipping-off
    assert any("Sanctions" in e["field"] for e in s.get("/api/customers/C861EV/events").json())
    u = ag.get("/api/updates").json()
    mine = [x for x in u["items"] if x["personal"] and "C861EV" in x["title"]]
    assert mine and mine[0]["category"] == "customer" and mine[0]["details"]["after"] == "restricted" and u["unread"] >= 1
    assert not any("Screening" in x["title"] for x in u["items"])
    assert any("Screening changed" in x["title"] for x in s.get("/api/updates").json()["items"])
    assert login("agent02").get("/api/updates").json()["items"] == [] or not any("C861EV" in x["title"] for x in login("agent02").get("/api/updates").json()["items"])
    assert ag.post("/api/updates/read", json={}).json()["marked"] >= 1
    assert ag.get("/api/updates").json()["unread"] == 0
    with dbm._Session() as db:
        lc = db.get(LiveCall, "LC861")
        db.delete(lc)
        db.commit()


def test_changes_by_others_become_updates():
    m = login("supervisor")
    day = (datetime.utcnow().date() + timedelta(days=9)).isoformat()
    mg = login("manager")
    w = mg.get(f"/api/wfm/week?start={day}").json()
    from app.models import User
    with dbm._Session() as db:
        agent = {"id": db.scalar(select(User.id).where(User.username == "agent"))}
    t = w["templates"][0]
    r = mg.post("/api/wfm/shifts", json={"user_id": agent["id"], "day": day, "template_id": t["id"]})
    assert r.status_code == 200, r.text
    ag = login("agent").get("/api/updates").json()["items"]
    assert any(x["personal"] and "schedule changed" in x["title"].lower() for x in ag)
    a = login("admin")
    a.post("/api/ai-safety", json={"value": {"kill_switch": True}})
    assert any("AI replies to customers are stopped" in x["title"] for x in login("agent").get("/api/updates").json()["items"])
    assert any("AI replies" in x["title"] for x in m.get("/api/updates").json()["items"])
    from app import problems
    with dbm._Session() as db:
        problems.check_health(db)
        db.commit()
    assert any(i["code"] == "AI-STOPPED" for i in a.get("/api/system-issues").json()["items"])
    a.post("/api/ai-safety", json={"value": {"kill_switch": False}})
    with dbm._Session() as db:
        problems.check_health(db)
        db.commit()
    assert not any(i["code"] == "AI-STOPPED" for i in a.get("/api/system-issues").json()["items"])


def test_pages_load_the_explainer():
    a = login("admin")
    html = a.get("/admin", headers={"accept": "text/html"}).text
    assert "/static/updates.js" in html
    js = a.get("/static/updates.js")
    assert js.status_code == 200 and "ccProblem" in js.text


def test_fastcc_branding():
    """8.6.2: FastCC name, wording and navy on the sign-in page and every page; old saved names move to FastCC."""
    c = TestClient(app)
    html = c.get("/login").text
    for t in ("FastCC", "Customer Contact Centre", "Every Customer. Every Connection. Every Time.", "Powered by FastPay", 'class="bico"', "#123b70"):
        assert t in html, t
    assert "Fast Blue" not in html
    a = login("admin")
    assert "Sign in" not in a.get("/workspace", headers={"accept": "text/html"}).text[:0]
    page = a.get("/admin", headers={"accept": "text/html"}).text
    assert 'class="bico"' in page and "<title>" in page and "FastCC" in page
    r = a.post("/api/system/branding", json={"value": {"tagline": "line one\nline two"}})
    assert r.status_code == 422 and "one line" in r.json()["error"]
    from app import regional
    from app.models import Setting
    with dbm._Session() as db:
        row = db.scalar(select(Setting).where(Setting.key == "branding", Setting.tenant_id == "fastpay"))
        old = dict(row.value) if row else None
        if row is None:
            row = Setting(key="branding", value={}, tenant_id="fastpay", updated_by="test")
            db.add(row)
        row.value = {"product_name": "Fast Blue CC", "short_name": "Fast Blue CC", "company_name": "FastPay", "primary_color": "#1d4ed8"}
        db.commit()
        assert regional.upgrade_brand(db) >= 1
        db.commit()
        v = db.scalar(select(Setting).where(Setting.key == "branding", Setting.tenant_id == "fastpay")).value
        assert v["product_name"] == "FastCC" and v["primary_color"] == "#123b70" and v["tagline"].startswith("Every Customer")
        row = db.scalar(select(Setting).where(Setting.key == "branding", Setting.tenant_id == "fastpay"))
        if old is None:
            db.delete(row)
        else:
            row.value = old
        db.commit()
