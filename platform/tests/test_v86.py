"""8.6: staff planning (Erlang C forecast, schedules, automatic planning, adherence), outbound campaigns (do-not-call,
consent, calling hours, frequency, outcomes), the AI agent on messaging channels with its safety limits, agent assist."""
import os
from datetime import date, datetime, timedelta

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
    from app.models import Setting
    with dbm._Session() as db:                     # leave the defaults for the modules that follow
        db.execute(delete(Setting).where(Setting.key.in_(("ai_safety", "wfm", "campaigns"))))
        db.commit()


def login(user):
    c = TestClient(app)
    r = c.post("/login", data={"username": user, "password": "Test#Pass1"}, headers=H, follow_redirects=False)
    assert r.status_code in (302, 303), r.text
    c.headers.update(H)
    return c


# ------------------------------------------------------------------ staff planning
def test_erlang_c():
    from app import wfm
    assert wfm.erlang_c(1, 0.5) == pytest.approx(0.5)              # one agent: the chance to wait is the load
    n, sl, occ = wfm.agents_needed(100, 180, 15, 0.8, 20, 0.85)      # 20 erlangs
    assert 22 <= n <= 27 and sl >= 0.8 and occ <= 0.85
    assert wfm.agents_needed(0, 180, 15, 0.8, 20, 0.85)[0] == 0
    assert wfm.service_level(n - 1, 20, 180, 20) < 0.8 or 20 / (n - 1) > 0.85


def test_forecast_schedule_and_adherence():
    m = login("manager")
    day = date.today().isoformat()
    f = m.get(f"/api/wfm/forecast?day={day}").json()
    assert len(f["intervals"]) == 96 and f["intervals"][0]["time"] == "00:00"
    assert all(r["staff"] >= r["agents"] for r in f["intervals"])
    w = m.get(f"/api/wfm/week?start={day}").json()
    assert len(w["days"]) == 7 and len(w["templates"]) >= 4
    t = w["templates"][1]
    person = w["people"][0]["id"]
    s = m.post("/api/wfm/shifts", json={"user_id": person, "day": day, "template_id": t["id"]}).json()
    assert s["start"] == t["start"] and len(s["breaks"]) == len(t["breaks"])
    own = m.post("/api/wfm/shifts", json={"user_id": person, "day": (date.today() + timedelta(days=1)).isoformat(), "start": "22:00", "end": "06:00"}).json()
    assert own["hours"] == 8
    assert m.post("/api/wfm/shifts", json={"user_id": person, "day": day, "start": "25:00", "end": "06:00"}).status_code == 422
    assert m.post("/api/wfm/plan-breaks", json={"day": day}).status_code == 200
    filled = m.post("/api/wfm/fill-week", json={"start": day}).json()
    assert filled["added"] >= 0
    cov = m.get(f"/api/wfm/coverage?day={day}").json()
    assert len(cov["intervals"]) == 96 and any(r["scheduled"] for r in cov["intervals"])
    a = m.get(f"/api/wfm/adherence?day={day}").json()
    assert any(p["user_id"] == person for p in a["people"])
    assert "people" in m.get("/api/wfm/live").json()
    assert login("agent").get("/api/wfm/me").json()["shifts"] is not None
    assert login("agent").get("/api/wfm/forecast").status_code == 403


def test_shift_types_and_settings_validation():
    m = login("manager")
    assert m.post("/api/wfm/templates", json={"value": {"name": "Too long", "start": "08:00", "minutes": 900}}).status_code == 422
    assert m.post("/api/wfm/templates", json={"value": {"name": "Bad break", "start": "08:00", "minutes": 480, "breaks": [{"after": 470, "minutes": 30, "kind": "lunch"}]}}).status_code == 422
    t = m.post("/api/wfm/templates", json={"value": {"name": "Split 07:30", "start": "07:30", "minutes": 480, "breaks": [{"after": 240, "minutes": 30, "kind": "lunch"}]}}).json()
    assert t["end"] == "15:30"
    assert m.post("/api/wfm/settings", json={"value": {"shrinkage_pct": 95}}).status_code == 422
    assert m.post("/api/wfm/settings", json={"value": {"shrinkage_pct": 25}}).json()["shrinkage_pct"] == 25


# ------------------------------------------------------------------ campaigns
def _campaign(m, purpose="collections", **settings):
    base = {"hours": ["07:00", "21:00"], "days": [0, 1, 2, 3, 4, 5, 6]}
    r = m.post("/api/campaigns", json={"value": {"name": f"Test {purpose}", "purpose": purpose, "mode": "preview", "settings": {**base, **settings}}})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _import(m, cid, csv_text):
    r = m.post(f"/api/campaigns/{cid}/contacts/import", files={"file": ("list.csv", csv_text.encode(), "text/csv")})
    assert r.status_code == 200, r.text
    return r.json()


@pytest.fixture
def any_hour(monkeypatch):
    """Campaign calls only in calling hours: tests mustn't depend on the time they run (hours are tested on their own)."""
    from app import campaigns
    monkeypatch.setattr(campaigns, "next_window", lambda db, camp, c, now: None)


def test_campaign_checks_and_outcomes(any_hour):
    m, a = login("manager"), login("agent")
    assert m.post("/api/campaigns", json={"value": {"name": "x", "purpose": "collections", "settings": {"hours": ["05:00", "23:00"]}}}).status_code == 422
    cid = _campaign(m, "collections", max_attempts=2, retry_minutes=30)
    out = _import(m, cid, "phone,name,amount_due,currency\n+251911000101,Kebede A,120.50,USD\n+251911000102,Hanna B,80,USD\n+251911000103,Selam C,50,USD\nnot-a-number,Bad,1,USD\n+251911000101,Dup,1,USD\n")
    assert out == {"added": 3, "duplicates": 1, "invalid": 1}
    assert a.post("/api/dnc", json={"number": "+251911000102", "scope": "collections", "reason": "asked"}).status_code == 200
    assert m.post(f"/api/campaigns/{cid}/status", json={"status": "running"}).status_code == 200
    seen = []
    for _ in range(3):
        c = a.post("/api/campaigns/next", json={}).json()["contact"]
        if not c:
            break
        seen.append(c["phone"])
        assert "{" not in c["script"] and "120.50" in (c["script"] + str(c["data"])) or c["phone"] != "+251911000101"
        if c["phone"] == "+251911000101":
            assert a.post(f"/api/campaigns/contacts/{c['id']}/outcome", json={"outcome": "promise_to_pay", "promise": {"amount": -1, "date": "2020-01-01"}}).status_code == 422
            d = (date.today() + timedelta(days=7)).isoformat()
            assert a.post(f"/api/campaigns/contacts/{c['id']}/outcome", json={"outcome": "promise_to_pay", "promise": {"amount": 120.5, "date": d}}).json()["status"] == "done"
        else:
            r = a.post(f"/api/campaigns/contacts/{c['id']}/outcome", json={"outcome": "no_answer"}).json()
            assert r["status"] == "pending" and r["next_at"]
    assert "+251911000102" not in seen                     # on the do-not-call list for collections
    rows = m.get(f"/api/campaigns/{cid}/contacts?status=skipped").json()["rows"]
    assert any("do-not-call" in (r["reason"] or "") for r in rows)
    st = m.get(f"/api/campaigns/{cid}/contacts").json()["campaign"]["stats"]
    assert st["promised"] == 120.5 and st["promises"] == 1
    assert m.get(f"/api/campaigns/{cid}/export.csv").content.startswith("\ufeff".encode())


def test_marketing_needs_consent_and_dnc_blocks_manual_calls(any_hour):
    m, a = login("manager"), login("agent")
    cid = _campaign(m, "marketing", require_consent=False)
    assert m.get("/api/campaigns").json()["campaigns"][0]["settings"]["require_consent"] is True or \
        next(c for c in m.get("/api/campaigns").json()["campaigns"] if c["id"] == cid)["settings"]["require_consent"] is True
    _import(m, cid, "phone,name\n+12025550201,Yes Consent\n+12025550202,No Consent\n")
    a.post("/api/consents", json={"number": "+12025550201", "purpose": "marketing", "status": "granted", "source": "app sign-up"})
    assert login("supervisor").post(f"/api/campaigns/{cid}/status", json={"status": "running"}).status_code == 403   # a manager starts marketing
    m.post(f"/api/campaigns/{cid}/status", json={"status": "running"})
    got = []
    while True:
        c = a.post("/api/campaigns/next", json={"campaign_id": cid}).json()["contact"]
        if not c:
            break
        got.append(c["phone"])
        a.post(f"/api/campaigns/contacts/{c['id']}/outcome", json={"outcome": "do_not_call" if c["phone"].endswith("201") else "reached"})
    assert got == ["+12025550201"]
    m.post(f"/api/campaigns/{cid}/status", json={"status": "finished"})
    from app.dialing_policy import decide
    with dbm._Session() as db:
        r = decide(db, "1001", "+12025550201")
        assert r["CC_OUT_OK"] == "0" and "do-not-call" in r["CC_OUT_REASON"]
        db.rollback()


def test_calling_hours_in_the_customers_time_zone():
    from app import campaigns as K
    from app.models import Campaign, CampaignContact
    with dbm._Session() as db:
        camp = Campaign(name="h", purpose="service", settings={**K.defaults("service", db), "hours": ["09:00", "17:00"], "days": [0, 1, 2, 3, 4, 5, 6]})
        db.add(camp)
        db.flush()
        c = CampaignContact(campaign_id=camp.id, phone="+12025550123")         # Washington
        db.add(c)
        db.flush()
        night = datetime(2027, 1, 6, 3, 0)          # 22:00 the evening before in New York
        ok, why, when = K.eligible(db, camp, c, night)
        assert ok == "later" and "hours" in why and when == datetime(2027, 1, 6, 14, 0)
        assert K.eligible(db, camp, c, datetime(2027, 1, 6, 15, 0))[0] == "ok"
        db.rollback()


# ------------------------------------------------------------------ AI safety and the AI agent
def test_safety_rules():
    from app import ai_safety
    with dbm._Session() as db:
        assert ai_safety.topics_in(db, "I want to talk to a person") == ["human"]
        assert "fraud" in ai_safety.topics_in(db, "someone used my account, it's a scam")
        assert ai_safety.topics_in(db, "where is my money?") == []
        assert ai_safety.check_reply(db, "Please send me the code we texted you")
        assert ai_safety.check_reply(db, "Your account is under compliance review")
        assert ai_safety.check_reply(db, "Pay here: https://evil.example/pay")
        assert not ai_safety.check_reply(db, "Never share your PIN or code with anyone. Your transfer has been paid.")
        assert not ai_safety.check_reply(db, "See https://www.fastpay.com/help")


def test_safety_settings_locked_rules_and_roles():
    ad = login("admin")
    r = ad.post("/api/ai-safety", json={"value": {"handover_topics": ["complaint"], "channels": {"whatsapp": True, "telegram": True, "sms": True}}})
    assert r.status_code == 200
    v = r.json()["value"]
    assert {"human", "fraud", "vulnerable"} <= set(v["handover_topics"])            # can't be switched off
    assert ad.post("/api/ai-safety", json={"value": {"disclosure": ""}}).status_code == 422
    assert login("compliance").get("/api/ai-safety").json()["can_edit"] is False
    assert login("compliance").post("/api/ai-safety", json={"value": {"max_turns": 3}}).status_code == 403
    t = ad.post("/api/ai-safety/try", json={"text": "Can I talk to a person please"}).json()
    assert t["handover"]


def test_ai_agent_answers_hands_over_and_steps_back():
    from app import ai_agent, channels
    from app.models import ChannelMessage, Conversation
    ad = login("admin")
    ad.post("/api/ai-safety", json={"value": {"kill_switch": False, "enabled": True, "channels": {"whatsapp": True, "telegram": True, "sms": True},
                                               "handover_topics": ["human", "fraud", "vulnerable", "complaint", "refund"], "min_confidence": 0.5}})
    with dbm._Session() as db:
        m1 = channels.receive(db, "telegram", "70000001", "How do I send money abroad?", name="AI Test 1")
        m2 = channels.receive(db, "telegram", "70000002", "This is fraud, someone stole my money", name="AI Test 2")
        db.commit()
        c1, c2 = db.get(Conversation, m1.conversation_id), db.get(Conversation, m2.conversation_id)
        r1, r2 = ai_agent.reply(db, c1), ai_agent.reply(db, c2)
        db.commit()
        assert r2 == "handover" and c2.ai_state == "handed_over"
        note = db.scalar(select(ChannelMessage).where(ChannelMessage.conversation_id == c2.id, ChannelMessage.direction == "note"))
        assert note and "Fraud" in note.body
        if r1 == "replied":
            out = db.scalar(select(ChannelMessage).where(ChannelMessage.conversation_id == c1.id, ChannelMessage.author == "ai-agent"))
            assert out.body.startswith("You're chatting with FastPay's AI assistant")
            assert ai_agent.reply(db, c1) == "skipped:nothing new"
        # staff write: the AI stops there
        c1.ai_state = "active"
        db.add(ChannelMessage(id="staff86x", conversation_id=c1.id, direction="out", body="Hello, I'm Hanna", author="agent", status="sent", created_at=datetime.utcnow()))
        channels.receive(db, "telegram", "70000001", "thanks Hanna", name="AI Test 1")
        db.flush()
        assert ai_agent.reply(db, c1) == "skipped:staff are answering" and c1.ai_state == "off"
        # kill switch
        db.commit()
    ad.post("/api/ai-safety", json={"value": {"kill_switch": True}})
    with dbm._Session() as db:
        m3 = channels.receive(db, "telegram", "70000003", "hello", name="AI Test 3")
        db.flush()
        assert ai_agent.reply(db, db.get(Conversation, m3.conversation_id)).startswith("skipped:AI switched off")
        db.commit()
    ad.post("/api/ai-safety", json={"value": {"kill_switch": False, "channels": {"whatsapp": False, "telegram": False, "sms": False}}})


def test_sms_inbound_needs_the_token():
    from app.api_ai import sms_token
    c = TestClient(app)
    assert c.post("/api/channels/sms/inbound?token=wrong", data={"from": "+251911000301", "text": "hi"}).status_code == 403
    r = c.post(f"/api/channels/sms/inbound?token={sms_token()}", data={"from": "+251911000301", "text": "Hello by SMS", "id": "at-1"})
    assert r.status_code == 200 and r.json()["stored"]
    r = c.post(f"/api/channels/sms/inbound?token={sms_token()}", json={"results": [{"from": "+251911000302", "text": "Infobip hello", "messageId": "ib-1"}]})
    assert r.json()["stored"]
    from app.models import Conversation
    with dbm._Session() as db:
        assert db.scalar(select(Conversation).where(Conversation.channel == "sms", Conversation.contact_key == "251911000301"))


def test_agent_assist():
    a = login("agent")
    from app import channels
    with dbm._Session() as db:
        m = channels.receive(db, "telegram", "70000099", "What are your fees to Kenya?", name="Assist Test")
        db.commit()
        cid = m.conversation_id
    r = a.post("/api/assist/reply", json={"conversation_id": cid})
    assert r.status_code == 200 and "suggested_reply" in r.json() and "safety" in r.json()
    s = a.post("/api/assist/summary", json={"conversation_id": cid})
    assert s.status_code == 200 and "summary" in s.json()
    assert a.post("/api/assist/summary", json={}).status_code == 422


def test_new_pages_by_role():
    assert login("manager").get("/planning").status_code == 200
    assert login("compliance").get("/campaigns").status_code == 200
    assert login("admin").get("/ai").status_code == 200
    assert login("agent").get("/planning").status_code == 403
    w = login("agent").get("/api/workspace").json()
    assert "campaigns" in w and "sms" in w["channels"]
