"""FastPay Blue (Asterisk) integration on the platform side: the hang-up report, queue pause from the agent desktop,
and the IVR surviving a missing prompt recording. The same flows were also run against a real Asterisk 24.0.0
(see infra/asterisk/README.md, "What was tested")."""
import asyncio
import os
import re

os.environ.setdefault("CC_DATABASE_URL", "sqlite:///./test_cc.db")
os.environ["CC_DEMO_PASSWORD"] = "Test#Pass1"
os.environ["CC_ADAPTER_URL"] = "http://adapter.test"

import httpx  # noqa: E402
import pytest  # noqa: E402
import respx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app import db as dbm  # noqa: E402
from app import telephony  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Call, User  # noqa: E402

H = {"X-Requested-With": "cc-web"}


@pytest.fixture(scope="module")
def server():
    with TestClient(app) as c:
        yield c


def _agent():
    with dbm._Session() as db:
        u = db.scalar(select(User).where(User.username == "agent"))
        return u.id, telephony.extension_of(db, u)


def _call(uid):
    with dbm._Session() as db:
        return db.scalar(select(Call).where(Call.external_id == uid))


def _report(facts):
    with dbm._Session() as db:
        telephony.ingest_pbx_hangup(db, facts)
        db.commit()


def test_inbound_call_answered_by_agent(server):
    uid, ext = _agent()
    _report({"uniqueid": "1797.101", "direction": "in", "caller": "+12025550147", "queue": "CS-Amharic", "member": f"PJSIP/{ext}",
             "t0": "1797000000", "qstart": "1797000020", "holdtime": "4", "end": "1797000124", "lang": "am", "intent": "Agent request"})
    c = _call("1797.101")
    assert (c.direction, c.handled_by, c.agent_id, c.wait_s, c.handle_s) == ("inbound", "human", uid, 4, 100)
    assert (c.queue, c.language, c.intent) == ("CS-Amharic", "Amharic", "Agent request")


def test_ai_then_person_and_ai_only_calls(server):
    uid, ext = _agent()
    _report({"uniqueid": "1797.102", "direction": "in", "member": f"PJSIP/{ext}", "ai_used": "1", "t0": "1797000000",
             "qstart": "1797000060", "holdtime": "10", "end": "1797000130"})
    c = _call("1797.102")
    assert (c.handled_by, c.agent_id, c.handle_s) == ("ai_then_human", uid, 60)
    # AI-only call: the voice agent's own record stays as it was
    with dbm._Session() as db:
        telephony.ingest_call_event(db, {"external_id": "1797.103", "handled_by": "ai", "intent": "Transaction status", "handle_s": 95})
        db.commit()
    _report({"uniqueid": "1797.103", "direction": "in", "ai_used": "1", "t0": "1797000000", "end": "1797000100"})
    c = _call("1797.103")
    assert (c.handled_by, c.intent, c.handle_s) == ("ai", "Transaction status", 95)


def test_abandoned_in_queue(server):
    _report({"uniqueid": "1797.104", "direction": "in", "queue": "CS-English", "t0": "1797000000", "qstart": "1797000030", "end": "1797000090"})
    c = _call("1797.104")
    assert (c.handled_by, c.agent_id, c.wait_s, c.disposition) == ("abandoned", None, 60, "abandoned")


def test_outbound_click_to_call(server):
    uid, ext = _agent()
    _report({"uniqueid": "OUT-1797-1", "direction": "out", "agent_ext": ext, "t0": "1797000000", "end": "1797000045", "answered": "40"})
    c = _call("OUT-1797-1")
    assert (c.direction, c.handled_by, c.agent_id, c.handle_s, c.queue, c.disposition) == ("outbound", "human", uid, 40, "Outbound", "answered")
    _report({"uniqueid": "OUT-1797-2", "direction": "out", "agent_ext": ext, "t0": "1797000000", "end": "1797000030", "answered": ""})
    assert _call("OUT-1797-2").disposition == "no_answer"


def test_report_ignores_unknown_extensions_and_empty_ids(server):
    _report({"uniqueid": "", "direction": "in"})
    _report({"uniqueid": "1797.105", "direction": "in", "member": "PJSIP/9999", "t0": "1797000000", "qstart": "1797000001", "end": "1797000010"})
    c = _call("1797.105")
    assert c.agent_id is None and c.handled_by == "abandoned"


def _fake_asterisk(env, answers):
    """Connect to the FastAGI server like Asterisk does; `answers` maps a command prefix to the reply. Returns the commands sent."""
    from app.fastagi import handle
    sent = []

    async def fake(port):
        r, w = await asyncio.open_connection("127.0.0.1", port)
        w.write(("".join(f"{k}: {v}\n" for k, v in env.items()) + "\n").encode())
        await w.drain()
        while True:
            line = (await r.readline()).decode().strip()
            if not line:
                break
            sent.append(line)
            resp = next((v for k, v in answers.items() if line.startswith(k)), "200 result=0")
            w.write((resp + "\n").encode())
            await w.drain()

    async def main():
        srv = await asyncio.start_server(handle, "127.0.0.1", 0)
        async with srv:
            await asyncio.wait_for(fake(srv.sockets[0].getsockname()[1]), 15)
    asyncio.run(main())
    return sent


def test_call_end_report_over_fastagi(server):
    uid, ext = _agent()
    args = [f"direction=in", "caller=+12025550199", "queue=CS-English", f"member=PJSIP/{ext}", "agent_ext=", "t0=1797000000",
            "qstart=1797000010", "holdtime=2", "end=1797000050", "answered=", "ai_used=", "ivr_session=", "lang=en", "intent=Agent request"]
    env = {"agi_network": "yes", "agi_network_script": "fastpay-call-end", "agi_uniqueid": "1797.106",
           **{f"agi_arg_{i}": a for i, a in enumerate(args, 1)}}
    _fake_asterisk(env, {})
    c = _call("1797.106")
    assert (c.handled_by, c.agent_id, c.wait_s, c.handle_s, c.language) == ("human", uid, 2, 38, "English")


def test_missing_prompt_recording_does_not_drop_the_caller(server):
    """Real Asterisk answers STREAM FILE with result=-1 when the recording doesn't exist. The IVR must carry on."""
    env = {"agi_network": "yes", "agi_network_script": "fastpay", "agi_uniqueid": "1797.107", "agi_callerid": "+12025550111"}
    sent = _fake_asterisk(env, {"STREAM FILE": "200 result=-1 endpos=0", "CHANNEL STATUS": "200 result=6",
                                "GET DATA": "200 result=0 (timeout)", "GET FULL VARIABLE": "200 result=1 (1)"})
    assert any(s.startswith("GET DATA") for s in sent), "the IVR stopped at the first missing recording"
    assert any(s.startswith('SET VARIABLE IVR_ROUTE') for s in sent), "the caller was never routed"


def test_hangup_during_prompt_still_ends_the_session(server):
    env = {"agi_network": "yes", "agi_network_script": "fastpay", "agi_uniqueid": "1797.108", "agi_callerid": "+12025550112"}
    sent = _fake_asterisk(env, {"STREAM FILE": "200 result=-1 endpos=0", "CHANNEL STATUS": "HANGUP"})
    assert not any(s.startswith("GET DATA") for s in sent)


def test_agent_status_pauses_the_phone_in_asterisk(server, monkeypatch):
    monkeypatch.setenv("CC_ARI_URL", "http://pbx.test:8088")
    monkeypatch.setenv("CC_ARI_USER", "cc")
    monkeypatch.setenv("CC_ARI_PASSWORD", "x")
    _, ext = _agent()
    server.post("/login", data={"username": "agent", "password": "Test#Pass1"}, headers=H)
    with respx.mock(assert_all_called=False) as m:
        route = m.post("http://pbx.test:8088/ari/channels").mock(return_value=httpx.Response(200, json={"id": "x"}))
        assert server.post("/api/agent/status", json={"status": "break"}, headers=H).status_code == 200
        assert server.post("/api/agent/status", json={"status": "available"}, headers=H).status_code == 200
    eps = [dict(c.request.url.params)["endpoint"] for c in route.calls]
    assert eps == [f"Local/pause-{ext}@cc-queue-control", f"Local/resume-{ext}@cc-queue-control"]


def test_dialplan_names_avoid_pattern_letters():
    """In Asterisk patterns N, X and Z are wildcards (any case): 'unpause' would never match. Guard the names we use."""
    path = os.path.join(os.path.dirname(__file__), "..", "..", "infra", "asterisk", "extensions.conf")
    text = open(path).read()
    for name in re.findall(r"^exten => _([a-z]+)-", text, re.M):
        assert not re.search(r"[nxz]", name), f"pattern word '{name}' contains a wildcard letter"
    assert "'resume' if available else 'pause'" in open(os.path.join(os.path.dirname(__file__), "..", "app", "telephony.py")).read()
