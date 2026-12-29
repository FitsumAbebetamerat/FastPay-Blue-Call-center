"""9.0: staff messaging (direct, groups, team channels, files, receipts, edit/delete rules, search, retention, extension
switch) and video calls and meetings (passes, waiting room, moderators, video server reports, attendance, TURN)."""
import base64
import hashlib
import json
import os
import time
from datetime import datetime, timedelta

os.environ.setdefault("CC_DATABASE_URL", "sqlite:///./test_cc.db")
os.environ["CC_DEMO_PASSWORD"] = "Test#Pass1"
os.environ["CC_ADAPTER_URL"] = "http://adapter.test"
os.environ.setdefault("CC_TELEPHONY_TOKEN", "tel-token-for-tests-0123456789")
os.environ["CC_MEET_API_KEY"] = "APItestkey"
os.environ["CC_MEET_API_SECRET"] = "s" * 40
os.environ["CC_TURN_SECRET"] = "turn-secret-for-tests"
os.environ["CC_TURN_URLS"] = "turn:cc.example.test:3478?transport=udp,turns:cc.example.test:5349?transport=tcp"

import jwt  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import delete, select  # noqa: E402

from app import db as dbm, extmgr, meetings, messaging  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Meeting, MeetingParticipant, Message, MsgChannel, MsgMember, User  # noqa: E402

H = {"X-Requested-With": "cc-web"}
CALLS = []


@pytest.fixture(scope="module", autouse=True)
def started(monkeypatch_module):
    with TestClient(app):
        pass
    yield
    with dbm.system_session() as db:
        for t in (Message, MsgMember, MsgChannel, MeetingParticipant, Meeting):
            db.execute(delete(t))
        u = db.scalar(select(User).where(User.username == "agent"))
        e = extmgr.for_user(db, u)
        e.services = extmgr.defaults(e.category)[0]
        db.commit()


@pytest.fixture(scope="module")
def monkeypatch_module():
    """The video server is replaced by a recorder (its real behaviour is checked on the test server)."""
    mp = pytest.MonkeyPatch()

    def rpc(method, body, rm=None, create=False):
        CALLS.append((method, body))
        if method == "ListParticipants":
            return {"participants": [{"identity": "u1", "name": "A", "tracks": [{"sid": "TR_mic", "source": "MICROPHONE", "muted": False},
                                                                               {"sid": "TR_cam", "source": "CAMERA", "muted": False}]}]}
        return {}
    mp.setattr(meetings, "_rpc", rpc)
    yield mp
    mp.undo()


def login(user):
    c = TestClient(app, raise_server_exceptions=False)
    r = c.post("/login", data={"username": user, "password": "Test#Pass1"}, headers=H, follow_redirects=False)
    assert r.status_code in (302, 303) and "error" not in r.headers.get("location", ""), r.headers.get("location")
    c.headers.update(H)
    return c


def uid(name):
    with dbm.system_session() as db:
        return db.scalar(select(User.id).where(User.username == name))


# ------------------------------------------------------------------------------------------------ messaging
def test_direct_conversation_receipts_and_unread():
    a, s = login("agent"), login("supervisor")
    cid = a.post("/api/messages/direct", json={"user_id": uid("supervisor")}).json()["id"]
    assert a.post("/api/messages/direct", json={"user_id": uid("supervisor")}).json()["id"] == cid    # one conversation per pair
    mid = a.post(f"/api/messages/{cid}", json={"body": "Can you join the call on 2001?"}).json()["id"]
    msgs = a.get(f"/api/messages/{cid}").json()["messages"]
    assert msgs[-1]["receipt"] == "sent"
    assert s.get("/api/messages/unread").json()["unread"] >= 1
    s.get(f"/api/messages/{cid}")                                   # opening the conversation: delivered
    assert a.get(f"/api/messages/{cid}").json()["messages"][-1]["receipt"] == "delivered"
    s.post(f"/api/messages/{cid}/read", json={"up_to": mid})
    assert a.get(f"/api/messages/{cid}").json()["messages"][-1]["receipt"] == "read"
    over = s.get("/api/messages").json()
    ch = next(c for c in over["channels"] if c["id"] == cid)
    assert ch["unread"] == 0 and ch["with"]["id"] == uid("agent")
    m = login("manager")
    assert m.get(f"/api/messages/{cid}").status_code == 404                # not a member: can't read
    assert m.post(f"/api/messages/{cid}", json={"body": "x"}).status_code == 404


def test_groups_team_channels_and_search():
    a = login("agent")
    r = a.post("/api/messages/groups", json={"name": "Night shift", "people": [uid("supervisor"), uid("manager")]})
    assert r.status_code == 200, r.text
    gid = r.json()["id"]
    a.post(f"/api/messages/{gid}", json={"body": "Handover notes: wallet outage resolved at 02:10"})
    m = login("manager")
    assert any(c["id"] == gid and c["kind"] == "group" for c in m.get("/api/messages").json()["channels"])
    hits = m.get("/api/messages/search", params={"q": "wallet outage"}).json()["results"]
    assert any(h["channel"] == gid for h in hits)
    assert m.post(f"/api/messages/{gid}/members", json={"people": [uid("compliance")]}).status_code == 403   # owner only
    assert m.post(f"/api/messages/{gid}/leave").status_code == 200
    assert m.get(f"/api/messages/{gid}").status_code == 404
    # team channels: everyone in a team is a member
    with dbm.system_session() as db:
        team = db.scalar(select(User.team).where(User.username == "agent"))
    if team:
        dep = [c for c in a.get("/api/messages").json()["channels"] if c["kind"] == "department"]
        assert any(c["title"] == team for c in dep)


def test_edit_and_delete_rules_and_files():
    a, s = login("agent"), login("supervisor")
    cid = a.post("/api/messages/direct", json={"user_id": uid("supervisor")}).json()["id"]
    mid = a.post(f"/api/messages/{cid}", json={"body": "typo hre"}).json()["id"]
    assert s.post(f"/api/messages/m/{mid}/edit", json={"body": "x"}).status_code == 422        # only the sender
    assert a.post(f"/api/messages/m/{mid}/edit", json={"body": "typo here"}).status_code == 200
    with dbm.system_session() as db:                                                         # too late to edit
        db.get(Message, mid).created_at = datetime.utcnow() - timedelta(hours=1)
        db.commit()
    assert "minutes" in a.post(f"/api/messages/m/{mid}/edit", json={"body": "again"}).json()["error"]
    assert s.delete(f"/api/messages/m/{mid}").status_code == 403
    assert a.delete(f"/api/messages/m/{mid}").status_code == 200
    m = next(x for x in a.get(f"/api/messages/{cid}").json()["messages"] if x["id"] == mid)
    assert m["deleted"] and m["body"] == ""
    pdf = b"%PDF-1.4\n% test\n"
    r = a.post(f"/api/messages/{cid}/file", files={"file": ("rota.pdf", pdf, "application/pdf")}, data={"body": "This week's rota"})
    assert r.status_code == 200, r.text
    f = a.get(f"/api/messages/{cid}").json()["messages"][-1]["file"]
    assert s.get(f"/api/messages/files/{f['id']}").content == pdf
    assert login("manager").get(f"/api/messages/files/{f['id']}").status_code == 404      # not in the conversation
    assert a.post(f"/api/messages/{cid}/file", files={"file": ("x.exe", b"MZ", "application/octet-stream")}).status_code == 422


def test_extension_switch_and_retention():
    with dbm.system_session() as db:
        u = db.scalar(select(User).where(User.username == "agent"))
        e = extmgr.for_user(db, u)
        e.services = {**e.services, "text": False}
        db.commit()
    a = login("agent")
    assert a.get("/api/messages").status_code == 403
    assert a.get("/api/messages/unread").json()["unread"] == 0
    assert login("supervisor").post("/api/messages/direct", json={"user_id": uid("agent")}).status_code == 422
    with dbm.system_session() as db:
        u = db.scalar(select(User).where(User.username == "agent"))
        e = extmgr.for_user(db, u)
        e.services = {**e.services, "text": True}
        old = Message(channel_id=1, sender_id=u.id, body="old", created_at=datetime.utcnow() - timedelta(days=400))
        db.add(old)
        db.commit()
        oid = old.id
        assert messaging.purge(db) >= 1
        db.commit()
        assert db.get(Message, oid) is None
    adm = login("admin")
    assert adm.post("/api/messages/settings", json={"value": {"retention_days": 5000}}).status_code == 422
    assert adm.post("/api/messages/settings", json={"value": {"retention_days": 180}}).json()["value"]["retention_days"] == 180
    assert login("agent").post("/api/messages/settings", json={"value": {"retention_days": 1}}).status_code == 403
    adm.post("/api/messages/settings", json={"value": {"retention_days": 365}})


def test_pages_open_for_staff():
    for who in ("agent", "manager", "admin"):
        c = login(who)
        for p in ("/messages", "/meetings"):
            assert c.get(p).status_code == 200, (who, p)


# ------------------------------------------------------------------------------------------------ meetings
def test_meeting_waiting_room_admit_and_pass():
    CALLS.clear()
    m = login("manager")
    r = m.post("/api/meetings", json={"title": "Weekly team check-in", "people": [uid("agent"), uid("supervisor")], "moderators": [uid("supervisor")],
                                      "waiting_room": True})
    assert r.status_code == 200, r.text
    mid = r.json()["id"]
    j = m.post(f"/api/meetings/{mid}/join").json()                        # host comes straight in
    assert j["state"] == "admitted" and j["moderator"] and j["url"].startswith("ws")
    claims = jwt.decode(j["token"], "s" * 40, algorithms=["HS256"])
    assert claims["video"]["room"] == "fcc." + mid and claims["video"]["roomAdmin"] and claims["iss"] == "APItestkey"
    assert claims["exp"] - time.time() <= 11 * 60                            # a short-lived pass
    assert any(c[0] == "CreateRoom" for c in CALLS)
    a = login("agent")
    assert a.post(f"/api/meetings/{mid}/join").json()["state"] == "waiting"
    d = m.get(f"/api/meetings/{mid}").json()
    assert [w["user_id"] for w in d["waiting"]] == [uid("agent")]
    assert a.post(f"/api/meetings/{mid}/admit", json={"user_id": uid("agent"), "allow": True}).status_code == 422   # attendees can't
    assert m.post(f"/api/meetings/{mid}/admit", json={"user_id": uid("agent"), "allow": True}).status_code == 200
    ja = a.post(f"/api/meetings/{mid}/join").json()
    assert ja["state"] == "admitted" and not ja["moderator"]
    ca = jwt.decode(ja["token"], "s" * 40, algorithms=["HS256"])
    assert not ca["video"]["roomAdmin"] and "microphone" in ca["video"]["canPublishSources"]
    s = login("supervisor")                                                     # moderator: no waiting room
    assert s.post(f"/api/meetings/{mid}/join").json()["moderator"]
    # invitation sent as a staff message with the link
    msgs = [x["body"] for c in a.get("/api/messages").json()["channels"] if c["with"] and c["with"]["id"] == uid("manager")
            for x in a.get(f"/api/messages/{c['id']}").json()["messages"]]
    assert any(f"/meet/{mid}" in b for b in msgs)


def test_moderators_mute_remove_and_end():
    CALLS.clear()
    m = login("manager")
    mid = m.post("/api/meetings", json={"title": "Incident bridge", "people": [uid("agent")], "waiting_room": False}).json()["id"]
    m.post(f"/api/meetings/{mid}/join")
    a = login("agent")
    assert a.post(f"/api/meetings/{mid}/join").json()["state"] == "admitted"   # no waiting room
    assert a.post(f"/api/meetings/{mid}/moderate", json={"user_id": uid("manager"), "action": "mute"}).status_code == 403
    r = m.post(f"/api/meetings/{mid}/moderate", json={"user_id": uid("agent"), "action": "mute"})
    assert r.status_code == 200
    assert m.post(f"/api/meetings/{mid}/moderate", json={"user_id": uid("agent"), "action": "remove"}).status_code == 200
    assert any(c[0] == "RemoveParticipant" and c[1]["identity"] == f"u{uid('agent')}" for c in CALLS)
    assert "didn't let you in" in a.post(f"/api/meetings/{mid}/join").json()["error"]
    assert m.post(f"/api/meetings/{mid}/moderate", json={"user_id": uid("manager"), "action": "remove"}).status_code == 422   # not the host
    assert a.post(f"/api/meetings/{mid}/end").status_code == 403
    assert m.post(f"/api/meetings/{mid}/end").status_code == 200
    assert any(c[0] == "DeleteRoom" for c in CALLS)
    assert "ended" in m.post(f"/api/meetings/{mid}/join").json()["error"]


def test_video_server_reports_make_attendance():
    m = login("manager")
    mid = m.post("/api/meetings", json={"title": "Training", "people": [uid("agent")], "waiting_room": False}).json()["id"]
    c = TestClient(app, raise_server_exceptions=False)
    t0 = int(time.time()) - 600

    def send(ev, ident, at, sign=True, secret="s" * 40):
        body = json.dumps({"event": ev, "room": {"name": "fcc." + mid}, "participant": {"identity": ident}, "createdAt": at}).encode()
        tok = jwt.encode({"iss": "APItestkey", "sha256": base64.b64encode(hashlib.sha256(body).digest()).decode(), "exp": int(time.time()) + 60},
                         secret, algorithm="HS256")
        return c.post("/api/meetings/events", content=body, headers={"Authorization": tok if sign else "", "Content-Type": "application/webhook+json"})
    assert send("participant_joined", f"u{uid('agent')}", t0, sign=False).status_code == 401
    assert send("participant_joined", f"u{uid('agent')}", t0, secret="x" * 40).status_code == 401
    assert send("participant_joined", f"u{uid('agent')}", t0).json()["result"] == "joined"
    assert send("participant_left", f"u{uid('agent')}", t0 + 300).json()["result"] == "left"
    assert send("participant_joined", f"u{uid('manager')}", t0 + 60).status_code == 200
    assert send("room_finished", "", t0 + 480).json()["result"] == "ended"
    d = m.get(f"/api/meetings/{mid}").json()
    att = {a["name"]: a for a in d["attendance"]}
    ag = next(a for a in d["attendance"] if a["user_id"] == uid("agent"))
    assert ag["attended"] and ag["minutes"] == 5.0 and ag["joins"] == 1
    mg = next(a for a in d["attendance"] if a["user_id"] == uid("manager"))
    assert mg["minutes"] == 7.0 and d["status"] == "ended"
    csv = m.get(f"/api/meetings/{mid}/attendance.csv").text
    assert "attended" in csv.splitlines()[0] and len(csv.splitlines()) == 3
    assert login("agent").get(f"/api/meetings/{mid}/attendance.csv").status_code == 403
    assert att


def test_video_call_rings_and_can_be_declined():
    a = login("agent")
    r = a.post("/api/meetings/call", json={"user_id": uid("supervisor")})
    assert r.status_code == 200, r.text
    mid = r.json()["id"]
    s = login("supervisor")
    assert [c["id"] for c in s.get("/api/meetings/ringing").json()["calls"]] == [mid]
    assert login("manager").post(f"/api/meetings/{mid}/join").json()["error"].startswith("This video call is between")
    assert s.post(f"/api/meetings/{mid}/decline").status_code == 200
    assert s.get("/api/meetings/ringing").json()["calls"] == []
    assert a.get(f"/api/meetings/{mid}").json()["status"] in ("ended", "cancelled")


def test_meetings_switch_audio_only_and_rules():
    with dbm.system_session() as db:
        u = db.scalar(select(User).where(User.username == "agent"))
        e = extmgr.for_user(db, u)
        e.services = {**e.services, "meetings": False}
        db.commit()
    a = login("agent")
    assert a.post("/api/meetings", json={"title": "Mine", "people": []}).status_code == 422
    assert "can't use video" in login("manager").post("/api/meetings", json={"title": "X meeting", "people": [uid("agent")]}).json()["error"]
    with dbm.system_session() as db:
        u = db.scalar(select(User).where(User.username == "agent"))
        e = extmgr.for_user(db, u)
        e.services = {**e.services, "meetings": True}
        db.commit()
    adm = login("admin")
    assert adm.post("/api/meetings/settings", json={"value": {"max_participants": 500}}).status_code == 422
    assert adm.post("/api/meetings/settings", json={"value": {"screen_share": False}}).json()["value"]["screen_share"] is False
    m = login("manager")
    mid = m.post("/api/meetings", json={"title": "No screens", "people": []}).json()["id"]
    tok = jwt.decode(m.post(f"/api/meetings/{mid}/join").json()["token"], "s" * 40, algorithms=["HS256"])
    assert "screen_share" not in tok["video"]["canPublishSources"] and "camera" in tok["video"]["canPublishSources"]
    adm.post("/api/meetings/settings", json={"value": {"screen_share": True}})
    later = (datetime.utcnow() + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M")
    fut = m.post("/api/meetings", json={"title": "Planning", "when": later, "people": [uid("agent")], "waiting_room": False}).json()["id"]
    assert "opens" in login("agent").post(f"/api/meetings/{fut}/join").json()["error"]       # too early
    past = (datetime.utcnow() - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M")
    assert m.post("/api/meetings", json={"title": "Old", "when": past, "people": []}).status_code == 422


def test_turn_credentials_for_phone_and_meetings():
    with dbm.system_session() as db:
        u = db.scalar(select(User).where(User.username == "agent"))
        ts = meetings.turn_servers(u)
    assert ts and ts[0]["urls"][0].startswith("turn:")
    exp, who = ts[0]["username"].split(":")
    assert int(exp) > time.time() and who == f"u{u.id}"
    import hmac
    want = base64.b64encode(hmac.new(b"turn-secret-for-tests", ts[0]["username"].encode(), hashlib.sha1).digest()).decode()
    assert ts[0]["credential"] == want
    cfg = login("agent").get("/api/phone/me").json()
    if cfg.get("mode") == "browser":
        assert any("username" in s for s in cfg["ice_servers"])


def test_events_endpoint_is_local_only_and_tidy():
    with dbm.system_session() as db:
        p = db.scalar(select(MeetingParticipant).where(MeetingParticipant.state == "ringing"))
        n = meetings.tidy(db)
        db.commit()
        assert n >= 0
    r = TestClient(app, raise_server_exceptions=False, client=("203.0.113.9", 5000)).post("/api/meetings/events", content=b"{}")
    assert r.status_code == 403
