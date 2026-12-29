"""8.6.3 audit fixes: call recordings in the platform (find, play, download, access, audit, keep rule), trunk groups with
in-order / take-turns / least-busy sharing, queue and hourly reports, one number in one organisation, AI-used flag."""
import os
from datetime import datetime, timedelta
from pathlib import Path

os.environ.setdefault("CC_DATABASE_URL", "sqlite:///./test_cc.db")
os.environ["CC_DEMO_PASSWORD"] = "Test#Pass1"
os.environ["CC_ADAPTER_URL"] = "http://adapter.test"
os.environ.setdefault("CC_TELEPHONY_TOKEN", "tel-token-for-tests-0123456789")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import delete, select  # noqa: E402

from app import db as dbm  # noqa: E402
from app import dialing_policy as dp  # noqa: E402
from app.main import app  # noqa: E402
from app.models import AuditLog, Call, OutboundCall, User  # noqa: E402
from app.phone import extension  # noqa: E402

H = {"X-Requested-With": "cc-web"}
SECRET = "0123456789abcdef0123456789abcdef"
T1 = dict(name="Group A", provider="generic", host="203.0.113.21", port=5060, transport="udp", media="rtp", auth="ip", signalling_ips=["203.0.113.21"],
          codecs=["alaw"], prefixes=["+44"])
T2 = dict(name="Group B", provider="generic", host="203.0.113.22", port=5060, transport="udp", media="rtp", auth="ip", signalling_ips=["203.0.113.22"],
          codecs=["alaw"], prefixes=["+44"])


@pytest.fixture(scope="module", autouse=True)
def started():
    with TestClient(app):
        pass


@pytest.fixture(autouse=True)
def secret(monkeypatch):
    monkeypatch.setenv("CC_PHONE_SECRET", SECRET)


def login(user):
    c = TestClient(app)
    r = c.post("/login", data={"username": user, "password": "Test#Pass1"}, headers=H, follow_redirects=False)
    assert r.status_code in (302, 303), r.text
    c.headers.update(H)
    return c


@pytest.fixture
def recdir(tmp_path, monkeypatch):
    monkeypatch.setenv("CC_RECORDINGS_DIR", str(tmp_path))
    return tmp_path


def _hangup(uid, rec, agent=True, t0=None):
    from app.telephony import ingest_pbx_hangup
    with dbm.system_session("fastpay") as db:
        u = db.scalar(select(User).where(User.username == "agent"))
        t0 = t0 or int(datetime.utcnow().timestamp()) - 120
        facts = {"uniqueid": uid, "direction": "in", "caller": "+251911863863", "queue": "CS-English", "t0": t0, "qstart": t0 + 20, "holdtime": 12,
                 "end": t0 + 110, "recording": rec}
        if agent:
            facts["agent_ext"] = extension(db, u)
        c = ingest_pbx_hangup(db, facts)
        db.commit()
        return c.id


def test_recording_is_kept_listed_played_and_audited(recdir):
    day = datetime.utcnow().strftime("%Y/%m/%d")
    (recdir / day).mkdir(parents=True)
    (recdir / day / "863.1.wav").write_bytes(b"RIFF" + b"\0" * 400)
    cid = _hangup("863.1", f"{day}/863.1.wav")
    bad = _hangup("863.2", "../../etc/passwd")
    with dbm.system_session("fastpay") as db:
        assert db.get(Call, cid).recording == f"{day}/863.1.wav" and db.get(Call, cid).caller == "+251911863863"
        assert db.get(Call, bad).recording is None                               # never a path from outside
    sup = login("supervisor")
    r = sup.get("/api/calls?q=863.1").json()
    row = next(x for x in r["rows"] if x["call_id"] == "863.1")
    assert row["recording"] == "ready" and row["can_play"] and row["agent"] and "•••" in row["number"]
    assert not r["can_download"]
    a = sup.get(f"/api/calls/{cid}/recording")
    assert a.status_code == 200 and a.headers["content-type"].startswith("audio/") and a.content.startswith(b"RIFF")
    assert sup.get(f"/api/calls/{cid}/recording?download=true").status_code == 403
    m = login("manager")
    d = m.get(f"/api/calls/{cid}/recording?download=true")
    assert d.status_code == 200 and "attachment" in d.headers["content-disposition"]
    assert m.get("/api/calls?q=+251911863863").json()["rows"][0]["number"] == "+251911863863"   # managers see the full number
    ag = login("agent")
    assert ag.get(f"/api/calls/{cid}/recording").status_code == 403                # agents: only if allowed
    mine = ag.get("/api/calls").json()
    assert mine["own_only"] and all(not x["can_play"] for x in mine["rows"])
    adm = login("admin")
    assert adm.post("/api/recordings/settings", json={"value": {"agents_hear_own": True, "listen_roles": ["supervisor", "manager", "admin"],
                                                                "download_roles": ["manager"], "keep_days": 400}}).status_code == 200
    assert ag.get(f"/api/calls/{cid}/recording").status_code == 200
    s = adm.get("/api/recordings/settings").json()
    assert s["keep_days"] == 400 and "compliance" in s["listen_roles"]                  # compliance can always listen
    assert adm.post("/api/recordings/settings", json={"value": {"keep_days": 99999}}).status_code == 422
    with dbm.system_session("fastpay") as db:
        acts = [a.action for a in db.scalars(select(AuditLog).where(AuditLog.target == "call 863.1"))]
        assert "recording_played" in acts and "recording_downloaded" in acts
    adm.post("/api/recordings/settings", json={"value": {"agents_hear_own": False, "listen_roles": ["supervisor", "manager", "admin"],
                                                         "download_roles": ["manager", "admin", "compliance"], "keep_days": 365}})
    assert login("supervisor").get("/calls", headers={"accept": "text/html"}).status_code == 200


def test_keep_rule_deletes_old_recordings(recdir):
    from app import recordings, settings_store
    old = datetime.utcnow() - timedelta(days=40)
    day = old.strftime("%Y/%m/%d")
    (recdir / day).mkdir(parents=True)
    f = recdir / day / "863.9.wav"
    f.write_bytes(b"RIFF....")
    cid = _hangup("863.9", f"{day}/863.9.wav", t0=int(old.timestamp()))
    with dbm.system_session("fastpay") as db:
        settings_store.put(db, "telephony", {"recording_retention_days": 30}, "test")
        out = recordings.purge(db)
        db.commit()
        assert out["deleted"] >= 1 and not f.exists() and db.get(Call, cid).recording_purged_at
        settings_store.put(db, "telephony", {"recording_retention_days": 365}, "test")
        db.commit()
    r = login("supervisor").get(f"/api/calls/{cid}/recording")
    assert r.status_code == 404 and "keep-recordings rule" in r.json()["error"]


def test_trunk_groups_share_calls():
    adm = login("admin")
    for t in (T1, T2):
        if not any(x["name"] == t["name"] for x in adm.get("/api/pbx/trunks").json()["trunks"]):
            assert adm.post("/api/pbx/trunks", json={"value": t}).status_code == 200
    d = adm.get("/api/pbx/dialing").json()
    ids = [t["id"] for t in d["all_trunks"] if t["name"] in ("Group A", "Group B")]
    dests = [x for x in d["destinations"] if x["prefix"] != "+44"] + [{"prefix": "+44", "name": "United Kingdom", "enabled": True, "group": "uk"}]
    base = {"home_country": d["home_country"], "blocked_prefixes": d["blocked_prefixes"], "max_outbound_calls": 0, "all_countries": False}
    bad = adm.post("/api/pbx/dialing", json={"value": {**base, "destinations": dests, "trunk_groups": [{"id": "uk", "name": "UK", "strategy": "round_robin", "trunks": []}]}})
    assert bad.status_code == 422 and "tick at least one carrier" in bad.json()["error"]
    r = adm.post("/api/pbx/dialing", json={"value": {**base, "destinations": dests,
                                                     "trunk_groups": [{"id": "uk", "name": "UK", "strategy": "round_robin", "trunks": ids}]}})
    assert r.status_code == 200, r.text
    assert next(x for x in r.json()["destinations"] if x["prefix"] == "+44")["group"] == "uk"
    with dbm.system_session("fastpay") as db:
        db.execute(delete(OutboundCall))
        db.commit()
        ext = extension(db, db.scalar(select(User).where(User.username == "agent")))
        firsts = []
        for i in range(4):
            x = dp.decide(db, ext, "+442079460000", uniqueid=f"g-{i}")
            assert x["CC_OUT_OK"] == "1", x
            firsts.append(x["CC_OUT_TRUNK_1"])
            assert x["CC_OUT_N"] == "2"
            db.execute(delete(OutboundCall))
            db.commit()
        assert firsts[0] != firsts[1] and firsts[0] == firsts[2]                    # take turns
    chk = adm.get("/api/pbx/route-check?number=%2B442079460000").json()
    assert chk["ok"] and "trunk group 'UK'" in chk["detail"]
    # least busy: the carrier with a live call goes second
    adm.post("/api/pbx/dialing", json={"value": {**base, "destinations": dests, "trunk_groups": [{"id": "uk", "name": "UK", "strategy": "least_busy", "trunks": ids}]}})
    with dbm.system_session("fastpay") as db:
        names = {t["id"]: t["name"] for t in adm.get("/api/pbx/dialing").json()["all_trunks"]}
        db.add(OutboundCall(uniqueid="live-1", number="+442079460001", status="live", carrier=names[ids[0]], started_at=datetime.utcnow()))
        db.commit()
        x = dp.decide(db, ext, "+442079460000", uniqueid="g-9")
        assert x["CC_OUT_TRUNK_1"].endswith(ids[1].replace("-", "")) or names[ids[1]].lower().replace(" ", "") in x["CC_OUT_TRUNK_1"]
        db.execute(delete(OutboundCall))
        db.commit()
    adm.post("/api/pbx/dialing", json={"value": {**base, "destinations": [x for x in d["destinations"] if x["prefix"] != "+44"], "trunk_groups": []}})
    for t in adm.get("/api/pbx/trunks").json()["trunks"]:
        if t["name"] in ("Group A", "Group B"):
            adm.delete(f"/api/pbx/trunks/{t['id']}")


def test_queue_and_hourly_reports():
    m = login("manager")
    q = m.get("/api/reports/cc_queues").json()
    assert q["rows"] and {"queue", "sl", "abandon_rate", "max_wait_s"} <= set(q["rows"][0])
    h = m.get("/api/reports/cc_hourly").json()
    assert h["rows"] and h["summary"]["Busiest hour"]
    assert m.get("/api/reports/cc_queues.csv").status_code == 200


def test_ai_used_only_when_the_ai_took_the_call():
    from app.fastagi import _ai_after
    with dbm.system_session("fastpay") as db:
        assert _ai_after(db, None)["CC_AI_USED"] == ""


def test_one_number_one_organisation():
    from app import pbx, settings_store
    from app.models import Setting
    with dbm.system_session("fastpay") as db:
        mine = [n["number"] for n in settings_store.get(db, "pbx").get("numbers") or []]
    if not mine:
        pytest.skip("no numbers in the demo")
    with dbm.system_session() as db:
        row = db.scalar(select(Setting).where(Setting.key == "pbx", Setting.tenant_id == "t863"))
        if row is None:
            db.add(Setting(tenant_id="t863", key="pbx", value={"numbers": [{"number": mine[0]}]}, updated_by="test"))
            db.commit()
    with dbm.system_session("fastpay") as db:
        assert pbx._number_owner(db, mine[0]) == "t863"
        assert pbx._number_owner(db, "+15550009999") is None
    with dbm.system_session() as db:
        db.execute(delete(Setting).where(Setting.tenant_id == "t863"))
        db.commit()
