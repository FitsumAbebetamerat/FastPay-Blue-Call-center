"""Browser phones, PBX staff sync, live calls and the supervisors' live board."""
import os
import subprocess

os.environ.setdefault("CC_DATABASE_URL", "sqlite:///./test_cc.db")
os.environ["CC_DEMO_PASSWORD"] = "Test#Pass1"
os.environ["CC_ADAPTER_URL"] = "http://adapter.test"

import httpx  # noqa: E402
import pytest  # noqa: E402
import respx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app import db as dbm  # noqa: E402
from app import phone  # noqa: E402
from app.main import app  # noqa: E402
from app.models import AuditLog, LiveCall, User  # noqa: E402

H = {"X-Requested-With": "cc-web"}
SECRET = "0123456789abcdef0123456789abcdef"


@pytest.fixture(scope="module")
def server():
    with TestClient(app) as c:
        yield c


def login(user):
    c = TestClient(app)
    r = c.post("/login", data={"username": user, "password": "Test#Pass1"}, headers=H, follow_redirects=False)
    assert r.status_code in (302, 303), r.text
    return c


def _user(name):
    with dbm._Session() as db:
        u = db.scalar(select(User).where(User.username == name))
        return u.id, phone.extension(db, u)


def test_password_matches_the_pbx_formula(monkeypatch):
    monkeypatch.setenv("CC_PHONE_SECRET", SECRET)
    sh = subprocess.run(["bash", "-c", f"printf 'fastpay-phone:%s' 1001 | openssl dgst -sha256 -hmac '{SECRET}' -binary | base64 | tr -dc 'A-Za-z0-9' | head -c 24"],
                        capture_output=True, text=True, check=True).stdout
    assert phone.sip_password("1001") == sh and len(sh) == 24
    assert phone.sip_password("1001") != phone.sip_password("1002")


def test_phone_settings_by_mode(server, monkeypatch):
    monkeypatch.delenv("CC_PHONE_SECRET", raising=False)
    a = login("agent")
    r = a.get("/api/phone/me", headers=H).json()
    assert r["mode"] == "practice" and "password" not in r
    monkeypatch.setenv("CC_PHONE_SECRET", SECRET)
    r = a.get("/api/phone/me", headers=H).json()
    assert r["mode"] == "browser" and r["password"] == phone.sip_password(r["extension"]) and r["ws_url"] == "/phone/ws"
    assert r["can_supervise"] is False
    assert login("supervisor").get("/api/phone/me", headers=H).json()["can_supervise"] is True
    assert login("admin").get("/api/phone/me", headers=H).json()["mode"] == "none"
    with dbm._Session() as db:
        assert db.scalar(select(AuditLog).where(AuditLog.action == "phone_signin").limit(1))


def test_websocket_gate_for_nginx(server, monkeypatch):
    monkeypatch.setenv("CC_PHONE_SECRET", SECRET)
    assert login("agent").get("/api/phone/auth").status_code == 204
    assert login("admin").get("/api/phone/auth").status_code == 403
    assert TestClient(app).get("/api/phone/auth", follow_redirects=False).status_code in (401, 303, 307)


def test_pbx_staff_directory(server, monkeypatch):
    monkeypatch.setenv("CC_TELEPHONY_TOKEN", "tok")
    c = TestClient(app)
    assert c.get("/api/telephony/phones").status_code == 401
    rows = c.get("/api/telephony/phones", headers={"X-Telephony-Token": "tok"}).json()["phones"]
    by = {r["extension"]: r for r in rows}
    _, aext = _user("agent")
    _, sext = _user("supervisor")
    _, mext = _user("manager")
    assert by[aext]["role"] == "agent" and "CS-English" in by[aext]["queues"] and by[aext]["phone"] == "browser"
    assert by[sext]["role"] == "supervisor" and by[sext]["queues"] == ["SUPERVISORS"]
    assert by[mext]["role"] == "supervisor" and by[mext]["queues"] == []      # managers may listen, but take no queue calls
    assert all("password" not in r for r in rows)
    assert _user("admin")[1] not in by


def test_admin_sets_phone_type_and_desk_signin(server, monkeypatch):
    monkeypatch.setenv("CC_PHONE_SECRET", SECRET)
    uid, ext = _user("agent02")
    adm = login("admin")
    assert adm.post(f"/api/admin/users/{uid}/phone-signin", headers=H).status_code == 422      # browser phone: nothing to type in
    assert adm.post(f"/api/admin/users/{uid}/phone", json={"phone_type": "desk"}, headers=H).json()["phone"] == "desk"
    r = adm.post(f"/api/admin/users/{uid}/phone-signin", headers=H).json()
    assert r["username"] == ext and r["password"] == phone.sip_password(ext) and r["transport"] == "TLS"
    assert adm.post(f"/api/admin/users/{uid}/phone", json={"phone_type": "fax"}, headers=H).status_code == 422
    adm.post(f"/api/admin/users/{uid}/phone", json={"phone_type": "browser"}, headers=H)
    assert login("agent").post(f"/api/admin/users/{uid}/phone", json={"phone_type": "none"}, headers=H).status_code == 403


def test_live_call_lifecycle_and_board(server, monkeypatch):
    aid, aext = _user("agent")
    with dbm._Session() as db:
        db.get(User, aid).status = "available"
        cust = db.scalar(select(User).limit(0))  # noqa: F841
        phone.call_event(db, {"uniqueid": "L1", "event": "arrived", "caller": "+12025550147"})
        phone.call_event(db, {"uniqueid": "L1", "event": "queued", "queue": "CS-Amharic", "lang": "am", "intent": "Transaction status", "priority": "10"})
        db.commit()
    sup = login("supervisor")
    b = sup.get("/api/live", headers=H).json()
    row = next(r for r in b["calls"] if r["id"] == "L1")
    assert (row["state"], row["language"], row["priority"]) == ("waiting", "Amharic", 10)
    assert row["caller"] != "+12025550147" and row["caller"].endswith("47")          # masked on the board
    assert b["counts"]["waiting"] >= 1 and any(q["queue"] == "CS-Amharic" for q in b["queues"])
    # the agent sees who is calling while the phone rings
    pop = login("agent").get("/api/phone/call/L1", headers=H).json()
    assert pop["intent"] == "Transaction status" and pop["caller"].endswith("47")
    with dbm._Session() as db:
        phone.call_event(db, {"uniqueid": "L1", "event": "answered", "member": f"PJSIP/{aext}"})
        db.commit()
        assert db.get(User, aid).status == "on_call"
    b = sup.get("/api/live", headers=H).json()
    row = next(r for r in b["calls"] if r["id"] == "L1")
    assert row["state"] == "talking" and row["agent"]["ext"] == aext
    assert next(s for s in b["staff"] if s["id"] == aid)["on_call"] == "L1"
    with dbm._Session() as db:
        phone.call_ended(db, "L1")
        db.commit()
        assert db.get(LiveCall, "L1") is None and db.get(User, aid).status == "available"
    assert login("agent").get("/api/phone/call/L1", headers=H).status_code == 404
    assert login("agent").get("/api/live", headers=H).status_code == 403


def test_live_events_over_fastagi(server):
    from tests.test_pbx import _fake_asterisk
    aid, aext = _user("agent")
    _fake_asterisk({"agi_network": "yes", "agi_network_script": "fastpay-call-event", "agi_uniqueid": "L2",
                    "agi_arg_1": "event=queued", "agi_arg_2": "queue=CS-English", "agi_arg_3": "lang=en", "agi_arg_4": "intent=Agent request"}, {})
    _fake_asterisk({"agi_network": "yes", "agi_network_script": "fastpay-call-event?event=answered", "agi_uniqueid": "L2"},
                   {"GET VARIABLE MEMBERINTERFACE": f"200 result=1 (PJSIP/{aext})"})
    with dbm._Session() as db:
        c = db.get(LiveCall, "L2")
        assert (c.state, c.queue, c.agent_id) == ("talking", "CS-English", aid)
    _fake_asterisk({"agi_network": "yes", "agi_network_script": "fastpay-call-end", "agi_uniqueid": "L2",
                    "agi_arg_1": "direction=in", "agi_arg_2": f"member=PJSIP/{aext}", "agi_arg_3": "t0=1797000000", "agi_arg_4": "qstart=1797000001",
                    "agi_arg_5": "holdtime=1", "agi_arg_6": "end=1797000031"}, {})
    with dbm._Session() as db:
        assert db.get(LiveCall, "L2") is None


def test_monitor_is_audited_and_for_leads_only(server):
    _, aext = _user("agent")
    sup = login("supervisor")
    assert sup.post("/api/live/monitor", json={"ext": aext, "mode": "listen"}, headers=H).json() == {"dial": "*221" + aext}
    assert sup.post("/api/live/monitor", json={"ext": aext, "mode": "coach"}, headers=H).json() == {"dial": "*222" + aext}
    assert sup.post("/api/live/monitor", json={"ext": aext, "mode": "record"}, headers=H).status_code == 422
    assert login("manager").post("/api/live/monitor", json={"ext": aext, "mode": "join"}, headers=H).json() == {"dial": "*223" + aext}
    assert login("agent").post("/api/live/monitor", json={"ext": aext, "mode": "listen"}, headers=H).status_code == 403
    with dbm._Session() as db:
        assert db.scalar(select(AuditLog).where(AuditLog.action == "call_listen", AuditLog.target == aext).limit(1))


def test_supervisor_pauses_an_agent(server, monkeypatch):
    monkeypatch.setenv("CC_ARI_URL", "http://pbx.test:8088")
    aid, aext = _user("agent")
    sup = login("supervisor")
    with respx.mock(assert_all_called=False) as m:
        route = m.post("http://pbx.test:8088/ari/channels").mock(return_value=httpx.Response(200, json={}))
        assert sup.post(f"/api/live/agents/{aid}/pause", headers=H).json()["status"] == "break"
        assert sup.post(f"/api/live/agents/{aid}/resume", headers=H).json()["status"] == "available"
    assert [dict(c.request.url.params)["endpoint"] for c in route.calls] == [f"Local/pause-{aext}@cc-queue-control", f"Local/resume-{aext}@cc-queue-control"]


def test_phone_scripts_on_the_right_pages(server):
    assert "phone.js" in login("agent").get("/agent").text
    sup = login("supervisor").get("/supervisor").text
    assert "phone.js" in sup and "live.js" in sup
    assert "live.js" in login("manager").get("/supervisor").text
    assert "phone.js" not in login("admin").get("/admin").text
    assert TestClient(app).get("/static/jssip.min.js").status_code == 200
    assert TestClient(app).get("/static/../app/main.py").status_code == 404


def test_click_to_call_asks_the_browser_phone_to_answer(server, monkeypatch):
    import asyncio
    from app import telephony
    monkeypatch.setenv("CC_ARI_URL", "http://pbx.test:8088")
    with respx.mock(assert_all_called=False) as m:
        route = m.post("http://pbx.test:8088/ari/channels").mock(return_value=httpx.Response(200, json={"id": "x"}))
        asyncio.run(telephony.originate("1001", "+14155550188", "OUT-1"))
    import json
    body = json.loads(route.calls[0].request.content)
    assert body["variables"]["PJSIP_HEADER(add,X-CC-Auto)"] == "1"
