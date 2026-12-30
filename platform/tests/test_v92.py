"""9.2: data requests (access with exclusions, correction, deletion, objection, four eyes, deadlines), legal holds and
retention, the record of processing, website and app chat, mood and reason, repeat complaints and trends."""
import json
import os
from datetime import datetime, timedelta

os.environ.setdefault("CC_DATABASE_URL", "sqlite:///./test_cc.db")
os.environ["CC_DEMO_PASSWORD"] = "Test#Pass1"
os.environ["CC_ADAPTER_URL"] = "http://adapter.test"
os.environ.setdefault("CC_TELEPHONY_TOKEN", "tel-token-for-tests-0123456789")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import delete, func, select  # noqa: E402

from app import channels, complaints, db as dbm, privacy, retention, settings_store  # noqa: E402
from app.main import app  # noqa: E402
from app.models import (Call, Case, CaseNote, ChannelMessage, Consent, Conversation, Customer, DataRequest, DoNotCall, LegalHold,  # noqa: E402
                        Notice, SmsMessage, SurveyInvite, User)

H = {"X-Requested-With": "cc-web"}
SITE = "https://www.fastpay.example"


@pytest.fixture(scope="module", autouse=True)
def started():
    with TestClient(app):
        pass
    yield
    with dbm.system_session() as db:
        for t in (DataRequest, LegalHold):
            db.execute(delete(t))
        ids = list(db.scalars(select(Conversation.id).where(Conversation.channel.in_(("webchat", "appchat")) | Conversation.contact_key.like("t92%"))))
        db.execute(delete(ChannelMessage).where(ChannelMessage.conversation_id.in_(ids)))
        db.execute(delete(Conversation).where(Conversation.id.in_(ids)))
        for k in ("privacy", "retention", "complaints", "channels", "surveys"):
            settings_store.put(db, k, settings_store.DEFAULTS[k], "test")
        db.commit()


def login(user):
    c = TestClient(app, raise_server_exceptions=False)
    r = c.post("/login", data={"username": user, "password": "Test#Pass1"}, headers=H, follow_redirects=False)
    assert r.status_code in (302, 303) and "error" not in r.headers.get("location", ""), r.headers.get("location")
    c.headers.update(H)
    return c


def a_customer(db, n=0):
    return list(db.scalars(select(Customer).where(Customer.merged_into.is_(None), Customer.tenant_id == settings_store.TENANT, Customer.full_name != "Erased customer")
                           .order_by(Customer.id).limit(n + 1)))[n]


# ------------------------------------------------------------------------------------------------ data requests
def test_access_request_four_eyes_and_exclusions():
    comp, adm, ag = login("compliance"), login("admin"), login("agent")
    with dbm.system_session() as db:
        cust = a_customer(db)
        cid = cust.id
        db.add(Case(id="CASE-T92AML", customer_id=cid, category="AML alerts", priority="P2", status="new", department="Compliance",
                    opened_at=datetime.utcnow(), due_at=datetime.utcnow() + timedelta(days=3), subject="secret"))
        db.add(Case(id="CASE-T92CS", customer_id=cid, category="Customer complaints", priority="P3", status="new", department="Customer Service",
                    opened_at=datetime.utcnow(), due_at=datetime.utcnow() + timedelta(days=3), subject="Late transfer"))
        db.commit()
    r = ag.post("/api/privacy/requests", json={"kind": "access", "customer_id": cid, "channel": "phone", "details": "Wants a copy of everything"})
    assert r.status_code == 200, r.text                                               # any staff member records it
    rid = r.json()["id"]
    assert r.json()["due_at"][:10] == (datetime.utcnow() + timedelta(days=30)).date().isoformat()
    assert ag.post(f"/api/privacy/requests/{rid}/verify", json={"how": "x"}).status_code == 403      # compliance handles it
    assert comp.post(f"/api/privacy/requests/{rid}/prepare").status_code == 422                       # identity first
    assert comp.post(f"/api/privacy/requests/{rid}/verify", json={"how": "ok"}).status_code == 422
    assert comp.post(f"/api/privacy/requests/{rid}/verify", json={"how": "Call-back to the registered number, date of birth"}).json()["status"] == "verified"
    d = comp.post(f"/api/privacy/requests/{rid}/prepare").json()
    assert d["status"] == "waiting_approval" and d["has_export"]
    assert comp.get(f"/api/privacy/requests/{rid}/copy").status_code == 409                          # not before approval
    assert "second person" in comp.post(f"/api/privacy/requests/{rid}/approve", json={}).json()["error"]
    assert adm.post(f"/api/privacy/requests/{rid}/approve", json={"outcome": "Copy sent by encrypted e-mail"}).json()["status"] == "completed"
    data = json.loads(comp.get(f"/api/privacy/requests/{rid}/copy").content)
    assert data["customer"]["id"] == cid and not any("risk" in k or "screen" in k for k in data["customer"])
    assert any(c["id"] == "CASE-T92CS" for c in data["cases"]) and not any(c["id"] == "CASE-T92AML" for c in data["cases"])   # no tipping-off
    assert "not_included" in data
    hist = comp.get(f"/api/privacy/requests/{rid}").json()["history"]
    assert any("left out" in h["what"] for h in hist)


def test_correction_objection_deletion_and_deadlines():
    comp, adm = login("compliance"), login("admin")
    with dbm.system_session() as db:
        cust = a_customer(db, 1)
        cid, old = cust.id, cust.full_name
    assert comp.post("/api/privacy/requests", json={"kind": "correction", "customer_id": cid, "corrections": {"kyc_status": "verified"}}).status_code == 422
    rid = comp.post("/api/privacy/requests", json={"kind": "correction", "customer_id": cid, "corrections": {"full_name": old + " Jr"}}).json()["id"]
    comp.post(f"/api/privacy/requests/{rid}/verify", json={"how": "In branch with ID card"})
    p = comp.post(f"/api/privacy/requests/{rid}/prepare").json()
    assert "->" in p["plan"]
    adm.post(f"/api/privacy/requests/{rid}/approve", json={})
    with dbm.system_session() as db:
        assert db.get(Customer, cid).full_name == old + " Jr"
        db.get(Customer, cid).full_name = old
        db.commit()
    # objection: marketing stops
    rid = comp.post("/api/privacy/requests", json={"kind": "objection", "customer_id": cid}).json()["id"]
    comp.post(f"/api/privacy/requests/{rid}/verify", json={"how": "Call-back to the registered number"})
    comp.post(f"/api/privacy/requests/{rid}/prepare")
    adm.post(f"/api/privacy/requests/{rid}/approve", json={})
    with dbm.system_session() as db:
        import re
        d = re.sub(r"\D", "", db.get(Customer, cid).phone)
        assert db.scalar(select(DoNotCall).where(DoNotCall.digits == d, DoNotCall.scope == "marketing"))
    # deletion with legal duties: partial, says what stays
    rid = comp.post("/api/privacy/requests", json={"kind": "deletion", "customer_id": cid}).json()["id"]
    comp.post(f"/api/privacy/requests/{rid}/verify", json={"how": "Call-back to the registered number"})
    plan = comp.post(f"/api/privacy/requests/{rid}/prepare").json()["plan"]
    assert "keep" in plan and "years" in plan
    adm.post(f"/api/privacy/requests/{rid}/approve", json={})
    with dbm.system_session() as db:
        assert db.get(Customer, cid).full_name == old                               # identity records kept (KYC)
    # deadline: extended once, refused with a reason
    rid = comp.post("/api/privacy/requests", json={"kind": "access", "requester": "Unknown caller"}).json()["id"]
    d0 = comp.get(f"/api/privacy/requests/{rid}").json()["due_at"]
    assert comp.post(f"/api/privacy/requests/{rid}/extend", json={"reason": "Records held in two systems"}).json()["due_at"] > d0
    assert comp.post(f"/api/privacy/requests/{rid}/extend", json={"reason": "Again and again"}).status_code == 422
    assert comp.post(f"/api/privacy/requests/{rid}/refuse", json={"reason": "Identity could not be confirmed after two attempts"}).json()["status"] == "refused"
    with dbm.system_session() as db:
        r = db.get(DataRequest, rid)
        r.status, r.due_at = "received", datetime.utcnow() - timedelta(days=1)
        db.commit()
        assert privacy.due_alerts(db) >= 1
        n = privacy.due_alerts(db)                         # once a day
        db.commit()
    assert comp.get("/api/privacy/requests").json()["overdue"] >= 1


def test_legal_holds_and_retention():
    comp = login("compliance")
    with dbm.system_session() as db:
        cust = a_customer(db, 2)
        old = datetime.utcnow() - timedelta(days=800)
        held_call = Call(started_at=old, language="English", queue="t92", intent="x", handled_by="human", customer_id=cust.id, transcript="held", summary="s")
        free_call = Call(started_at=old, language="English", queue="t92", intent="x", handled_by="human", transcript="free", summary="s")
        older = datetime.utcnow() - timedelta(days=1200)
        conv = Conversation(id="t92conv" + os.urandom(3).hex(), channel="whatsapp", contact_key="t92-1", status="closed", last_message_at=older, created_at=older)
        db.add_all([held_call, free_call, conv, SmsMessage(to_masked="+2519****11", purpose="t92", provider="off", status="off", created_at=old)])
        db.flush()
        db.add(ChannelMessage(id=os.urandom(8).hex(), conversation_id=conv.id, direction="in", body="old", status="received", attempts=0, created_at=old))
        db.commit()
        ids = (held_call.id, free_call.id, conv.id)
    assert comp.post("/api/privacy/holds", json={"scope": "customer", "ref": "NOPE", "reason": "Court order"}).status_code == 422
    h = comp.post("/api/privacy/holds", json={"scope": "customer", "ref": cust.id, "reason": "Court order 12/2026"}).json()["id"]
    assert comp.post("/api/privacy/holds", json={"scope": "customer", "ref": cust.id, "reason": "Court order 12/2026"}).status_code == 422
    with dbm.system_session() as db:
        out = retention.run(db)
        db.commit()
        assert db.get(Call, ids[0]).transcript == "held"                    # on hold: kept
        assert db.get(Call, ids[1]).transcript is None                      # past 365 days: gone
        assert db.get(Conversation, ids[2]) is None and out["conversations"] >= 1
        assert not db.scalar(select(SmsMessage).where(SmsMessage.purpose == "t92"))
    assert comp.post(f"/api/privacy/holds/{h}/release").status_code == 200
    with dbm.system_session() as db:
        retention.run(db)
        db.commit()
        assert db.get(Call, ids[0]).transcript is None
    assert comp.post("/api/privacy/retention", json={"value": {"closed_cases": 30}}).status_code == 422     # at least a year
    assert comp.post("/api/privacy/retention", json={"value": {"sms_log": 0}}).json()["value"]["sms_log"] == 0
    assert login("agent").post("/api/privacy/retention", json={"value": {"sms_log": 10}}).status_code == 403
    reg = comp.get("/api/privacy/register").json()["rows"]
    assert any(r["data"] == "Call recordings" for r in reg) and comp.get("/api/privacy/register.csv").text.startswith("Data,")


# ------------------------------------------------------------------------------------------------ website and app chat
def _chat_on(db):
    c = channels.cfg(db)
    v = channels.validate(db, {"webchat": {"enabled": True, "allowed_origins": [SITE]}, "appchat": {"enabled": True}})
    settings_store.put(db, "channels", v, "test")


def test_website_chat_round_trip():
    with dbm.system_session() as db:
        with pytest.raises(channels.Invalid):
            channels.validate(db, {"webchat": {"enabled": True, "allowed_origins": ["http://insecure.example"]}})
        _chat_on(db)
        db.commit()
    c = TestClient(app, raise_server_exceptions=False)
    assert "fcc_chat_key" in c.get("/chat/widget.js").text
    assert c.get("/api/public/chat/config", headers={"Origin": "https://evil.example"}).json()["enabled"] is False
    cf = c.get("/api/public/chat/config", headers={"Origin": SITE})
    assert cf.json()["enabled"] and cf.headers["access-control-allow-origin"] == SITE
    assert c.options("/api/public/chat/start", headers={"Origin": SITE, "Access-Control-Request-Method": "POST"}).status_code == 204
    assert c.post("/api/public/chat/start", json={"text": "hi"}, headers={"Origin": "https://evil.example"}).status_code == 403
    r = c.post("/api/public/chat/start", json={"name": "Abebe", "contact": "+251911000777", "text": "My transfer FP123 still not received!!"}, headers={"Origin": SITE})
    assert r.status_code == 200, r.text
    tok = r.json()["token"]
    hd = {"Origin": SITE, "X-Chat-Token": tok}
    assert c.post("/api/public/chat/messages", json={"text": "Hello?"}, headers=hd).status_code == 200
    assert c.get("/api/public/chat/messages", headers={"Origin": SITE, "X-Chat-Token": "wrong"}).status_code == 401
    with dbm.system_session() as db:
        conv = db.scalar(select(Conversation).where(Conversation.channel == "webchat").order_by(Conversation.created_at.desc()))
        assert conv.contact_name == "Abebe" and conv.customer_id is None          # an unverified number doesn't link a customer
        assert conv.intent == "transfer_status"
        cid = conv.id
    ag = login("agent")
    lst = ag.get("/api/inbox", params={"view": "all", "channel": "webchat"}).json()
    assert any(i["id"] == cid for i in lst["items"])
    with dbm.system_session() as db:
        conv = db.get(Conversation, cid)
        u = db.scalar(select(User).where(User.username == "agent"))
        m = channels.send(db, conv, u, "I'm checking FP123 for you now.")
        db.commit()
        assert m.status == "sent"
    msgs = c.get("/api/public/chat/messages", headers=hd).json()["messages"]
    assert [x["from"] for x in msgs][-1] == "fastpay" and "checking" in msgs[-1]["text"]
    after = msgs[0]["at"]
    assert len(c.get("/api/public/chat/messages", params={"after": after}, headers=hd).json()["messages"]) == len(msgs) - 1


def test_app_chat_with_key():
    m = login("manager")
    key = m.post("/api/quality/surveys/app-key").json()["key"]
    with dbm.system_session() as db:
        _chat_on(db)
        db.commit()
        cid = a_customer(db, 3).id
    c = TestClient(app, raise_server_exceptions=False)
    assert c.post("/api/public/app/chat/messages", json={"customer_id": cid, "text": "hi"}).status_code == 401
    r = c.post("/api/public/app/chat/messages", json={"customer_id": cid, "text": "How do I verify my ID?"}, headers={"X-App-Key": key})
    assert r.status_code == 200, r.text
    # 9.3: a customer the app signed in but FastCC doesn't know yet still gets through, flagged for an identity check
    r = c.post("/api/public/app/chat/messages", json={"customer_id": "APP-NEW-77", "text": "Hello from the app", "name": "Selam <b>T</b>"}, headers={"X-App-Key": key})
    assert r.status_code == 200, r.text
    with dbm.system_session() as db:
        conv = db.scalar(select(Conversation).where(Conversation.channel == "appchat", Conversation.contact_key == "app:APP-NEW-77"))
        assert conv.customer_id is None and "not in FastCC" in conv.contact_handle and conv.contact_name == "Selam bT/b"
        notes = list(db.scalars(select(ChannelMessage).where(ChannelMessage.conversation_id == conv.id, ChannelMessage.direction == "note")))
        assert len(notes) == 1 and "Check identity" in notes[0].body
    c.post("/api/public/app/chat/messages", json={"customer_id": "APP-NEW-77", "text": "Still there?"}, headers={"X-App-Key": key})
    with dbm.system_session() as db:
        assert db.scalar(select(func.count()).select_from(ChannelMessage).where(ChannelMessage.conversation_id == conv.id, ChannelMessage.direction == "note")) == 1
    seen = c.get("/api/public/app/chat/messages", params={"customer_id": "APP-NEW-77"}, headers={"X-App-Key": key}).json()["messages"]
    assert [x["text"] for x in seen] == ["Hello from the app", "Still there?"]          # the agents' note never reaches the app
    assert c.post("/api/public/app/chat/messages", json={"customer_id": "bad id!", "text": "x"}, headers={"X-App-Key": key}).status_code == 422
    with dbm.system_session() as db:
        conv = db.scalar(select(Conversation).where(Conversation.channel == "appchat", Conversation.contact_key == "app:" + cid))
        assert conv.customer_id == cid and conv.intent == "kyc"
    got = c.get("/api/public/app/chat/messages", params={"customer_id": cid}, headers={"X-App-Key": key}).json()["messages"]
    assert got and got[0]["from"] == "you"


# ------------------------------------------------------------------------------------------------ mood, reasons, complaints
def test_mood_and_reason_rules():
    assert complaints.mood("Hello, can you check my balance?") == "calm"
    assert complaints.mood("I'm still waiting, it's been days and nobody answers") == "upset"
    assert complaints.mood("This is a SCAM, you are THIEVES and I will report you to the national bank!!!") == "angry"
    assert complaints.intent("I want a refund, charged twice") == "refund"
    assert complaints.intent("how do I top up my wallet") == "wallet_topup"


def test_angry_alert_and_repeat_complainants():
    with dbm.system_session() as db:
        m = channels.receive(db, "telegram", "t92-angry", "You people are thieves and a scam, I will go to court")
        db.commit()
        conv = db.get(Conversation, m.conversation_id)
        assert conv.mood == "angry"
        assert db.scalar(select(Notice).where(Notice.ref == f"angry-{conv.id}"))
        channels.receive(db, "telegram", "t92-angry", "scam scam thieves")                 # no second alert
        db.commit()
        assert len(list(db.scalars(select(Notice).where(Notice.ref == f"angry-{conv.id}")))) == 1
        cust = a_customer(db, 4)
        for i in range(3):
            db.add(Case(id=f"CASE-T92R{i}", customer_id=cust.id, category="Customer complaints", priority="P3", status="new", department="Customer Service",
                        opened_at=datetime.utcnow() - timedelta(days=i), due_at=datetime.utcnow() + timedelta(days=3), subject=f"complaint {i}"))
        db.commit()
        rows = complaints.repeat_complainants(db)
        assert any(r["customer_id"] == cust.id and r["count"] >= 3 for r in rows)
        out = complaints.run(db)
        db.commit()
        assert out["cases_raised"] >= 3 and db.get(Case, "CASE-T92R0").priority == "P2"
        assert complaints.run(db)["cases_raised"] == 0                                    # already raised; told once a month
    r = login("supervisor").get("/api/complaints").json()
    assert any(x["customer_id"] == cust.id for x in r["repeat"]) and "Customer complaints" in r["trends"]["categories"]
    assert login("agent").get("/api/complaints").status_code == 403


def test_pages():
    assert login("compliance").get("/privacy").status_code == 200
    assert login("admin").get("/privacy").status_code == 200
    assert login("agent").get("/privacy").status_code == 403
