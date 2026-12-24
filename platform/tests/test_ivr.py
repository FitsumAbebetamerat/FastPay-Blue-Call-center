"""IVR: flow validation, engine paths, Fastpay lookups, publishing, runtime API, and FastAGI with a simulated Asterisk."""
import asyncio
import copy
import re

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import db as dbm
from app import ivr
from app.main import app
from app.models import Customer, IvrSession, TransferSnapshot

PW = "Test#Pass1"
H = {"X-Requested-With": "cc-web"}
AD = "http://adapter.test"


@pytest.fixture(scope="module")
def server():
    with TestClient(app) as c:
        yield c


def login(u):
    c = TestClient(app)
    r = c.post("/login", data={"username": u, "password": PW}, follow_redirects=False)
    assert "error" not in r.headers["location"]
    c.headers.update(H)
    return c


def known_customer():
    with dbm._Session() as db:
        c = db.get(Customer, "C-100300")
        t = db.scalar(select(TransferSnapshot).where(TransferSnapshot.customer_id == c.id).order_by(TransferSnapshot.created_at.desc()).limit(1))
        return c.phone, c.date_of_birth.strftime("%d%m%Y"), t.ref if t else None


# ---------------- validation ----------------
def test_default_flow_is_valid():
    v = ivr.validate(ivr.DEFAULT_FLOW)
    assert v["ok"], v["errors"]
    assert any("translation" in w for w in v["warnings"])


def test_validation_catches_mistakes():
    f = copy.deepcopy(ivr.DEFAULT_FLOW)
    f["nodes"]["main"]["options"]["1"] = {"next": "nowhere"}
    f["nodes"]["main"]["options"]["12"] = {"next": "main"}
    f["nodes"]["rates"]["action"] = "send_money"
    f["nodes"]["loop_a"] = {"type": "say", "prompt": "welcome", "next": "loop_b"}
    f["nodes"]["loop_b"] = {"type": "say", "prompt": "welcome", "next": "loop_a"}
    errs = " | ".join(ivr.validate(f)["errors"])
    assert "nowhere" in errs and "one key" in errs and "unknown action" in errs and "loops back" in errs


# ---------------- engine paths ----------------
def sim(c, caller="", hours=True):
    return c.post("/api/ivr/simulate/start", json={"caller": caller, "business_hours": hours}).json()


def press(c, sid, digits="", timeout=False, free=1):
    return c.post(f"/api/ivr/simulate/{sid}/input", json={"digits": digits, "timeout": timeout, "agents_free": free}).json()


def test_language_choice_and_missing_translation_flag(server):
    c = login("supervisor")
    s = sim(c)
    assert s["action"] == "collect" and s["say"][-1]["prompt"] == "choose_language"
    r = press(c, s["session"], "2")                          # 8.4.7: Amharic prompts ship (draft translation)
    assert r["language"] == "Amharic" and r["node"] == "main"
    assert not any(x["missing_translation"] for x in r["say"]) and r["say"][-1]["audio"] == "fastpay/am/main_menu"
    s = sim(c)
    r = press(c, s["session"], "4")                          # Tigrinya: not translated yet, English is played and flagged
    assert r["language"] == "Tigrinya" and all(x["missing_translation"] for x in r["say"]) and r["say"][-1]["audio"] == "fastpay/en/main_menu"


def test_verified_caller_hears_latest_status_from_fastpay(server):
    phone, dob, ref = known_customer()
    c = login("supervisor")
    with respx.mock() as m:
        route = m.get(f"{AD}/v1/transactions/{ref}").respond(200, json={"customerFacingStatus": "under_review"})
        s = sim(c, phone)
        assert s["customer_id"] == "C-100300"
        press(c, s["session"], "1")
        r = press(c, s["session"], "1")
        assert r["node"] == "verify" and r["collect"]["max"] == 8 and r["collect"].get("mask")
        r = press(c, s["session"], dob)
        keys = [x.get("prompt") for x in r["say"]]
        assert "status_under_review" in keys and r["node"] == "after_status"
        assert route.called and route.calls[0].request.headers["X-User-Scopes"] == "transactions:read rates:read"
        assert "********" in str(r["path"]) and dob not in str(r["path"])  # date of birth never logged


def test_wrong_dob_falls_back_to_reference_entry(server):
    phone, _, _ = known_customer()
    c = login("supervisor")
    s = sim(c, phone)
    press(c, s["session"], "1")
    press(c, s["session"], "1")
    r = press(c, s["session"], "01011900")
    assert r["node"] == "verify" and r["say"][0]["prompt"] == "verify_failed"
    r = press(c, s["session"], "02021900")
    assert r["node"] == "ref_entry"


def test_reference_lookup_uses_prefix(server):
    adm = login("admin")
    adm.post("/api/settings/ivr", json={"value": {"reference_prefix": "FPA"}})
    try:
        c = login("supervisor")
        with respx.mock() as m:
            route = m.get(f"{AD}/v1/transactions/FPA2600000001").respond(200, json={"customerFacingStatus": "paid"})
            s = sim(c, "+15550009999")
            press(c, s["session"], "1")
            r = press(c, s["session"], "1")
            assert r["node"] == "ref_entry"
            assert press(c, s["session"], "123")["node"] == "ref_entry"  # too short: try again
            r = press(c, s["session"], "2600000001")
            assert route.called and "status_paid" in [x.get("prompt") for x in r["say"]]
            m.get(f"{AD}/v1/transactions/FPA2600000002").respond(404, json={"code": "NOT_FOUND"})
            s = sim(c)
            press(c, s["session"], "1")
            press(c, s["session"], "1")
            r = press(c, s["session"], "2600000002")
            assert "status_not_found" in [x.get("prompt") for x in r["say"]]
    finally:
        adm.post("/api/settings/ivr", json={"value": {"reference_prefix": ""}})


def test_rates_spoken_with_numbers(server):
    c = login("supervisor")
    with respx.mock() as m:
        m.get(url__regex=rf"{AD}/v1/quotes.*").respond(200, json={"rates": [{"payoutChannel": "BANK", "providerCode": None, "exchangeRate": 182},
                                                                            {"payoutChannel": "MOBILE_MONEY", "providerCode": "TELEBIRR", "exchangeRate": 181.25}]})
        s = sim(c)
        press(c, s["session"], "1")
        r = press(c, s["session"], "2")
        nums = [x["number"] for x in r["say"] if "number" in x]
        assert nums == [182.0, 181.25] and r["node"] == "after_info"
        r = press(c, s["session"], "9")
        assert r["action"] == "hangup"
    with dbm._Session() as db:
        assert db.get(IvrSession, s["session"]).outcome == "self_served"


def test_adapter_down_sends_caller_to_a_person(server):
    c = login("supervisor")
    with respx.mock() as m:
        m.get(url__regex=rf"{AD}/v1/quotes.*").mock(side_effect=httpx.ConnectError("down"))
        s = sim(c)
        press(c, s["session"], "1")
        r = press(c, s["session"], "2")
        assert r["action"] == "transfer" and "rates_unavailable" in [x.get("prompt") for x in r["say"]]
        assert r["transfer"]["intent"] == "Fees & exchange rate"


def test_fraud_goes_to_people_or_priority_callback(server):
    c = login("supervisor")
    s = sim(c)
    press(c, s["session"], "1")
    r = press(c, s["session"], "4", free=2)
    assert r["action"] == "transfer" and r["transfer"]["intent"] == "Report fraud" and r["transfer"]["priority"] == 10 and r["transfer"]["route"] == "human"
    s = sim(c)
    press(c, s["session"], "1")
    assert press(c, s["session"], "4", free=0)["transfer"]["route"] == "ai_then_callback"


def test_after_hours_message_and_invalid_keys(server):
    c = login("supervisor")
    s = sim(c, hours=False)
    r = press(c, s["session"], "1")
    assert r["say"][-2]["prompt"] == "after_hours"
    for _ in range(2):
        r = press(c, s["session"], "8")
        assert r["node"] == "main" and r["say"][0]["prompt"] == "invalid_option"
    r = press(c, s["session"], "", timeout=True)
    assert r["action"] == "transfer"  # after 3 failed tries the caller reaches a person


# ---------------- publishing ----------------
def test_publish_needs_second_person_and_valid_flow(server):
    adm, mgr = login("admin"), login("manager")
    flow = adm.get("/api/ivr/flow").json()["published"]["definition"]
    flow["prompts"]["welcome"]["Amharic"] = "Sample Amharic welcome (to be recorded)"
    bad = copy.deepcopy(flow)
    bad["nodes"]["main"]["options"]["7"] = {"next": "ghost"}
    d = adm.post("/api/ivr/flow/draft", json={"definition": bad, "note": "broken"}).json()
    assert not d["validation"]["ok"]
    assert mgr.post(f"/api/ivr/flow/{d['id']}/publish").status_code == 422
    d = adm.post("/api/ivr/flow/draft", json={"definition": flow, "note": "Amharic welcome"}).json()
    assert d["validation"]["ok"]
    assert adm.post(f"/api/ivr/flow/{d['id']}/publish").status_code == 403
    p = mgr.post(f"/api/ivr/flow/{d['id']}/publish").json()
    assert p["status"] == "published" and p["published_by"] == "manager"
    s = sim(login("supervisor"))
    r = press(login("supervisor"), s["session"], "2")
    assert r["say"][0]["text"].startswith("Sample Amharic welcome") and not r["say"][0]["missing_translation"]
    assert login("agent").get("/api/ivr/flow").status_code == 403


def test_prompt_sheet(server):
    csv = login("manager").get("/api/ivr/prompts.csv").text
    assert "key,language,file,status" in csv and "fastpay/am/main_menu.wav" in csv and "needs translation" in csv


# ---------------- runtime API for the phone system ----------------
def test_runtime_api_needs_token_and_records_abandon(server, monkeypatch):
    monkeypatch.setenv("CC_TELEPHONY_TOKEN", "tel-secret")
    c = TestClient(app)
    assert c.post("/api/ivr/start", json={"call_id": "x"}).status_code == 401
    T = {"X-Telephony-Token": "tel-secret"}
    s = c.post("/api/ivr/start", json={"call_id": "ast-99.1", "caller": "+15550001234"}, headers=T).json()
    r = c.post(f"/api/ivr/{s['session']}/input", json={"digits": "1"}, headers=T).json()
    assert r["action"] in ("collect", "transfer")
    c.post(f"/api/ivr/{s['session']}/hangup", headers=T)
    with dbm._Session() as db:
        assert db.get(IvrSession, s["session"]).outcome == "abandoned"
    assert c.post(f"/api/ivr/{s['session']}/input", json={"digits": "1"}, headers=T).status_code == 409


def test_ivr_reports(server):
    m = login("manager")
    perf = m.get("/api/reports/ivr_performance").json()
    assert perf["rows"] and perf["summary"]["Calls in IVR"] > 0
    usage = m.get("/api/reports/ivr_menu_usage").json()
    assert any(r["menu"] == "main" and r["key"] == "1" for r in usage["rows"])


# ---------------- FastAGI with a simulated Asterisk ----------------
async def fake_asterisk(port: int, keys: list[str], barge: str | None = None, free: int = 2):
    """Plays the Asterisk side of the AGI protocol and records the commands it receives."""
    r, w = await asyncio.open_connection("127.0.0.1", port)
    env = {"agi_network": "yes", "agi_request": "agi://ivr/fastpay", "agi_channel": "PJSIP/trunk-0001", "agi_uniqueid": "1733040000.42", "agi_callerid": "+15550007777"}
    w.write(("".join(f"{k}: {v}\n" for k, v in env.items()) + "\n").encode())
    await w.drain()
    cmds, vars_ = [], {}
    first_stream = True
    while True:
        line = (await r.readline()).decode().strip()
        if not line:
            break
        cmds.append(line)
        if line.startswith("STREAM FILE"):
            if barge and first_stream:
                resp, barge = f"200 result={ord(barge)} endpos=8000", None
            else:
                resp = "200 result=0 endpos=16000"
            first_stream = False
        elif line.startswith("GET DATA"):
            resp = f"200 result={keys.pop(0)}" if keys else "200 result= (timeout)"
        elif line.startswith("GET FULL VARIABLE"):
            resp = f"200 result=1 ({free})"
        elif line.startswith("SET VARIABLE"):
            m = re.match(r'SET VARIABLE (\S+) "(.*)"', line)
            vars_[m.group(1)] = m.group(2)
            resp = "200 result=1"
        elif line.startswith("HANGUP"):
            resp = "200 result=1"
        else:
            resp = "200 result=0"
        w.write((resp + "\n").encode())
        await w.drain()
    w.close()
    return cmds, vars_


def run_agi(keys, barge=None, free=2):
    from app.fastagi import handle

    async def main():
        srv = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = srv.sockets[0].getsockname()[1]
        async with srv:
            return await asyncio.wait_for(fake_asterisk(port, keys, barge, free), 20)
    return asyncio.run(main())


def test_fastagi_fraud_call_sets_routing_variables(server):
    cmds, v = run_agi(["2", "4"], free=2)
    assert cmds[0] == "GET VARIABLE CC_TENANT" and cmds[1] == "ANSWER" and any(c.startswith("STREAM FILE fastpay/en/choose_language") for c in cmds)
    assert any(c.startswith("GET FULL VARIABLE ${QUEUE_MEMBER(CS-Amharic,free)}") for c in cmds)
    assert v["IVR_INTENT"] == "Report fraud" and v["IVR_LANG"] == "Amharic" and v["IVR_QUEUE"] == "CS-Amharic" and v["IVR_ROUTE"] == "human" and v["IVR_PRIORITY"] == "10"
    with dbm._Session() as db:
        s = db.scalar(select(IvrSession).where(IvrSession.call_external_id == "1733040000.42").order_by(IvrSession.started_at.desc()))
        assert s.outcome == "to_agent" and not s.test


def test_fastagi_barge_in_and_rates_hangup(server):
    with respx.mock() as m:
        m.get(url__regex=rf"{AD}/v1/quotes.*").respond(200, json={"rates": [{"payoutChannel": "BANK", "providerCode": None, "exchangeRate": 182}]})
        cmds, v = run_agi(["2", "9"], barge="1")  # presses 1 during the language prompt
    assert "SAY NUMBER 182" in " ".join(cmds) and cmds[-1] == "HANGUP" and not v


def test_fastagi_caller_hangs_up(server):
    from app.fastagi import handle

    async def main():
        srv = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = srv.sockets[0].getsockname()[1]
        async with srv:
            r, w = await asyncio.open_connection("127.0.0.1", port)
            w.write(b"agi_uniqueid: hang.1\nagi_callerid: +15550003333\n\n")
            await w.drain()
            await r.readline()          # GET VARIABLE CC_TENANT (8.4.7)
            w.write(b"200 result=0\n")
            await w.drain()
            await r.readline()          # ANSWER
            w.write(b"200 result=0\n")
            await w.drain()
            await r.readline()          # first STREAM FILE
            w.write(b"200 result=-1\n")  # caller hung up
            await w.drain()
            await asyncio.sleep(0.5)
            w.close()
    asyncio.run(main())
    with dbm._Session() as db:
        s = db.scalar(select(IvrSession).where(IvrSession.call_external_id == "hang.1"))
        assert s.outcome == "abandoned"
