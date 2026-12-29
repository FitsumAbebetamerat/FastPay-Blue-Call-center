"""9.1: quality (forms, weighted scoring, critical questions, versions, disputes, coaching, sampling), satisfaction surveys
(after calls and conversations, digit replies, web page, app key, low scores, cool-down, expiry), leave with approval and
shift swaps."""
import os
from datetime import date, datetime, timedelta

os.environ.setdefault("CC_DATABASE_URL", "sqlite:///./test_cc.db")
os.environ["CC_DEMO_PASSWORD"] = "Test#Pass1"
os.environ["CC_ADAPTER_URL"] = "http://adapter.test"
os.environ.setdefault("CC_TELEPHONY_TOKEN", "tel-token-for-tests-0123456789")
os.environ["CC_PUBLIC_URL"] = "https://cc.example.test"

import random  # noqa: E402

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import delete, select  # noqa: E402

from app import channels, db as dbm, qa, regional, settings_store, sms, surveys, wfm  # noqa: E402
from app.main import app  # noqa: E402
from app.models import (Call, Case, Conversation, LeaveRequest, QaCoaching, QaEvaluation, QaForm, Shift, ShiftSwap,  # noqa: E402
                        ShiftTemplate, SurveyInvite, User)

H = {"X-Requested-With": "cc-web"}
SENT = []


@pytest.fixture(scope="module", autouse=True)
def started():
    with TestClient(app):
        pass
    yield
    with dbm.system_session() as db:
        for t in (QaCoaching, QaEvaluation, QaForm, SurveyInvite, LeaveRequest, ShiftSwap):
            db.execute(delete(t))
        db.execute(delete(Shift).where(Shift.note.like("t91%") | Shift.note.like("%Swapped%") | Shift.kind.in_(("leave", "training"))))
        db.execute(delete(Call).where(Call.queue == "t91"))
        db.execute(delete(Conversation).where(Conversation.contact_key.like("t91%")))
        db.execute(delete(ShiftTemplate).where(ShiftTemplate.name == "T91 day"))
        for k in ("surveys", "quality", "leave", "swaps"):
            settings_store.put(db, k, settings_store.DEFAULTS[k], "test")
        db.commit()


def login(user):
    c = TestClient(app, raise_server_exceptions=False)
    r = c.post("/login", data={"username": user, "password": "Test#Pass1"}, headers=H, follow_redirects=False)
    assert r.status_code in (302, 303) and "error" not in r.headers.get("location", ""), r.headers.get("location")
    c.headers.update(H)
    return c


def uid(name):
    with dbm.system_session() as db:
        return db.scalar(select(User.id).where(User.username == name))


FORM = {"name": "Test form", "pass_mark": 80, "sections": [
    {"name": "A", "weight": 3, "questions": [{"id": "a1", "text": "Verified identity", "kind": "yesno", "weight": 1, "critical": True},
                                             {"id": "a2", "text": "Greeting", "kind": "yesno", "weight": 1}]},
    {"name": "B", "weight": 1, "questions": [{"id": "b1", "text": "Accuracy of answer", "kind": "scale", "max": 4, "weight": 2},
                                             {"id": "b2", "text": "Tone of voice", "kind": "scale", "max": 4, "weight": 2}]}]}


# ------------------------------------------------------------------------------------------------ quality
def test_scoring_weights_na_and_critical():
    f = QaForm(**qa.check_form(FORM))
    r = qa.score(f, {"a1": {"value": 1}, "a2": {"value": 0}, "b1": {"value": 4}, "b2": {"value": 2}})
    # A = 50%, B = (1*2 + .5*2)/4 = 75%  ->  (50*3 + 75*1)/4 = 56.25
    assert [s["score"] for s in r["sections"]] == [50.0, 75.0] and r["score"] == 56.2 and r["passed"] is False
    r = qa.score(f, {"a1": {"value": 1}, "a2": {"value": "na"}, "b1": {"value": 4}, "b2": {"value": 4}})
    assert r["score"] == 100.0 and r["passed"]                                  # not applicable is left out
    r = qa.score(f, {"a1": {"value": 0}, "a2": {"value": 1}, "b1": {"value": 4}, "b2": {"value": 4}})
    assert r["score"] == 0.0 and r["critical"] and not r["passed"]              # a critical "no" fails the whole evaluation
    with pytest.raises(qa.Refused):
        qa.score(f, {"a1": {"value": "na"}})                                     # critical questions can't be N/A
    with pytest.raises(qa.Refused):
        qa.check_form({"name": "x"})


def test_evaluation_dispute_resolution_and_versions():
    m, s, a = login("manager"), login("supervisor"), login("agent")
    assert any(f["name"] == "Customer call (starter)" for f in s.get("/api/quality/forms").json()["forms"])   # a starter form
    fid = m.post("/api/quality/forms", json={"value": FORM}).json()["id"]
    assert s.post("/api/quality/forms", json={"value": FORM}).status_code == 403      # managers design forms
    with dbm.system_session() as db:
        call = Call(started_at=datetime.utcnow() - timedelta(hours=2), language="English", queue="t91", intent="balance", handled_by="human",
                    agent_id=uid("agent"), handle_s=240)
        db.add(call)
        db.commit()
        cid = call.id
    ans = {"a1": {"value": 1}, "a2": {"value": 1}, "b1": {"value": 3}}
    r = s.post("/api/quality/evaluations", json={"form_id": fid, "agent_id": uid("agent"), "answers": ans, "call_id": cid, "submit": True})
    assert r.status_code == 422 and "left" in r.json()["error"]                      # every question before submitting
    d = s.post("/api/quality/evaluations", json={"form_id": fid, "agent_id": uid("agent"), "answers": ans, "call_id": cid}).json()
    assert d["status"] == "draft"
    assert a.get("/api/quality/evaluations").json()["evaluations"] == []             # agents don't see drafts
    ans["b2"] = {"value": 2, "note": "a bit rushed"}
    d = s.post("/api/quality/evaluations", json={"form_id": fid, "agent_id": uid("agent"), "answers": ans, "call_id": cid, "submit": True,
                                                 "evaluation_id": d["id"], "comments": "Good verification."}).json()
    assert d["status"] == "submitted" and d["score"] == 90.6
    assert s.post("/api/quality/evaluations", json={"form_id": fid, "agent_id": uid("supervisor"), "answers": ans}).json()["error"].startswith("You can't evaluate")
    mine = a.get("/api/self/quality").json()["evaluations"]
    assert mine[0]["id"] == d["id"] and mine[0]["comments"] == "Good verification."
    assert a.post(f"/api/quality/evaluations/{d['id']}/dispute", json={"reason": "short"}).status_code == 422
    assert a.post(f"/api/quality/evaluations/{d['id']}/dispute", json={"reason": "The customer interrupted; I was not rushed."}).status_code == 200
    assert a.post(f"/api/quality/evaluations/{d['id']}/resolve", json={"outcome": "x"}).status_code == 403
    ans["b2"] = {"value": 4}
    r = m.post(f"/api/quality/evaluations/{d['id']}/resolve", json={"outcome": "Agreed after listening again.", "answers": ans}).json()
    assert r["score"] == 96.9
    ev = m.get(f"/api/quality/evaluations/{d['id']}").json()
    assert ev["status"] == "final" and any("96.9" in h["what"] for h in ev["history"]) and ev["call"]["id"] == cid
    # a form that was used is versioned, not changed
    f2 = m.post("/api/quality/forms", json={"value": {**FORM, "pass_mark": 70}, "form_id": fid}).json()
    assert f2["id"] != fid and f2["version"] == 2 and f2["family"] == fid
    assert m.get(f"/api/quality/evaluations/{d['id']}").json()["form_version"] == 1
    # sampling leaves out evaluated calls
    assert cid not in [x["call_id"] for x in s.get("/api/quality/sample").json()["calls"]]
    res = m.get("/api/quality/results").json()["quality"]
    assert res["evaluations"] >= 1 and any(r["agent_id"] == uid("agent") for r in res["agents"])


def test_coaching_flow():
    s, a = login("supervisor"), login("agent")
    c = s.post("/api/quality/coaching", json={"agent_id": uid("agent"), "topic": "Verification steps", "actions": "Shadow a senior agent for two calls",
                                              "due_day": (date.today() + timedelta(days=7)).isoformat()}).json()
    assert a.post(f"/api/quality/coaching/{c['id']}", json={"status": "done"}).status_code == 403
    assert a.post(f"/api/quality/coaching/{c['id']}", json={"acknowledge": True}).json()["acknowledged"]
    assert s.post(f"/api/quality/coaching/{c['id']}", json={"status": "done", "outcome": "Done, clear improvement"}).json()["status"] == "done"
    assert any(x["id"] == c["id"] for x in a.get("/api/self/quality").json()["coaching"])
    assert login("manager").get("/api/quality/coaching", params={"agent_id": uid("agent")}).json()["coaching"]


# ------------------------------------------------------------------------------------------------ surveys
def _on(db, **kw):
    v = {**settings_store.DEFAULTS["surveys"], "enabled": True, "quiet_from": 0, "quiet_to": 0, "delay_minutes": 1, **kw}
    settings_store.put(db, "surveys", v, "test")


def test_survey_after_call_sms_and_digit_reply(monkeypatch):
    monkeypatch.setattr(sms, "send", lambda db, to, text, purpose, secret_text=False: SENT.append((to, text)) or True)
    with dbm.system_session() as db:
        _on(db, after_conversations=False)
        call = Call(started_at=datetime.utcnow() - timedelta(minutes=30), language="English", queue="t91", intent="balance", handled_by="human",
                    agent_id=uid("agent"), handle_s=200, caller="+251911000111", direction="inbound")
        db.add(call)
        db.commit()
        SENT.clear()
        out = surveys.run(db, rnd=random.Random(1))
        db.commit()
        assert out["sent"] >= 1
        to, text = next(x for x in SENT if x[0] == "+251911000111")
        assert "https://cc.example.test/s/" in text and "1" in text
        inv = db.scalar(select(SurveyInvite).where(SurveyInvite.call_id == call.id))
        assert inv.to_masked.startswith("+251") and "000111" not in inv.to_masked     # stored masked
        assert surveys.run(db)["sent"] == 0                                           # once per call
        # the customer replies "4" by SMS: the answer, not a new conversation
        assert channels.receive(db, "sms", "251911000111", " 4 ") is None
        db.commit()
        db.refresh(inv)
        db.refresh(call)
        assert inv.status == "answered" and inv.rating == 4 and inv.answered_via == "reply" and call.csat == 4
        # cool-down: another call from the same number soon after isn't surveyed
        c2 = Call(started_at=datetime.utcnow() - timedelta(minutes=20), language="English", queue="t91", intent="x", handled_by="human",
                  agent_id=uid("agent"), handle_s=60, caller="+251911000111", direction="inbound")
        db.add(c2)
        db.commit()
        surveys.run(db)
        db.commit()
        assert db.scalar(select(SurveyInvite).where(SurveyInvite.call_id == c2.id)).status == "failed"


def test_survey_web_page_low_score_case_and_expiry():
    with dbm.system_session() as db:
        _on(db)
        from app.models import Customer
        cust = db.scalar(select(Customer.id).limit(1))
        inv = surveys._new(db, "sms", "call", "+251911000222", customer_id=cust, agent_id=uid("agent"))
        old = surveys._new(db, "sms", "call", "+251911000333")
        old.expires_at = datetime.utcnow() - timedelta(hours=1)
        db.commit()
        tok, otok = inv.id, old.id
    c = TestClient(app, raise_server_exceptions=False)
    p = c.get(f"/s/{tok}")
    assert p.status_code == 200 and "How satisfied" in p.text and "name='rating'" in p.text
    assert c.post(f"/s/{tok}", data={"rating": "9"}).status_code == 422
    r = c.post(f"/s/{tok}", data={"rating": "1", "comment": "Waited too long and the transfer is still pending"})
    assert "Thank you" in r.text
    assert "already" in c.post(f"/s/{tok}", data={"rating": "5"}).text
    assert c.get("/s/nope").status_code == 404
    with dbm.system_session() as db:
        surveys.run(db)
        db.commit()
    assert "closed" in c.get(f"/s/{otok}").text
    with dbm.system_session() as db:
        inv = db.get(SurveyInvite, tok)
        case = db.get(Case, inv.followup_case_id)
        assert case is not None and case.category == "Customer complaints" and "1/5" in case.subject
    res = login("manager").get("/api/quality/results").json()["satisfaction"]
    assert res["answered"] >= 2 and res["distribution"]["1"] >= 1 and any(x["comment"] and "Waited" in x["comment"] for x in res["comments"])


def test_survey_after_conversation_keeps_it_closed(monkeypatch):
    calls = []
    monkeypatch.setattr(channels, "send", lambda db, conv, user, text, **kw: calls.append((conv.id, text, kw)))
    with dbm.system_session() as db:
        _on(db, after_calls=False)
        conv = Conversation(id="t91conv" + os.urandom(4).hex(), channel="whatsapp", contact_key="t91251911000444", status="closed",
                            closed_at=datetime.utcnow() - timedelta(minutes=10), assigned_to="agent", last_message_at=datetime.utcnow() - timedelta(minutes=10))
        un = Conversation(id="t91conv" + os.urandom(4).hex(), channel="whatsapp", contact_key="t91251911000555", status="closed",
                          closed_at=datetime.utcnow() - timedelta(minutes=10), assigned_to=None, last_message_at=datetime.utcnow())
        db.add_all([conv, un])
        db.commit()
        surveys.run(db)
        db.commit()
        mine = [x for x in calls if x[0] == conv.id]
        assert mine and mine[0][2].get("keep_status") is True and "/s/" in mine[0][1]
        assert not [x for x in calls if x[0] == un.id]                       # nobody from FastPay answered: no survey
        inv = db.scalar(select(SurveyInvite).where(SurveyInvite.conversation_id == conv.id))
        assert inv.agent_id == uid("agent") and inv.channel == "whatsapp"


def test_app_answers_need_the_key():
    m = login("manager")
    c = TestClient(app, raise_server_exceptions=False)
    assert c.post("/api/public/surveys/app", json={"rating": 5}).status_code == 401
    key = m.post("/api/quality/surveys/app-key").json()["key"]
    assert m.get("/api/quality/settings").json()["surveys"]["app_key_set"] is True
    assert "app_key_hash" not in m.get("/api/quality/settings").json()["surveys"]
    assert c.post("/api/public/surveys/app", json={"rating": 5, "comment": "Fast transfer"}, headers={"X-App-Key": "wrong"}).status_code == 401
    r = c.post("/api/public/surveys/app", json={"rating": 5, "comment": "Fast transfer"}, headers={"X-App-Key": key})
    assert r.status_code == 200 and r.json()["ok"]
    assert login("agent").post("/api/quality/surveys/app-key").status_code == 403


def test_keep_status_on_channel_send():
    import inspect
    assert "keep_status" in inspect.signature(channels.send).parameters


# ------------------------------------------------------------------------------------------------ leave and swaps
def _week_of_shifts(db, users, start: date, days=10):
    t = db.scalar(select(ShiftTemplate).where(ShiftTemplate.name == "T91 day"))
    if t is None:
        t = ShiftTemplate(name="T91 day", start="08:00", minutes=510, breaks=[], color="#1d4ed8")
        db.add(t)
        db.flush()
    for u in users:
        for i in range(days):
            d = start + timedelta(days=i)
            if d.weekday() < 5:
                s = wfm.shift_from_template(db, u, d, t, "test")
                s.note = "t91"
    db.commit()


def test_leave_request_approval_balance_and_cancel():
    a, s = login("agent"), login("supervisor")
    with dbm.system_session() as db:
        today = regional.local_today(regional.tz(db))
        start = today + timedelta(days=14 - today.weekday())           # a Monday two weeks ahead
        _week_of_shifts(db, [uid("agent")], start)
    assert a.post("/api/self/leave", json={"kind": "annual", "start_day": today.isoformat(), "end_day": today.isoformat()}).status_code == 422   # notice
    assert a.post("/api/self/leave", json={"kind": "annual", "start_day": start.isoformat(), "end_day": (start + timedelta(days=60)).isoformat()}).status_code == 422
    r = a.post("/api/self/leave", json={"kind": "annual", "start_day": start.isoformat(), "end_day": (start + timedelta(days=6)).isoformat(), "reason": "Family visit"})
    assert r.status_code == 200, r.text
    lr = r.json()
    assert lr["days"] == 5 and lr["status"] == "pending"
    assert a.get("/api/self/leave", params={"year": start.year}).json()["balance"]["pending"] == 5
    assert a.post("/api/self/leave", json={"kind": "annual", "start_day": start.isoformat(), "end_day": start.isoformat()}).json()["error"].startswith("You already")
    assert a.post(f"/api/self/approvals/leave/{lr['id']}", json={"approve": True}).status_code == 403
    ap = s.get("/api/self/approvals").json()["leave"]
    mine = next(x for x in ap if x["id"] == lr["id"])
    assert "team_off" in mine and mine["balance"]["allowance"] == 20
    assert s.post(f"/api/self/approvals/leave/{lr['id']}", json={"approve": True, "note": "Enjoy"}).json()["status"] == "approved"
    with dbm.system_session() as db:
        sh = db.scalar(select(Shift).where(Shift.user_id == uid("agent"), Shift.day == start))
        assert sh.kind == "leave"
    assert a.get("/api/self/leave", params={"year": start.year}).json()["balance"]["taken_or_booked"] == 5
    assert a.post(f"/api/self/leave/{lr['id']}/cancel").status_code == 200        # not started yet: the person may cancel
    with dbm.system_session() as db:
        sh = db.scalar(select(Shift).where(Shift.user_id == uid("agent"), Shift.day == start))
        assert sh.kind == "work" and sh.note == "t91"                               # the shift came back
    with dbm.system_session() as db:
        settings_store.put(db, "leave", {**settings_store.DEFAULTS["leave"], "annual_days": 3}, "test")
        db.commit()
    assert "more than your annual leave" in a.post("/api/self/leave", json={"kind": "annual", "start_day": start.isoformat(),
                                                                            "end_day": (start + timedelta(days=4)).isoformat()}).json()["error"]


def test_shift_swap_peer_then_planner():
    a, a2, s = login("agent"), login("agent02"), login("supervisor")
    with dbm.system_session() as db:
        today = regional.local_today(regional.tz(db))
        mon = today + timedelta(days=21 - today.weekday())
        _week_of_shifts(db, [uid("agent"), uid("agent02")], mon, days=5)
        # agent02 works Tuesday late; agent is free Wednesday for a give-away test
        db.execute(delete(Shift).where(Shift.user_id == uid("agent"), Shift.day == mon + timedelta(days=2)))
        db.commit()
    # same-day exchange is refused (both already work that day, nothing to exchange) - exchange Monday for Tuesday is also refused (both have both days)
    r = a.post("/api/self/swaps", json={"peer_id": uid("agent02"), "my_day": mon.isoformat(), "their_day": (mon + timedelta(days=1)).isoformat()})
    assert r.status_code == 422 and "already" in r.json()["error"]
    # give agent's Thursday to agent02? agent02 works Thursday: refused. Give agent02's Wednesday to agent (agent is free Wednesday): allowed
    r = a2.post("/api/self/swaps", json={"peer_id": uid("agent"), "my_day": (mon + timedelta(days=2)).isoformat(), "note": "Doctor's appointment"})
    assert r.status_code == 200, r.text
    sid = r.json()["id"]
    assert a2.post(f"/api/self/swaps/{sid}/answer", json={"accept": True}).status_code == 422      # only the colleague answers
    assert a.post(f"/api/self/swaps/{sid}/answer", json={"accept": True}).json()["status"] == "waiting"
    assert a.post(f"/api/self/approvals/swaps/{sid}", json={"approve": True}).status_code == 403
    assert any(x["id"] == sid for x in s.get("/api/self/approvals").json()["swaps"])
    assert s.post(f"/api/self/approvals/swaps/{sid}", json={"approve": True}).json()["status"] == "approved"
    with dbm.system_session() as db:
        wed = mon + timedelta(days=2)
        assert db.scalar(select(Shift).where(Shift.user_id == uid("agent"), Shift.day == wed)) is not None
        assert db.scalar(select(Shift).where(Shift.user_id == uid("agent02"), Shift.day == wed)) is None
    # minimum rest: a night shift ending at 06:00 before an 08:00 start is refused
    with dbm.system_session() as db:
        thu = mon + timedelta(days=3)
        s1 = db.scalar(select(Shift).where(Shift.user_id == uid("agent02"), Shift.day == thu))
        db.delete(s1)
        n = Shift(user_id=uid("agent02"), day=mon + timedelta(days=5), start_at=datetime.combine(mon + timedelta(days=5), datetime.min.time()) + timedelta(hours=22),
                  end_at=datetime.combine(mon + timedelta(days=6), datetime.min.time()) + timedelta(hours=6), kind="work", note="t91")
        db.add(n)
        t = db.scalar(select(ShiftTemplate).where(ShiftTemplate.name == "T91 day"))
        x = wfm.shift_from_template(db, uid("agent"), mon + timedelta(days=6), t, "test")
        x.note = "t91"
        db.commit()
    r = a.post("/api/self/swaps", json={"peer_id": uid("agent02"), "my_day": (mon + timedelta(days=6)).isoformat()})
    assert r.status_code == 422 and "rest" in r.json()["error"]


def test_pages_and_overview():
    for who in ("agent", "supervisor", "admin"):
        assert login(who).get("/self-service").status_code == 200
    assert login("supervisor").get("/quality").status_code == 200
    assert login("agent").get("/quality").status_code == 403
    o = login("agent").get("/api/self").json()
    assert "balance" in o and "quality" in o and o["planner"] is False
