"""8.10: extension management: records for every staff phone, switches that change the phone system, limits, extra parameters,
versions (compare, restore), templates, import/export, shared numbers, devices and replacing a phone password."""
import os
from datetime import datetime, timedelta

os.environ.setdefault("CC_DATABASE_URL", "sqlite:///./test_cc.db")
os.environ["CC_DEMO_PASSWORD"] = "Test#Pass1"
os.environ["CC_ADAPTER_URL"] = "http://adapter.test"
os.environ.setdefault("CC_TELEPHONY_TOKEN", "tel-token-for-tests-0123456789")
os.environ.pop("CC_AMI_PASSWORD", None)

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import delete, select  # noqa: E402

from app import db as dbm, extmgr, pbx, phone  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Extension, ExtensionTemplate, ExtensionVersion, PhoneDevice, User  # noqa: E402

H = {"X-Requested-With": "cc-web"}
SHARED = ("2901", "2902", "2903", "2904", "2905")


@pytest.fixture(scope="module", autouse=True)
def started():
    with TestClient(app):
        pass
    yield
    with dbm.system_session() as db:
        ids = list(db.scalars(select(Extension.id).where(Extension.number.in_(SHARED))))
        db.execute(delete(ExtensionVersion).where(ExtensionVersion.extension_id.in_(ids)))
        db.execute(delete(Extension).where(Extension.number.in_(SHARED)))
        db.execute(delete(ExtensionTemplate))
        db.execute(delete(PhoneDevice))
        # put the agent's extension back to its defaults
        u = db.scalar(select(User).where(User.username == "agent"))
        e = extmgr.for_user(db, u)
        s, lim = extmgr.defaults(e.category)
        e.services, e.limits, e.params, e.status, e.cred_version = s, lim, {}, "active", 0
        db.commit()


def login(user):
    c = TestClient(app, raise_server_exceptions=False)
    r = c.post("/login", data={"username": user, "password": "Test#Pass1"}, headers=H, follow_redirects=False)
    assert r.status_code in (302, 303) and "error" not in r.headers.get("location", ""), r.headers.get("location")
    c.headers.update(H)
    return c


def agent_ext(db):
    u = db.scalar(select(User).where(User.username == "agent"))
    return u, extmgr.for_user(db, u)


def files(db):
    return pbx.generate(db)


def section(text, ext):
    out, on = [], False
    for line in text.splitlines():
        if line.startswith("["):
            on = line.startswith(f"[{ext}](")
        if on:
            out.append(line)
    return "\n".join(out)


def test_every_staff_phone_has_a_record_with_its_old_number():
    with dbm.system_session() as db:
        extmgr.ensure_all(db)
        db.commit()
        u, e = agent_ext(db)
        assert e.number == phone.extension(db, u) and e.category == "agent" and e.version >= 1
        assert db.scalar(select(ExtensionVersion).where(ExtensionVersion.extension_id == e.id))


def test_switches_change_the_phone_system_and_keep_the_rest():
    a = login("admin")
    with dbm.system_session() as db:
        u, e = agent_ext(db)
        eid, ext = e.id, e.number
    r = a.post(f"/api/extensions/{eid}", json={"value": {"services": {"presence": False, "call_pickup": False, "recording": False, "intercom": False, "video": True}},
                                              "reason": "test"})
    assert r.status_code == 200, r.text
    assert set(r.json()["changed"]) >= {"services.presence", "services.video"}
    with dbm.system_session() as db:
        f = files(db)
        sec = section(f["fastpay_pjsip.conf"], ext)
        assert "allow_subscribe = no" in sec and "named_pickup_group" not in sec and "__CC_NOREC=1" in sec and "CC_NOICM=1" in sec and "vp8" in sec
        assert f"exten => {ext},1" in f["fastpay_dialplan.conf"]                      # still reachable
    r = a.post(f"/api/extensions/{eid}", json={"value": {"status": "disabled"}})
    with dbm.system_session() as db:
        f = files(db)
        assert f"[{ext}](" not in f["fastpay_pjsip.conf"] and db.get(Extension, eid) is not None   # off, not deleted
    a.post(f"/api/extensions/{eid}", json={"value": {"status": "active", "services": {"presence": True, "call_pickup": True, "recording": True,
                                                                                         "intercom": True, "video": False}}})


def test_outside_calls_follow_the_extension():
    from app import dialing_policy
    a = login("admin")
    with dbm.system_session() as db:
        u, e = agent_ext(db)
        eid, ext = e.id, e.number
    assert a.post(f"/api/extensions/{eid}", json={"value": {"services": {"voice_external": False}}}).status_code == 200
    with dbm.system_session() as db:
        d = dialing_policy.decide(db, ext, "+442071234567")
        assert d.get("CC_OUT_OK") in ("0", 0, False, None) or "can't call outside" in str(d)
    assert a.post(f"/api/extensions/{eid}", json={"value": {"services": {"voice_external": True}, "limits": {"outside_calls": "national"}}}).status_code == 200
    with dbm.system_session() as db:
        d = dialing_policy.decide(db, ext, "+442071234567")
        assert "only call numbers in this country" in str(d)
    a.post(f"/api/extensions/{eid}", json={"value": {"limits": {"outside_calls": "international"}}})


def test_dependencies_parameters_and_limits_are_checked():
    a = login("admin")
    with dbm.system_session() as db:
        u, e = agent_ext(db)
        eid, ext = e.id, e.number
    r = a.post(f"/api/extensions/{eid}", json={"value": {"services": {"voice_internal": False, "voice_external": True}}})
    assert r.status_code == 422 and "internal" in r.text
    assert a.post(f"/api/extensions/{eid}", json={"value": {"params": {"sendrpid": "yes"}}}).status_code == 422          # not on the allowed list
    assert a.post(f"/api/extensions/{eid}", json={"value": {"params": {"dtmf_mode": "loud"}}}).status_code == 422
    assert a.post(f"/api/extensions/{eid}", json={"value": {"limits": {"allowed_networks": "10.0.0.0/8 not-a-net"}}}).status_code == 422
    r = a.post(f"/api/extensions/{eid}", json={"value": {"params": {"dtmf_mode": "rfc4733", "rtp_timeout": "60"}, "limits": {"max_devices": 2}}})
    assert r.status_code == 200
    with dbm.system_session() as db:
        sec = section(files(db)["fastpay_pjsip.conf"], ext)
        assert "dtmf_mode = rfc4733" in sec and "rtp_timeout = 60" in sec and "max_contacts = 2" in sec
    r = a.post(f"/api/extensions/{eid}", json={"value": {"params": {"rtp_timeout": ""}}})                                  # remove one only
    assert r.json()["params"] == {"dtmf_mode": "rfc4733"}


def test_versions_compare_and_restore_exactly():
    a = login("admin")
    with dbm.system_session() as db:
        u, e = agent_ext(db)
        eid = e.id
    v0 = a.get(f"/api/extensions/{eid}").json()["version"]
    a.post(f"/api/extensions/{eid}", json={"value": {"params": {"language": "am"}, "location": "Bole office"}})
    cur = a.get(f"/api/extensions/{eid}").json()
    diff = a.get(f"/api/extensions/{eid}/compare?a={v0}&b={cur['version']}").json()["differences"]
    assert {"params.language", "location"} <= {d["field"] for d in diff}
    r = a.post(f"/api/extensions/{eid}/restore", json={"version": v0})
    assert r.status_code == 200 and "language" not in r.json()["params"] and r.json()["location"] in (None, "")
    assert r.json()["version"] == cur["version"] + 1                                  # a restore is itself a new version


def test_templates_apply_to_many_and_report_refusals():
    a = login("admin")
    with dbm.system_session() as db:
        u, e = agent_ext(db)
        eid = e.id
    a.post(f"/api/extensions/{eid}", json={"value": {"params": {"dtmf_mode": "auto"}}})
    t = a.post("/api/extensions/templates", json={"from_id": eid, "name": "Agents standard"}).json()
    r = a.post(f"/api/extensions/templates/{t['id']}/apply", json={"category": "agent", "parts": ["params"]})
    assert r.status_code == 200 and len(r.json()["applied"]) >= 1
    assert a.post(f"/api/extensions/templates/{t['id']}/apply", json={}).status_code == 422


def test_shared_numbers_department_room_virtual():
    a = login("admin")
    with dbm.system_session() as db:
        u, e = agent_ext(db)
        ext = e.number
    assert a.post("/api/extensions", json={"number": "1500", "category": "department", "name": "x", "targets": [ext]}).status_code == 422   # staff range
    assert a.post("/api/extensions", json={"number": "2901", "category": "department", "name": "Remittance desk", "targets": []}).status_code == 422
    r = a.post("/api/extensions", json={"number": "2901", "category": "department", "name": "Remittance desk", "targets": [ext], "department": "Operations"})
    assert r.status_code == 200, r.text
    assert a.post("/api/extensions", json={"number": "2902", "category": "conference_room", "name": "Board room"}).status_code == 200
    assert a.post("/api/extensions", json={"number": "2903", "category": "virtual", "name": "Old helpdesk", "targets": ["2901"]}).status_code == 200
    assert a.post("/api/extensions", json={"number": "2901", "category": "reception", "name": "dup", "targets": [ext]}).status_code == 422
    with dbm.system_session() as db:
        dp = files(db)["fastpay_dialplan.conf"]
        assert f"exten => 2901,1" in dp and f"Dial(PJSIP/{ext},30,tT)" in dp
        assert "ConfBridge(" in dp.split("exten => 2902,1")[1].split("exten =>")[0] + dp.split("exten => 2902,1")[1][:300]
        assert "Goto(2901,1)" in dp


def test_export_and_import_check_everything_first():
    a = login("admin")
    csv = a.get("/api/extensions.csv")
    assert csv.status_code == 200 and csv.text.startswith("number,category,name")
    bad = "number,category,name,targets\n2904,department,Claims,\n2905,laptop,Nope,\n"
    r = a.post("/api/extensions/import?apply=true", files={"file": ("x.csv", bad, "text/csv")}).json()
    assert r["ok"] is False and len(r["errors"]) == 2
    with dbm.system_session() as db:
        assert not db.scalar(select(Extension).where(Extension.number == "2904"))
        u, e = agent_ext(db)
        ext = e.number
    good = f"number,category,name,targets\n2904,department,Claims,{ext}\n"
    assert a.post("/api/extensions/import", files={"file": ("x.csv", good, "text/csv")}).json()["would_create"] == 1
    r = a.post("/api/extensions/import?apply=true", files={"file": ("x.csv", good, "text/csv")}).json()
    assert r["ok"] and r["created"] == 1


def test_device_approval_networks_and_password_replacement(monkeypatch):
    monkeypatch.setenv("CC_PHONE_SECRET", "s" * 32)
    a, ag = login("admin"), login("agent")
    with dbm.system_session() as db:
        u, e = agent_ext(db)
        eid, ext = e.id, e.number
        db.execute(delete(PhoneDevice).where(PhoneDevice.extension == ext))
        u.phone_type = "browser"
        db.commit()
    a.post(f"/api/extensions/{eid}", json={"value": {"limits": {"device_approval": True}}})
    r = ag.get("/api/phone/me").json()
    assert r["mode"] == "none" and "approval" in r["reason"]
    dev = a.get(f"/api/extensions/{eid}").json()["devices"][0]
    assert dev["status"] == "pending"
    assert a.post(f"/api/extensions/devices/{dev['id']}", json={"action": "approve"}).json()["status"] == "approved"
    r = ag.get("/api/phone/me").json()
    assert r["mode"] == "browser" and r["password"] == phone.sip_password(ext)
    old = r["password"]
    r = a.post(f"/api/extensions/{eid}/revoke-password", json={"reason": "lost laptop"})
    assert r.status_code == 200 and r.json()["credentials_replaced"] == 1
    with dbm.system_session() as db:
        assert f"password = @@PW:{ext}:1@@" in section(files(db)["fastpay_pjsip.conf"], ext)
    assert ag.get("/api/phone/me").json()["mode"] == "none"                         # this browser was revoked with the password
    dev = a.get(f"/api/extensions/{eid}").json()["devices"][0]
    a.post(f"/api/extensions/devices/{dev['id']}", json={"action": "approve"})
    r = ag.get("/api/phone/me").json()
    assert r["mode"] == "browser" and r["password"] != old and r["password"] == phone.sip_password(ext, 1)
    a.post(f"/api/extensions/{eid}", json={"value": {"limits": {"allowed_networks": "10.99.0.0/16", "device_approval": False}}})
    r = ag.get("/api/phone/me").json()
    assert r["mode"] == "none" and "office network" in r["reason"]
    a.post(f"/api/extensions/{eid}", json={"value": {"limits": {"allowed_networks": ""}}})


def test_temporary_extensions_switch_off_by_themselves():
    a = login("admin")
    e = a.post("/api/extensions", json={"number": "2905", "category": "virtual", "name": "Campaign line", "targets": ["2901"],
                                        "valid_until": (datetime.utcnow() - timedelta(hours=1)).isoformat(timespec="minutes")}).json()
    with dbm.system_session() as db:
        assert "2905" in extmgr.expire_temporary(db)
        db.commit()
        assert db.get(Extension, e["id"]).status == "disabled"


def test_who_may_see_and_change_extensions():
    sup, ag = login("supervisor"), login("agent")
    assert sup.get("/api/extensions").status_code == 200 and sup.get("/extensions").status_code == 200
    eid = sup.get("/api/extensions").json()["extensions"][0]["id"]
    assert sup.post(f"/api/extensions/{eid}", json={"value": {"notes": "x"}}).status_code == 403
    assert ag.get("/api/extensions").status_code == 403
