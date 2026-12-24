"""Phone system settings: validation, who may change what, the Office role, and the Asterisk files generated from them."""
import os

os.environ.setdefault("CC_DATABASE_URL", "sqlite:///./test_cc.db")
os.environ["CC_DEMO_PASSWORD"] = "Test#Pass1"
os.environ["CC_ADAPTER_URL"] = "http://adapter.test"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app import db as dbm  # noqa: E402
from app import pbx, phone  # noqa: E402
from app.main import app  # noqa: E402
from app.models import AuditLog, User  # noqa: E402
from app.security import hash_password  # noqa: E402

H = {"X-Requested-With": "cc-web"}


@pytest.fixture(scope="module")
def server():
    with TestClient(app) as c:
        yield c


def login(user):
    c = TestClient(app)
    r = c.post("/login", data={"username": user, "password": "Test#Pass1"}, headers=H, follow_redirects=False)
    assert r.status_code in (302, 303), r.text
    return c


def ext_of(name):
    with dbm._Session() as db:
        u = db.scalar(select(User).where(User.username == name))
        return u.id, phone.extension(db, u)


def office_user():
    with dbm._Session() as db:
        u = db.scalar(select(User).where(User.username == "finance.office"))
        if not u:
            u = User(username="finance.office", full_name="Selam Finance", role="office", team="Finance", password_hash=hash_password("Test#Pass1"), active=True)
            db.add(u)
            db.commit()
        return u.id, phone.extension(db, u)


def test_office_role_gets_my_phone_only(server):
    uid, ext = office_user()
    c = login("finance.office")
    assert c.get("/phone").status_code == 200
    assert c.get("/agent", follow_redirects=False).status_code in (403, 303, 302)
    me = c.get("/api/phone/mine", headers=H).json()
    assert me["extension"] == ext and me["can_edit"] is False
    assert c.post("/api/phone/mine", json={"value": {"dnd": True}}, headers=H).status_code == 403   # staff self-service is off
    assert c.post("/api/telephony/dial", json={"target_type": "customer", "value": "C-100001"}, headers=H).status_code == 403


def test_routing_changes_by_manager_not_supervisor(server):
    _, aext = ext_of("agent")
    man, sup = login("manager"), login("supervisor")
    g = [{"number": "2100", "name": "Finance", "strategy": "hunt", "ring_seconds": 15, "team": "Finance", "members": [aext, "(415) 555-0100"],
          "overflow": {"type": "voicemail", "target": "2100"}}]
    r = man.post("/api/pbx/ring_groups", json={"value": g}, headers=H)
    assert r.status_code == 200, r.text
    assert r.json()["value"][0]["members"] == [aext, "+14155550100"]                 # numbers normalised
    assert sup.post("/api/pbx/ring_groups", json={"value": g}, headers=H).status_code == 403
    assert man.post("/api/pbx/features", json={"value": {"park_slots": 10}}, headers=H).status_code == 403   # features: admin only
    assert login("admin").post("/api/pbx/features", json={"value": {"park_slots": 10}}, headers=H).status_code == 200
    with dbm._Session() as db:
        assert db.scalar(select(AuditLog).where(AuditLog.action == "pbx_changed", AuditLog.target == "ring_groups").limit(1))


@pytest.mark.parametrize("bad, why", [
    ([{"number": "1001", "name": "X", "strategy": "ringall", "ring_seconds": 20, "members": ["1001"]}], "2000-6999"),
    ([{"number": "2001", "name": "X", "strategy": "ringall", "ring_seconds": 20, "members": ["1001"]}], "not used elsewhere"),     # 2001 = supervisors' line
    ([{"number": "2200", "name": "X", "strategy": "loud", "ring_seconds": 20, "members": ["1001"]}], "strategy"),
    ([{"number": "2200", "name": "X", "strategy": "ringall", "ring_seconds": 20, "members": ["+18765550100"]}], "+1876 numbers are blocked"),  # Caribbean: toll fraud
    ([{"number": "2200", "name": "X", "strategy": "ringall", "ring_seconds": 20, "members": []}], "nobody"),
])
def test_ring_group_validation(server, bad, why):
    r = login("manager").post("/api/pbx/ring_groups", json={"value": bad}, headers=H)
    assert r.status_code == 422 and why.lower() in r.json().get("error", r.text).lower(), r.text


def test_phone_system_is_admin_and_manager_only(server):
    """Decision 1 (23 Dec 2026): Extensions, Numbers, Queues, Ring and hunt groups, Hours and holidays, Features,
    Blocklist and speed dials are for admin and manager only: page and every API route."""
    uid_o, ext_o = office_user()
    aid, _ = ext_of("agent")
    routes = [("get", "/api/pbx", None), ("post", "/api/pbx/numbers", {"value": []}), ("post", "/api/pbx/queues/CS-English/members", {"members": {}}),
              ("post", "/api/pbx/ring_groups/2100/members", {"members": [ext_o]}), ("post", f"/api/pbx/phones/{uid_o}", {"value": {"dnd": True}}),
              ("post", "/api/pbx/features", {"value": {}}), ("post", "/api/pbx/blocklist", {"value": []}), ("post", "/api/pbx/speed_dials", {"value": []})]
    for role in ("agent", "supervisor", "compliance"):
        c = login(role)
        assert c.get("/pbx").status_code == 403, role
        for verb, url, body in routes:
            r = c.get(url) if verb == "get" else c.post(url, json=body, headers=H)
            assert r.status_code == 403, (role, url, r.status_code)
    for role in ("admin", "manager"):
        c = login(role)
        assert c.get("/pbx").status_code == 200, role
        assert c.get("/api/pbx").status_code == 200, role
    assert login("manager").post(f"/api/pbx/phones/{aid}", json={"value": {"dnd": True}}, headers=H).status_code == 200
    assert login("manager").post(f"/api/pbx/phones/{aid}", json={"value": {"dnd": False}}, headers=H).status_code == 200


def test_personal_settings_validation_and_generation(server):
    aid, aext = ext_of("agent")
    _, sext = ext_of("supervisor")
    adm = login("admin")
    r = adm.post(f"/api/pbx/phones/{aid}", json={"value": {"forward_noanswer": sext, "follow_me": ["4155550123"], "follow_me_after": 10, "voicemail_email": "agent@fastpay.example"}}, headers=H)
    assert r.status_code == 200, r.text
    assert r.json()["settings"]["follow_me"] == ["+14155550123"]
    assert adm.post(f"/api/pbx/phones/{aid}", json={"value": {"forward_always": aext}}, headers=H).status_code == 422   # to itself
    assert adm.post(f"/api/pbx/phones/{aid}", json={"value": {"forward_always": "+18095550100"}}, headers=H).status_code == 422  # Dominican Rep.
    assert adm.post(f"/api/pbx/phones/{aid}", json={"value": {"ringing": 3}}, headers=H).status_code == 422
    with dbm._Session() as db:
        files = pbx.generate(db)
    g = files["fastpay_globals.conf"]
    assert f"CFN_{aext}={sext}" in g and f"FM_{aext}=Local/+14155550123@cc-external" in g and f"FMA_{aext}=10" in g
    # voicemail by email only once it is switched on (Phone system > Features), then with the recording attached
    assert f"{aext} => @@PIN:{aext}@@,Agent Demo,,,attach=no" in files["fastpay_voicemail.conf"]
    assert adm.post("/api/pbx/voicemail_email", json={"value": {"enabled": True}}, headers=H).status_code == 200
    with dbm._Session() as db:
        vm = pbx.generate(db)["fastpay_voicemail.conf"]
    assert f"{aext} => @@PIN:{aext}@@,Agent Demo,agent@fastpay.example,,attach=yes" in vm
    assert adm.post("/api/pbx/voicemail_email", json={"value": {"enabled": False}}, headers=H).status_code == 200
    adm.post(f"/api/pbx/phones/{aid}", json={"value": {"forward_noanswer": "", "follow_me": [], "voicemail_email": ""}}, headers=H)


def test_generated_files_have_no_secrets_and_cover_everything(server, monkeypatch):
    monkeypatch.setenv("CC_TELEPHONY_TOKEN", "tok")
    monkeypatch.setenv("CC_PHONE_SECRET", "0123456789abcdef0123456789abcdef")
    c = TestClient(app)
    assert c.get("/api/telephony/pbx-config").status_code == 401
    b = c.get("/api/telephony/pbx-config", headers={"X-Telephony-Token": "tok"}).json()
    files = b["files"]
    assert set(files) == {"fastpay_pjsip.conf", "fastpay_globals.conf", "fastpay_queues.conf", "fastpay_dialplan.conf", "fastpay_voicemail.conf", "res_parking.conf",
                          "fastpay_voicemail_tenants.conf", "fastpay_geolocation.conf"}
    _, aext = ext_of("agent")
    assert phone.sip_password(aext) not in "".join(files.values())                 # passwords never leave the platform
    assert f"password = @@PW:{aext}@@" in files["fastpay_pjsip.conf"]
    d = files["fastpay_dialplan.conf"]
    for ctx in ("[cc-hours]", "[cc-numbers]", "[cc-staff]", "[cc-features]", "[cc-blocked]", "[cc-queue-in]"):
        assert ctx in d
    assert "exten => 2100,1,NoOp(Ring group Finance - One after another)" in d
    assert "GotoIfTime(*,*,25,dec,Africa/Addis_Ababa?closed)" in d                 # holidays, in the system time zone
    assert f"member => PJSIP/{aext},0,Agent Demo" in files["fastpay_queues.conf"]     # first language = skill level 0
    assert "#include" not in "".join(files.values()) and "#exec" not in "".join(files.values())
    # same settings -> same version (the PBX skips unchanged configurations)
    assert c.get("/api/telephony/pbx-config", headers={"X-Telephony-Token": "tok"}).json()["version"] == b["version"]


def test_queue_skill_levels_and_removal(server):
    _, aext = ext_of("agent")
    man = login("manager")
    r = man.post("/api/pbx/queues/FRAUD/members", json={"members": {aext: 2}}, headers=H)
    assert r.status_code == 200 and r.json()["members"][aext] == 2
    r = man.post("/api/pbx/queues/CS-English/members", json={"members": {aext: "off"}}, headers=H)
    assert aext not in r.json()["members"]
    assert man.post("/api/pbx/queues/FRAUD/members", json={"members": {aext: 12}}, headers=H).status_code == 422
    man.post("/api/pbx/queues/CS-English/members", json={"members": {aext: 0}}, headers=H)


def test_numbers_blocklist_speed_dials(server):
    man = login("manager")
    nums = [{"number": "+18005550100", "name": "Customer line", "open": {"type": "ivr"}, "closed": {"type": "message", "target": "ss-noservice"}},
            {"number": "(415) 555-0177", "name": "Finance direct", "open": {"type": "ring_group", "target": "2100"}, "closed": {"type": "voicemail", "target": "2100"}}]
    r = man.post("/api/pbx/numbers", json={"value": nums}, headers=H)
    assert r.status_code == 200, r.text
    assert r.json()["value"][1]["number"] == "+14155550177"
    assert man.post("/api/pbx/numbers", json={"value": [{"number": "+18005550100", "open": {"type": "queue", "target": "NOPE"}, "closed": {"type": "ivr"}}]}, headers=H).status_code == 422
    assert man.post("/api/pbx/blocklist", json={"value": [{"number": "2025550199", "note": "abusive"}]}, headers=H).json()["value"][0]["number"] == "+12025550199"
    assert man.post("/api/pbx/speed_dials", json={"value": [{"code": "*001", "name": "NOC", "number": "+14155550111"}]}, headers=H).status_code == 200
    assert man.post("/api/pbx/speed_dials", json={"value": [{"code": "99", "name": "x", "number": "+14155550111"}]}, headers=H).status_code == 422
    with dbm._Session() as db:
        d = pbx.generate(db)["fastpay_dialplan.conf"]
    assert "exten => +12025550199,1,Hangup(21)" in d and "exten => *001,1,Goto(from-agents,+14155550111,1)" in d
    assert "[cc-num-1-open]\nexten => s,1,Goto(cc-staff,2100,1)" in d


def test_dial_pad_lists_ring_groups(server):
    d = login("agent").get("/api/telephony/directory", headers=H).json()
    assert any(x["ext"] == "2100" and x["name"] == "Finance" for x in d["departments"])
    assert any(x["ext"] == "2001" for x in d["departments"])
