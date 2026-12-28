"""8.4.8: queue options, switchboard and wallboard data, pause reasons, supervisor-agent chat, the activity report, admin
control centre, SMTP connection test and pause, Cancel buttons and GMT labels."""
import io
import os

os.environ.setdefault("CC_DATABASE_URL", "sqlite:///./test_cc.db")
os.environ["CC_DEMO_PASSWORD"] = "Test#Pass1"
os.environ["CC_ADAPTER_URL"] = "http://adapter.test"
os.environ.setdefault("CC_TELEPHONY_TOKEN", "tel-token-for-tests-0123456789")
os.environ.pop("CC_AMI_PASSWORD", None)                  # no phone system here: the boards come from platform records

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import pbx  # noqa: E402
from app.main import app  # noqa: E402

H = {"X-Requested-With": "cc-web"}


@pytest.fixture(scope="module", autouse=True)
def started():
    with TestClient(app):
        pass


def login(user):
    c = TestClient(app)
    r = c.post("/login", data={"username": user, "password": "Test#Pass1"}, headers=H, follow_redirects=False)
    assert r.status_code in (302, 303), r.text
    c.headers.update(H)
    return c


def test_queue_options_generate_asterisk_config():
    q = pbx.queue_defaults({"name": "CS-French", "strategy": "rrordered", "ring_seconds": 15, "wrapup_seconds": 10, "max_wait_seconds": 240,
                            "periodic_seconds": 60, "timeout_destination": {"type": "voicemail", "target": "9000"}, "ring_instead": True,
                            "cid_prefix": "FR:", "record": True, "failover_enabled": True, "empty_failover": True, "max_callers": 12, "weight": 3,
                            "service_level_seconds": 20, "join_announcement": "cc-queue-welcome", "agent_announce": "cc-agent-queue-call", "music": "fastpay"})
    conf = "\n".join(pbx.queue_conf(q, "CS-French"))
    for line in ("strategy = rrordered", "maxlen = 12", "weight = 3", "servicelevel = 20", "musicclass = fastpay", "announce = cc-agent-queue-call",
                 "joinempty = paused,unavailable,invalid,unknown"):
        assert line in conf
    dp = "\n".join(pbx.qopts_lines(q, "CS-French", ""))
    assert "CC_QOPT=tcr" in dp and "FR: ${CALLERID(name)}" in dp and "cc-vip" in dp and "cc-record" in dp and "CC_QWAIT=240" in dp
    assert "Playback(cc-queue-welcome)" in dp
    assert set(pbx.QUEUE_STRATEGIES) >= {"ringall", "rrordered", "fewestcalls", "random", "rrmemory"}


def test_queue_options_saved_validated_and_vip():
    a = login("admin")
    d = a.get("/api/pbx").json()
    qs = d["config"]["queues"]
    qs[0].update({"ring_instead": True, "cid_prefix": "EN:", "join_announcement": "../etc/passwd"})
    assert a.post("/api/pbx/queues", json={"value": qs}).status_code == 422          # sound names only
    qs[0]["join_announcement"] = "cc-queue-welcome"
    r = a.post("/api/pbx/queues", json={"value": qs})
    assert r.status_code == 200 and r.json()["value"][0]["cid_prefix"] == "EN:"
    r = a.post("/api/pbx/vip", json={"value": [{"number": "+251911234567", "name": "Abebe K."}]})
    assert r.status_code == 200
    files = a.get("/api/telephony/pbx-config", headers={"X-Telephony-Token": os.environ["CC_TELEPHONY_TOKEN"]}).json()
    dp = files["files"]["fastpay_dialplan.conf"] if "files" in files else files["fastpay_dialplan.conf"]
    assert "[cc-qopts]" in dp and "[cc-vip]" in dp and "+251911234567" in dp and "[cc-qfail]" in dp
    assert "sounds" in d["options"] and "cc-queue-welcome" in d["options"]["sounds"]


def test_switchboard_pause_chat_and_wallboard():
    s = login("supervisor")
    d = s.get("/api/switchboard").json()
    assert d["source"] == "records" and d["queues"] and d["agents"] and "pause_reasons" in d
    agent = next(a for a in d["agents"] if a["name"] == "Agent Demo")
    r = s.post(f"/api/switchboard/agents/{agent['id']}/pause", json={"reason": "Lunch"})
    assert r.status_code == 200 and r.json()["status"] == "break"
    a2 = next(a for a in s.get("/api/switchboard").json()["agents"] if a["id"] == agent["id"])
    assert a2["reason"] == "Lunch" and a2["since"] is not None
    assert s.post(f"/api/switchboard/agents/{agent['id']}/resume", json={}).json()["status"] == "available"
    assert s.post("/api/switchboard/monitor", json={"ext": agent["ext"], "mode": "barge"}).json()["dial"] == "*223" + agent["ext"]
    assert s.post("/api/switchboard/monitor", json={"ext": agent["ext"], "mode": "spy"}).status_code == 422
    # adding a dynamic agent needs the phone system; for good goes into the configuration
    assert s.post("/api/switchboard/queues/CS-French/members", json={"ext": agent["ext"], "penalty": 1}).status_code == 503
    assert s.post("/api/switchboard/queues/CS-French/members", json={"ext": agent["ext"], "penalty": 1, "permanent": True}).status_code == 200
    # chat both ways, unread counts, CSV
    assert s.post(f"/api/chat/thread/{agent['id']}", json={"body": "=Take the next call"}).status_code == 200
    ag = login("agent")
    if True:
        m = ag.get("/api/chat/mine").json()
        assert m["unread"] >= 1 and m["messages"][-1]["body"] == "=Take the next call"
        assert ag.post("/api/chat/mine", json={"body": "OK"}).status_code == 200
        assert s.get("/api/switchboard").json()["unread"].get(str(agent["id"])) == 1
        assert ag.get("/api/switchboard").status_code == 403 and ag.get("/wallboard").status_code == 403
    csv = s.get("/api/chat/export.csv").text
    assert "'=Take the next call" in csv                                                  # a spreadsheet won't run it as a formula
    assert s.get("/wallboard").status_code == 200 and s.get("/switchboard").status_code == 200


def test_pause_reasons_editable_by_manager():
    m = login("manager")
    assert m.post("/api/switchboard/pause-reasons", json={"reasons": ["Lunch", " Team  huddle ", "Lunch", ""]}).json()["pause_reasons"] == ["Lunch", "Team huddle"]
    assert login("supervisor").post("/api/switchboard/pause-reasons", json={"reasons": ["x"]}).status_code == 403


def test_activity_report_run_export_share():
    s = login("manager")
    r = s.get("/api/reports/activity?from=2026-01-01&to=2026-12-31")
    assert r.status_code == 200
    j = r.json()
    assert {x["id"] for x in j["sections"]} == {"queues", "agents", "callbacks", "hourly", "daily", "calls", "outbound", "messaging", "cases", "supervision"}
    assert "Calls offered" in j["summary"]
    for f, magic in (("xlsx", b"PK"), ("pdf", b"%PDF"), ("csv", b"\xef\xbb\xbf"), ("json", b"{")):
        x = s.get(f"/api/reports/activity/export?format={f}&from=2026-12-01&to=2026-12-31&sections=queues,agents,hourly")
        assert x.status_code == 200 and x.content.startswith(magic), f
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(s.get("/api/reports/activity/export?format=xlsx&from=2026-12-01&to=2026-12-31").content))
    assert len(wb.sheetnames) == 10
    assert s.get("/api/reports/activity?from=2025-01-01&to=2026-12-31").status_code == 422     # over a year
    sh = s.post("/api/reports/activity/share", json={"params": {"from": "2026-12-20", "to": "2026-12-24", "queues": ["CS-English"]}, "days": 3}).json()
    tok = sh["path"].split("r=")[1]
    assert s.get("/api/reports/activity/shared", params={"r": tok}).json()["params"]["queues"] == ["CS-English"]
    assert s.get("/api/reports/activity/shared", params={"r": tok + "x"}).status_code == 404
    assert login("agent").get("/api/reports/activity").status_code == 403


def test_admin_overview_and_email_check():
    a = login("admin")
    o = a.get("/api/admin/overview").json()
    assert len(o["checks"]) >= 8 and all(c["href"] for c in o["checks"]) and "live" in o
    assert login("manager").get("/api/admin/overview").status_code == 403
    r = a.post("/api/system/email/check").json()
    assert r["ok"] is False and r["detail"]
    v = a.get("/api/system/email").json()["config"]
    assert a.post("/api/system/email", json={"value": {"send_pause_seconds": 99}}).status_code == 422
    assert a.post("/api/system/email", json={"value": {"send_pause_seconds": 2}}).json()["config"]["send_pause_seconds"] == 2
    assert v is not None


def test_cancel_buttons_and_gmt():
    from pathlib import Path
    web = Path(__file__).resolve().parents[1] / "web"
    nav = (web / "nav.js").read_text()
    assert "cc-cancel" in nav and "'/pbx'" in nav and "'/settings'" in nav
    assert "cc-cancel" in (web / "pbx.html").read_text()
    st = (web / "settings.html").read_text()
    assert "GMT${S.utc_offset" in st and "Email server (SMTP)" in st and "Test connection" in st and "Pause between each email" in st
    from app import regional
    assert "replace('GMT','UTC')" not in regional.TIME_JS
