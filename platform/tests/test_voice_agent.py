"""AI voice agent: dialogue rules, verification, grounding, handover, call records, AudioSocket audio and the after-AI AGI step."""
import asyncio
import math
import os
import re
import struct
import uuid

os.environ.setdefault("CC_DATABASE_URL", "sqlite:///./test_cc.db")
os.environ["CC_DEMO_PASSWORD"] = "Test#Pass1"
os.environ["CC_ADAPTER_URL"] = "http://adapter.test"

import pytest  # noqa: E402
import respx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app import db as dbm  # noqa: E402
from app import voice_agent as va  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Call, Customer, TransferSnapshot, VoiceSession  # noqa: E402

H = {"X-Requested-With": "cc-web"}


@pytest.fixture(scope="module")
def server():
    with TestClient(app) as c:
        yield c


def _customer_with_transfer():
    with dbm._Session() as db:
        for c in db.scalars(select(Customer).where(Customer.date_of_birth.is_not(None))):
            if db.scalar(select(TransferSnapshot.ref).where(TransferSnapshot.customer_id == c.id).limit(1)):
                return c.id, c.date_of_birth


def _no_adapter():
    m = respx.mock(assert_all_called=False)
    m.route(host="adapter.test").respond(503)
    return m


def test_verification_then_status_then_goodbye(server):
    cid, dob = _customer_with_transfer()
    with _no_adapter(), dbm._Session() as db:
        s = va.create(db, "English", customer_id=cid, test=True)
        assert va.opening(db, s, live=False).startswith("Hello")
        r = va.turn(db, s, "Hi, where is my money? I sent it last week")
        assert r["say"] == va.LINES["ask_dob"] and not r["done"]
        r = va.turn(db, s, "the 1st of January 1901")
        assert r["say"] == va.LINES["dob_wrong"]
        r = va.turn(db, s, f"It's {dob.day} {dob.strftime('%B')} {dob.year}")
        assert r["say"].startswith(va.LINES["verified"]) and not r["done"] and s.state["verified"]
        assert any(msg in r["say"] for msg in va.SAY_STATUS.values()) or "no recent transfer" in r["say"].lower()
        if s.status == "active":
            r = va.turn(db, s, "great, thanks, bye")
            assert r["done"] and s.status == "ended" and s.outcome == "resolved"
        db.rollback()


def test_two_wrong_birth_dates_hand_over(server):
    cid, _ = _customer_with_transfer()
    with dbm._Session() as db:
        s = va.create(db, "English", customer_id=cid, test=True)
        va.opening(db, s, live=False)
        va.turn(db, s, "has my transfer arrived?")
        va.turn(db, s, "1 January 1901")
        r = va.turn(db, s, "2 January 1901")
        assert r["done"] and s.status == "handover" and "verified" in s.handover_reason
        db.rollback()


@pytest.mark.parametrize("said,queue,prio", [("Someone called pretending to be FastPay and I gave them the code", "FRAUD", 10),
                                              ("Can I speak to an agent please", "CS-English", 5),
                                              ("This is unacceptable, I want to complain", "CS-English", 5)])
def test_rules_that_always_hand_over(server, said, queue, prio):
    with dbm._Session() as db:
        s = va.create(db, "English", test=True)
        va.opening(db, s, live=False)
        r = va.turn(db, s, said)
        assert r["done"] and s.status == "handover" and s.queue == queue and s.priority == prio
        db.rollback()


def test_not_understood_twice(server):
    with dbm._Session() as db:
        s = va.create(db, "Amharic", test=True)
        va.opening(db, s, live=False)
        assert va.turn(db, s, "", 0.0)["say"] == va.LINES["repeat"]
        r = va.turn(db, s, "mmm", 0.2)
        assert r["done"] and s.status == "handover" and s.queue == "CS-Amharic"
        db.rollback()


def test_real_calls_never_use_the_test_stand_in(server):
    with dbm._Session() as db:
        why = va.readiness(db, "English", live=True)
        assert why  # speech not connected and the AI provider is the test stand-in
        s = va.create(db, "Tigrinya", call_id="1733.9", ivr_session_id=None)
        assert va.opening(db, s) is None and s.status == "handover" and s.outcome == "not_available"
        va.finish(db, s)
        db.commit()
        assert "Tigrinya" in s.handover_reason and s.queue == "CS-Tigrinya"
        assert db.scalar(select(Call).where(Call.external_id == "1733.9")) is None  # the AI never spoke: not an AI call in reports


def test_finished_ai_call_lands_in_review_queue(server):
    with dbm._Session() as db:
        s = va.create(db, "English", call_id="1733.10")
        s.state = {**s.state}
        va.opening(db, s, live=False)
        va.turn(db, s, "I want to speak to a person")
        va.finish(db, s)
        db.commit()
    sup = TestClient(app)
    sup.post("/login", data={"username": "supervisor", "password": "Test#Pass1"})
    d = sup.get("/api/supervisor/overview").json()
    with dbm._Session() as db:
        call = db.scalar(select(Call).where(Call.external_id == "1733.10"))
    assert call.handled_by == "ai_then_human" and not call.ai_reviewed and "caller: I want to speak to a person" in call.transcript
    assert d["to_review"] >= 1


def test_text_test_page_api(server):
    m = TestClient(app)
    m.post("/login", data={"username": "manager", "password": "Test#Pass1"})
    r = m.post("/api/ivr/agent-test/start", json={"language": "English"}, headers=H).json()
    assert r["say"].startswith("Hello") and r["live_ready"] is False and ("test stand-in" in r["live_note"] or "isn't ready" in r["live_note"])
    r2 = m.post(f"/api/ivr/agent-test/{r['id']}/say", json={"text": "I need an agent"}, headers=H).json()
    assert r2["status"] == "handover" and r2["transcript"][-1]["who"] == "agent"
    other = TestClient(app)
    other.post("/login", data={"username": "supervisor", "password": "Test#Pass1"})
    assert other.post(f"/api/ivr/agent-test/{r['id']}/say", json={"text": "hi"}, headers=H).status_code == 404  # someone else's test
    ag = TestClient(app)
    ag.post("/login", data={"username": "agent", "password": "Test#Pass1"})
    assert ag.post("/api/ivr/agent-test/start", json={"language": "English"}, headers=H).status_code == 403
    with dbm._Session() as db:
        assert db.get(VoiceSession, r["id"]).test and not db.scalar(select(Call).where(Call.external_id == r["id"]))  # tests stay out of reports


# ---------------- audio over AudioSocket ----------------
def _tone(frames: int, amp: int) -> bytes:
    n = frames * 160
    return b"".join(struct.pack("<h", int(amp * math.sin(2 * math.pi * 440 * i / 8000))) for i in range(n))


def test_audiosocket_conversation(server, monkeypatch):
    with dbm._Session() as db:
        s = va.create(db, "English", call_id="1733.20")
        sid = s.id
        db.commit()
    heard = []
    monkeypatch.setattr(va, "readiness", lambda db, lang, live=True: None)
    monkeypatch.setattr(va.speech, "tts", lambda db, text, lang: {"audio": va.wav_bytes(b"\x01\x00" * 800), "provider": "test"})

    def fake_stt(db, wav, lang):
        heard.append(len(va.pcm_of(wav)))
        return {"text": "I'd like to talk to a real person", "confidence": 0.93, "provider": "test", "status": "Success"}
    monkeypatch.setattr(va.speech, "stt", fake_stt)

    async def main():
        srv = await asyncio.start_server(lambda r, w: va.handle(r, w, pace=0), "127.0.0.1", 0)
        port = srv.sockets[0].getsockname()[1]
        async with srv:
            r, w = await asyncio.open_connection("127.0.0.1", port)
            w.write(bytes([va.KIND_UUID, 0, 16]) + uuid.UUID(sid).bytes)
            speech_pcm = _tone(25, 6000) + b"\x00" * va.FRAME * 50  # half a second of "speech", then a second of silence
            for i in range(0, len(speech_pcm), va.FRAME):
                chunk = speech_pcm[i:i + va.FRAME]
                w.write(bytes([va.KIND_AUDIO]) + struct.pack(">H", len(chunk)) + chunk)
            await w.drain()
            got_audio, kinds = 0, []
            while True:
                kind, data = await asyncio.wait_for(va._read_frame(r), 10)
                kinds.append(kind)
                if kind == va.KIND_AUDIO:
                    got_audio += len(data)
                if kind == va.KIND_HANGUP:
                    break
            w.close()
            return got_audio, kinds
    got_audio, kinds = asyncio.run(main())
    assert got_audio >= 2 * 1600 and kinds[-1] == va.KIND_HANGUP  # greeting + handover line were played, then the socket closed
    assert heard and heard[0] >= 20 * va.FRAME  # the utterance was cut at the silence, not before the speech
    with dbm._Session() as db:
        s = db.get(VoiceSession, sid)
        assert s.status == "handover" and s.ended_at
        assert db.scalar(select(Call).where(Call.external_id == "1733.20")).handled_by == "ai_then_human"


def test_after_ai_agi_step_routes_to_people(server):
    from app.fastagi import handle
    with dbm._Session() as db:
        s = va.create(db, "Amharic", call_id="1733.30")
        va.opening(db, s, live=False)
        va.turn(db, s, "agent")
        sid = s.id
        db.commit()

    async def fake(port):
        r, w = await asyncio.open_connection("127.0.0.1", port)
        env = {"agi_network": "yes", "agi_network_script": "fastpay-ai-after", "agi_uniqueid": "1733.30"}
        w.write(("".join(f"{k}: {v}\n" for k, v in env.items()) + "\n").encode())
        await w.drain()
        vars_ = {}
        while True:
            line = (await r.readline()).decode().strip()
            if not line:
                break
            if line.startswith("GET VARIABLE IVR_AI_UUID"):
                resp = f"200 result=1 ({sid})"
            elif line.startswith("SET VARIABLE"):
                m = re.match(r'SET VARIABLE (\S+) "(.*)"', line)
                vars_[m.group(1)] = m.group(2)
                resp = "200 result=1"
            else:
                resp = "200 result=0"
            w.write((resp + "\n").encode())
            await w.drain()
        return vars_

    async def main():
        srv = await asyncio.start_server(handle, "127.0.0.1", 0)
        async with srv:
            return await asyncio.wait_for(fake(srv.sockets[0].getsockname()[1]), 10)
    v = asyncio.run(main())
    assert v == {"AI_ROUTE": "human", "AI_QUEUE": "CS-Amharic", "AI_PRIORITY": "5"}
