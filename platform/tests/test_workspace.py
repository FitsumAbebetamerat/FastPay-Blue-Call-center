"""8.4.6: the Workspace (agent, supervisor, manager), wrap-up codes, SLA alerts across channels, reassignment, moving calls (AMI)."""
import asyncio
import os
import threading
import uuid
from datetime import datetime, timedelta

os.environ.setdefault("CC_DATABASE_URL", "sqlite:///./test_cc.db")
os.environ["CC_DEMO_PASSWORD"] = "Test#Pass1"
os.environ["CC_ADAPTER_URL"] = "http://adapter.test"
os.environ.setdefault("CC_TELEPHONY_TOKEN", "tel-token-for-tests-0123456789")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app import ami  # noqa: E402
from app import db as dbm  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Call, Case, ChannelMessage, Conversation, LiveCall, User  # noqa: E402

H = {"X-Requested-With": "cc-web"}


@pytest.fixture(scope="module", autouse=True)
def started():
    with TestClient(app):
        pass


def login(user):
    c = TestClient(app)
    r = c.post("/login", data={"username": user, "password": "Test#Pass1"}, headers=H, follow_redirects=False)
    assert r.status_code in (302, 303), r.text
    return c


def test_roles_and_page():
    a, s, m, co = login("agent"), login("supervisor"), login("manager"), login("compliance")
    w = a.get("/api/workspace").json()
    assert w["role"] == "agent" and w["can"] == {"team": False, "ops": False, "voice": True}
    assert set(w["channels"]) == {"voice", "whatsapp", "telegram", "email", "sms", "webchat", "appchat"} and w["dispositions"]
    assert s.get("/api/workspace").json()["can"]["team"] and not s.get("/api/workspace").json()["can"]["ops"]
    assert m.get("/api/workspace").json()["can"] == {"team": True, "ops": True, "voice": True}
    assert co.get("/api/workspace").status_code == 403 and a.get("/api/workspace/team").status_code == 403
    assert s.get("/api/workspace/ops").status_code == 403 and m.get("/api/workspace/ops").status_code == 200
    page = a.get("/workspace")
    assert page.status_code == 200 and "/static/inbox.js" in page.text and "jssip" in page.text     # softphone on the page
    assert a.get("/static/inbox.css").headers["content-type"].startswith("text/css")
    assert login("agent").get("/inbox").status_code == 200


def test_wrapup_codes_case_and_recent_calls():
    a = login("agent")
    uid = f"{int(datetime.utcnow().timestamp())}.{uuid.uuid4().int % 1000}"
    with dbm._Session() as db:
        me = db.scalar(select(User).where(User.username == "agent"))
        db.add(Call(external_id=uid, started_at=datetime.utcnow() - timedelta(minutes=3), language="English", queue="CS-English", intent="Transfer status",
                    handled_by="human", agent_id=me.id, wait_s=12, handle_s=95, service_line="Remittance support"))
        db.commit()
    assert a.post("/api/workspace/wrapup", json={"uniqueid": uid, "disposition": "nonsense"}, headers=H).status_code == 422
    r = a.post("/api/workspace/wrapup", json={"uniqueid": uid, "disposition": "refund", "note": "Customer wants a refund for FP123", "resolved": False,
                                              "customer_id": "C-100000", "next_status": "available"}, headers=H)
    assert r.status_code == 200, r.text
    assert r.json()["case_id"] and r.json()["status"] == "available"                               # "Refund requested" opens a refund case
    with dbm._Session() as db:
        k = db.scalar(select(Call).where(Call.external_id == uid))
        assert k.disposition == "refund" and k.first_contact_resolved is False and k.customer_id == "C-100000"
        cs = db.get(Case, r.json()["case_id"])
        assert cs.category == "Refund requests" and cs.source_call_id == k.id
    rows = a.get("/api/workspace/calls").json()
    row = next(x for x in rows if x["uniqueid"] == uid)
    assert row["disposition"] == "refund" and row["service"] == "Remittance support" and row["customer"]["id"] == "C-100000"
    assert login("agent02").post("/api/workspace/wrapup", json={"uniqueid": uid, "disposition": "resolved"}, headers=H).status_code == 403
    # a call the platform hasn't recorded yet (wrap-up before the hang-up report): kept and completed later
    uid2 = f"{uid}9"
    assert a.post("/api/workspace/wrapup", json={"uniqueid": uid2, "disposition": "resolved"}, headers=H).status_code == 200
    from app.telephony import ingest_pbx_hangup
    with dbm._Session() as db:
        ingest_pbx_hangup(db, {"uniqueid": uid2, "direction": "in", "caller": "+12025550100", "t0": "1798000000", "end": "1798000100",
                               "member": "PJSIP/1001", "qstart": "1798000010", "holdtime": "5", "queue": "CS-English"})
        db.commit()
        k = db.scalar(select(Call).where(Call.external_id == uid2))
        assert k.disposition == "resolved" and k.handle_s == 85


def test_sla_alerts_across_channels_and_reassignment():
    s = login("supervisor")
    now = datetime.utcnow()
    with dbm._Session() as db:
        late = Conversation(id=uuid.uuid4().hex, channel="whatsapp", contact_key="15550001111", contact_name="Late Customer", status="open", unread=1,
                            created_at=now - timedelta(minutes=30), last_message_at=now - timedelta(minutes=12), last_inbound_at=now - timedelta(minutes=12))
        soon = Conversation(id=uuid.uuid4().hex, channel="email", contact_key="soon@example.com", contact_name="Soon Customer", status="open", unread=1,
                            created_at=now - timedelta(hours=3), last_message_at=now - timedelta(hours=3))
        answered = Conversation(id=uuid.uuid4().hex, channel="telegram", contact_key="777", contact_name="Answered Customer", status="pending", unread=0,
                                created_at=now - timedelta(hours=1), last_message_at=now - timedelta(minutes=50))
        db.add_all([late, soon, answered])
        db.flush()
        db.add_all([ChannelMessage(id=uuid.uuid4().hex, conversation_id=late.id, direction="in", body="hello?", status="received", created_at=now - timedelta(minutes=12), attempts=0),
                    ChannelMessage(id=uuid.uuid4().hex, conversation_id=soon.id, direction="in", body="question", status="received", created_at=now - timedelta(hours=3), attempts=0),
                    ChannelMessage(id=uuid.uuid4().hex, conversation_id=answered.id, direction="in", body="hi", status="received", created_at=now - timedelta(hours=1), attempts=0),
                    ChannelMessage(id=uuid.uuid4().hex, conversation_id=answered.id, direction="out", body="hello", author="agent", status="sent",
                                   created_at=now - timedelta(minutes=50), attempts=0)])
        db.commit()
        ids = (late.id, soon.id, answered.id)
    t = s.get("/api/workspace/team").json()
    al = {a["id"]: a for a in t["alerts"] if a["kind"] == "conversation"}
    assert al[ids[0]]["level"] == "breach" and al[ids[1]]["level"] == "risk" and ids[2] not in al   # 5-min WhatsApp target; 240-min email target
    assert al[ids[0]]["due"].endswith("Z")                                                          # UTC instant: every viewer's countdown is right
    assert any(a["kind"] == "case" for a in t["alerts"]) and t["alerts"][0]["level"] == "breach"
    assert {"board", "unassigned", "assignable", "queues"} <= set(t) and all("load" in x for x in t["board"]["staff"])
    r = s.post(f"/api/inbox/{ids[0]}/assign", json={"username": "agent02"}, headers=H)
    assert r.status_code == 200
    t = s.get("/api/workspace/team").json()
    a2 = next(x for x in t["board"]["staff"] if x["username"] == "agent02")
    assert a2["load"].get("whatsapp", 0) >= 1
    # targets are a setting managers can change
    m = login("manager")
    assert m.post("/api/settings/workspace", json={"value": {"first_response_minutes": {"whatsapp": 30, "telegram": 5, "email": 240}}}, headers=H).status_code == 200
    assert ids[0] not in {a["id"] for a in s.get("/api/workspace/team").json()["alerts"] if a["level"] == "breach"}
    assert s.post("/api/settings/workspace", json={"value": {"case_warning_hours": 1}}, headers=H).status_code == 403
    m.post("/api/settings/workspace", json={"value": {"first_response_minutes": {"whatsapp": 5, "telegram": 5, "email": 240}}}, headers=H)


def test_ops_figures():
    m = login("manager")
    now = datetime.utcnow()
    with dbm._Session() as db:
        cv = Conversation(id=uuid.uuid4().hex, channel="telegram", contact_key="4242999", status="pending", unread=0, created_at=now - timedelta(minutes=20),
                          last_message_at=now - timedelta(minutes=14))
        db.add(cv)
        db.flush()
        db.add_all([ChannelMessage(id=uuid.uuid4().hex, conversation_id=cv.id, direction="in", body="hi", status="received", created_at=now - timedelta(minutes=20), attempts=0),
                    ChannelMessage(id=uuid.uuid4().hex, conversation_id=cv.id, direction="out", body="auto", author="auto-reply", status="sent", created_at=now - timedelta(minutes=20), attempts=0),
                    ChannelMessage(id=uuid.uuid4().hex, conversation_id=cv.id, direction="out", body="hello", author="agent", status="sent", created_at=now - timedelta(minutes=17), attempts=0)])
        db.add(Call(external_id="ops-" + uuid.uuid4().hex[:8], started_at=now - timedelta(minutes=5), language="Amharic", queue="CS-Amharic", intent="x",
                    handled_by="abandoned", wait_s=40, handle_s=0, service_line="Remittance support", direction="inbound"))
        db.commit()
    o = m.get("/api/workspace/ops?days=7").json()
    tg = o["messaging"]["telegram"]
    assert tg["conversations"] >= 1 and tg["first_response_median_min"] is not None and tg["messages_out"] >= 1
    assert o["voice"]["abandoned"] >= 1 and any(s["service"] == "Remittance support" for s in o["voice"]["by_service"])
    assert {"open", "overdue", "sla_met_30d_pct", "by_priority"} <= set(o["cases"]) and "trunks" in o["carriers"]
    assert o["routing"]["queues"] and o["routing"]["staff"] and "first_response_minutes" in o["routing"]["workspace"]
    q = o["routing"]["queues"][0]["name"]
    ext = o["routing"]["staff"][0]["ext"]
    assert m.post(f"/api/pbx/queues/{q}/members", json={"members": {ext: 3}}, headers=H).status_code == 200
    assert m.get("/api/workspace/ops").json()["routing"]["queues"][0]["members"][ext] == 3


class FakeAmi:
    """A management interface that accepts one user and records Redirects."""
    def __init__(self):
        self.actions = []

    async def handle(self, r, w):
        w.write(b"Asterisk Call Manager/9.0.0\r\n")
        authed = False
        while True:
            block = {}
            while True:
                line = (await r.readline()).decode().rstrip("\r\n")
                if not line:
                    break
                k, _, v = line.partition(":")
                block[k.strip()] = v.strip()
            if not block:
                break
            if block.get("Action") == "Login":
                authed = block.get("Secret") == "ami-secret"
                w.write(b"Response: Success\r\nMessage: Authentication accepted\r\n\r\n" if authed else b"Response: Error\r\nMessage: Authentication failed\r\n\r\n")
            elif block.get("Action") == "Redirect" and authed:
                self.actions.append(block)
                ok = block["Channel"].startswith("PJSIP/")
                w.write(b"Response: Success\r\nMessage: Redirect successful\r\n\r\n" if ok else b"Response: Error\r\nMessage: Channel not found\r\n\r\n")
            elif block.get("Action") == "Logoff":
                w.write(b"Response: Goodbye\r\n\r\n")
                break
            await w.drain()
        w.close()


def test_ami_redirect_and_move_call_rules():
    fake, loop = FakeAmi(), asyncio.new_event_loop()
    srv = loop.run_until_complete(asyncio.start_server(fake.handle, "127.0.0.1", 0))
    port = srv.sockets[0].getsockname()[1]
    threading.Thread(target=loop.run_forever, daemon=True).start()
    os.environ.update({"CC_AMI_HOST": "127.0.0.1", "CC_AMI_PORT": str(port), "CC_AMI_PASSWORD": "ami-secret"})
    try:
        asyncio.run(ami.redirect("PJSIP/trunk_a-00000001", "cc-staff", "1001"))
        assert fake.actions[-1] == {"Action": "Redirect", "Channel": "PJSIP/trunk_a-00000001", "Context": "cc-staff", "Exten": "1001", "Priority": "1"}
        with pytest.raises(ami.AmiError, match="Channel not found"):
            asyncio.run(ami.redirect("Local/x@y", "cc-staff", "1001"))
        with pytest.raises(ami.AmiError):
            asyncio.run(ami.redirect("PJSIP/a\r\nAction: Originate", "cc-staff", "1001"))          # no header injection
        os.environ["CC_AMI_PASSWORD"] = "wrong"
        with pytest.raises(ami.AmiError, match="refused"):
            asyncio.run(ami.redirect("PJSIP/x", "cc-staff", "1001"))
    finally:
        for k in ("CC_AMI_HOST", "CC_AMI_PORT", "CC_AMI_PASSWORD"):
            os.environ.pop(k, None)
        loop.call_soon_threadsafe(loop.stop)
    s = login("supervisor")
    assert s.post("/api/live/calls/123.4/move", json={"to": "agent", "target": "agent"}, headers=H).status_code == 404      # call ended
    with dbm._Session() as db:
        db.merge(LiveCall(uniqueid="555.1", state="waiting", queue="CS-English", direction="inbound", queued_at=datetime.utcnow()))
        db.commit()
    assert s.post("/api/live/calls/555.1/move", json={"to": "queue", "target": "NOPE"}, headers=H).status_code == 404
    os.environ.pop("CC_ARI_URL", None)
    assert s.post("/api/live/calls/555.1/move", json={"to": "queue", "target": "CS-Amharic"}, headers=H).status_code == 503
    assert login("agent").post("/api/live/calls/555.1/move", json={"to": "queue", "target": "CS-Amharic"}, headers=H).status_code == 403
