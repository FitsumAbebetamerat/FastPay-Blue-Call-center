"""8.4.7: calling policy (rules, limits, budgets, cut-off, alerts), emergency calling, and every tenant in one phone-system bundle."""
import os
from datetime import datetime, timedelta

os.environ.setdefault("CC_DATABASE_URL", "sqlite:///./test_cc.db")
os.environ["CC_DEMO_PASSWORD"] = "Test#Pass1"
os.environ["CC_ADAPTER_URL"] = "http://adapter.test"
os.environ.setdefault("CC_TELEPHONY_TOKEN", "tel-token-for-tests-0123456789")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import delete, select  # noqa: E402

from app import db as dbm  # noqa: E402
from app import dialing_policy as dp  # noqa: E402
from app import pbx, settings_store  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Notice, OutboundCall, Tenant, User  # noqa: E402
from app.phone import extension  # noqa: E402
from app.security import hash_password  # noqa: E402

H = {"X-Requested-With": "cc-web"}
TOK = {"X-Telephony-Token": os.environ["CC_TELEPHONY_TOKEN"]}
ET = {"name": "Ethio Telecom", "host": "192.0.2.51", "port": 5070, "transport": "udp", "auth": "ip", "media": "rtp", "country": "ET",
      "prefixes": ["+251"], "number_format": "national", "enabled": True, "inbound": True, "outbound": True, "codecs": ["alaw", "ulaw"],
      "caller_id": "+251116180000", "signalling_ips": ["192.0.2.51/32"]}


@pytest.fixture(scope="module", autouse=True)
def started():
    with TestClient(app):
        pass


def login(user):
    c = TestClient(app)
    r = c.post("/login", data={"username": user, "password": "Test#Pass1"}, headers=H, follow_redirects=False)
    assert r.status_code in (302, 303), r.text
    return c


@pytest.fixture(scope="module")
def setup():
    adm = login("admin")
    tl = adm.get("/api/pbx/trunks").json()
    if not any(t["name"] == "Ethio Telecom" for t in tl.get("trunks", [])):
        r = adm.post("/api/pbx/trunks", json={"value": ET}, headers=H)
        assert r.status_code == 200, r.text
    d = adm.get("/api/pbx/dialing").json()
    dests = [x for x in d["destinations"] if x["prefix"] != "+251"] + [{"prefix": "+251", "name": "Ethiopia", "enabled": True}]
    r = adm.post("/api/pbx/dialing", json={"value": {"home_country": "ET", "destinations": dests, "blocked_prefixes": ["+1900", "+1876"],
                                                      "max_outbound_calls": 20, "all_countries": False}}, headers=H)
    assert r.status_code == 200, r.text
    with dbm.system_session("fastpay") as db:
        ext = extension(db, db.scalar(select(User).where(User.username == "agent")))
        db.execute(delete(OutboundCall))
        db.execute(delete(Notice))
        db.commit()
    return {"adm": adm, "ext": ext}


def _policy(adm, **kw):
    body = {"policy": {"rules": kw.get("rules", {}), "limits": kw.get("limits", []), "alert_pct": 80, "email_alerts": True},
            "rates": {"default_per_min": 0.02, "increment_s": 1, "list": [{"prefix": "+251", "per_min": 0.10, "name": "Ethiopia"}]}}
    r = adm.post("/api/admin/calling-policy", json=body, headers=H)
    assert r.status_code == 200, r.text
    return r.json()


def test_limits_concurrency_cost_and_check(setup):
    adm, ext = setup["adm"], setup["ext"]
    _policy(adm, limits=[{"scope": "tenant", "target": "*", "daily_budget": 5},
                         {"scope": "user", "target": "agent", "max_call_minutes": 10, "max_concurrent": 1}])
    with dbm.system_session("fastpay") as db:
        d = dp.decide(db, ext, "0911234567", uniqueid="u-1", channel="PJSIP/1001-0001")
        assert d["CC_OUT_OK"] == "1" and d["CC_OUT_LIMIT"] == "600000" and "longest call" in d["CC_OUT_WHY"]
        assert d["CC_OUT_DIAL_1"].endswith("0911234567@trunk_ethiotelecom")
        db.commit()
        busy = dp.decide(db, ext, "0911234568", uniqueid="u-2")
        assert busy["CC_OUT_OK"] == "0" and "already going" in busy["CC_OUT_REASON"]
        oc = dp.ended(db, "u-1", 120)
        assert oc.cost == pytest.approx(0.2) and oc.status == "ended"
        db.commit()
    r = adm.get("/api/admin/calling-policy/check", params={"number": "+251911234567", "username": "agent"}).json()
    assert r["ok"] and "10 min" in r["detail"]
    with dbm.system_session("fastpay") as db:
        assert db.scalar(select(OutboundCall).where(OutboundCall.status == "live")) is None    # the check left nothing behind
    assert login("agent").get("/api/admin/calling-policy").status_code == 403
    bad = adm.post("/api/admin/calling-policy", json={"policy": {"limits": [{"scope": "galaxy"}]}}, headers=H)
    assert bad.status_code == 422


def test_budget_warning_used_up_and_cut(setup):
    adm, ext = setup["adm"], setup["ext"]
    _policy(adm, limits=[{"scope": "tenant", "target": "*", "daily_budget": 5}])
    now = datetime.utcnow()
    with dbm.system_session("fastpay") as db:
        db.execute(delete(OutboundCall))
        db.add(OutboundCall(uniqueid="old-1", username="agent", role="agent", number="+251911000000", country="ET", rate_per_min=0.1,
                            status="ended", cost=4.2, started_at=now - timedelta(minutes=5), ended_at=now))
        db.commit()
        out = dp.check_budgets(db, cut=lambda ch: True)
        assert out["notices"] == 1 and out["calls_cut"] == 0
        n = db.scalar(select(Notice).where(Notice.kind == "budget"))
        assert n.severity == "warning" and "80%" in n.title
        d = dp.decide(db, ext, "0911234567", uniqueid="u-3", channel="PJSIP/1001-0003")      # 0.8 left at 0.10/min = 8 min
        assert d["CC_OUT_OK"] == "1" and 470 <= int(d["CC_OUT_LIMIT"]) // 1000 <= 480 and "daily budget" in d["CC_OUT_WHY"]
        db.commit()
        db.add(OutboundCall(uniqueid="old-2", username="agent", number="+251911000001", country="ET", rate_per_min=0.1, status="ended",
                            cost=1.0, started_at=now - timedelta(minutes=2), ended_at=now))
        db.commit()
        cut = []
        out = dp.check_budgets(db, cut=lambda ch: cut.append(ch) or True)
        db.commit()
        assert cut == ["PJSIP/1001-0003"] and out["calls_cut"] == 1
        assert db.scalar(select(OutboundCall).where(OutboundCall.uniqueid == "u-3")).status == "cut"
        crit = db.scalar(select(Notice).where(Notice.kind == "budget", Notice.severity == "critical"))
        assert crit and "used up" in crit.title
        refused = dp.decide(db, ext, "0911234567", uniqueid="u-4")
        assert refused["CC_OUT_OK"] == "0" and "used up" in refused["CC_OUT_REASON"]
        db.commit()
    sp = adm.get("/api/workspace/spend").json()
    assert sp["today"] >= 5.2 and sp["budgets"][0]["pct"] >= 100
    assert login("supervisor").get("/api/workspace/notices").json()["notices"]
    with dbm.system_session("fastpay") as db:
        db.execute(delete(OutboundCall))
        db.commit()


def test_rules_by_role_department_and_person(setup):
    adm, ext = setup["adm"], setup["ext"]
    _policy(adm, rules={"role": {"agent": {"allow": [], "block": ["+2519"]}}})
    with dbm.system_session("fastpay") as db:
        r = dp.decide(db, ext, "+251911234567")
        assert r["CC_OUT_OK"] == "0" and "+2519" in r["CC_OUT_REASON"] and "role agent" in r["CC_OUT_REASON"]
        assert dp.decide(db, ext, "+251116180001")["CC_OUT_OK"] == "1"
        db.rollback()
    _policy(adm, rules={"user": {"agent": {"allow": ["+1"], "block": []}}})
    with dbm.system_session("fastpay") as db:
        r = dp.decide(db, ext, "+251116180001")
        assert r["CC_OUT_OK"] == "0" and "Only +1" in r["CC_OUT_REASON"]
        assert dp.decide(db, "9999", "+251116180001")["CC_OUT_REASON"] == "This phone isn't a staff phone."
        db.rollback()
    _policy(adm)


def test_emergency_config_dialplan_and_alert(setup):
    adm = setup["adm"]
    tid = next(t["id"] for t in adm.get("/api/pbx/trunks").json()["trunks"] if t["name"] == "Ethio Telecom")
    loc = {"id": "hq", "name": "Addis head office", "country": "ET", "callback_did": "+251116180000", "trunks": [tid],
           "address": {"street": "Bole Road", "house": "12", "floor": "3", "city": "Addis Ababa", "region": "Addis Ababa", "postal": "1000",
                       "lat": "8.9950", "lon": "38.7900"}}
    bad = adm.post("/api/pbx/emergency", json={"value": {"locations": [{**loc, "callback_did": "123"}]}}, headers=H)
    assert bad.status_code == 422 and "call-back" in bad.json()["error"]
    r = adm.post("/api/pbx/emergency", json={"value": {"enabled": True, "locations": [loc], "default_location": "hq"}}, headers=H)
    assert r.status_code == 200, r.text
    assert r.json()["config"]["locations"][0]["numbers"] == ["991", "907", "939"]
    with dbm.system_session(dbm.ALL) as db:
        files = pbx.bundle(db)["files"]
    d, pj, gl, geo = files["fastpay_dialplan.conf"], files["fastpay_pjsip.conf"], files["fastpay_globals.conf"], files["fastpay_geolocation.conf"]
    em = d.split("[cc-emergency]")[1].split("\n[")[0]
    assert all(f"exten => {n},1,Gosub(cc-emergency-call,s,1({n}))" in em for n in ("112", "911", "991", "907", "939"))
    call = d.split("[cc-emergency-call]")[1].split("\n[")[0]
    assert "fastpay-emergency-alert" in call and "GEOLOC_PROFILE(location_reference)=cc-loc-${L}" in call and "Dial(PJSIP/${N}@${T},,)" in call
    assert "OUT_POLICY" not in call and "GROUP" not in call                     # no rule, limit or budget on emergency calls
    assert "EML_0_hq_CID=+251116180000" in gl and "EML_0_hq_LOCAL=991" in gl and "EML_0_hq_TRUNKS=trunk_ethiotelecom" in gl
    assert "set_var = __CC_LOC=0_hq" in pj
    assert 'country=ET' in geo and 'RD="Bole Road"' in geo and "[cc-geo-0_hq]" in geo
    rd = adm.get("/api/pbx/readiness").json()
    assert any("Emergency calling" in i["text"] and i["ok"] for i in rd["items"])
    tc = TestClient(app)
    ag = tc.post("/api/telephony/emergency-alert", json={"tenant": "fastpay", "ext": setup["ext"], "number": "991", "location": "0_hq",
                                                         "uniqueid": "em-1"}, headers=TOK)
    assert ag.status_code == 200 and "Bole Road" in ag.json()["where"]
    assert tc.post("/api/telephony/emergency-alert", json={}, headers={"X-Telephony-Token": "wrong"}).status_code == 401
    ns = login("manager").get("/api/workspace/notices").json()["notices"]
    assert ns[0]["kind"] == "emergency" and ns[0]["severity"] == "critical" and "991" in ns[0]["title"]
    assert login("agent").get("/api/workspace/notices").status_code == 403
    with dbm.system_session("fastpay") as db:
        oc = db.scalar(select(OutboundCall).where(OutboundCall.uniqueid == "em-1"))
        assert oc.emergency and oc.country == "ET"


def test_every_tenant_in_one_phone_system(setup):
    with dbm.system_session(dbm.ALL) as db:
        if not db.get(Tenant, "acme2"):
            db.add(Tenant(id="acme2", name="Acme Two", active=True))
            db.commit()
    with dbm.system_session("acme2") as db:
        if not db.scalar(select(User).where(User.username == "acme2.agent")):
            db.add(User(username="acme2.agent", full_name="Acme Two Agent", role="agent", password_hash=hash_password("Test#Pass1"), active=True,
                        team="Care"))
        c = pbx.cfg(db)
        settings_store.put(db, "pbx", {"numbers": [{"number": "+254700000100", "name": "Acme line", "service": "Acme care",
                                                    "open": {"type": "queue", "target": c["queues"][0]["name"]}, "closed": {"type": "ivr"}}]}, "t")
        settings_store.put(db, "trunks", {"list": [{**ET, "id": "acmeke", "name": "Acme KE", "country": "KE", "prefixes": ["+254"],
                                                    "number_format": "e164_plus", "host": "192.0.2.70", "signalling_ips": ["192.0.2.70/32"]}]}, "t")
        settings_store.put(db, "telephony", {"home_country": "KE", "destinations": [{"prefix": "+254", "name": "Kenya", "enabled": True}]}, "t")
        db.commit()
        q0 = c["queues"][0]["name"]
        aext = extension(db, db.scalar(select(User).where(User.username == "acme2.agent")))
    with dbm.system_session(dbm.ALL) as db:
        files = pbx.bundle(db)["files"]
    d, pj, qs, vm, park, gl = (files[k] for k in ("fastpay_dialplan.conf", "fastpay_pjsip.conf", "fastpay_queues.conf",
                                                   "fastpay_voicemail_tenants.conf", "res_parking.conf", "fastpay_globals.conf"))
    assert "[from-agents-acme2]" in d and "include => cc-emergency-acme2" in d and "include => from-agents-shared" in d
    assert f"[acme2--{q0}](queue-template)" in qs and f"[{q0}](queue-template)" in qs
    num = d.split("exten => +254700000100,1")[1].split("\nexten =>")[0]
    assert "Set(__CC_TENANT=acme2)" in num and "cc-hours-acme2" in num and "cc-blocked-acme2" in num and "cc-num-acme2-0-open" in num
    assert d.count("[cc-numbers]") == 1 and d.count("[cc-queue-in]") == 1
    assert f"exten => acme2--{q0},1" in d
    ep = pj.split(f"[{aext}](")[1].split("\n[")[0]
    assert "context = from-agents-acme2" in ep and "set_var = __CC_TENANT=acme2" in ep and "named_call_group = acme2-care" in ep
    assert "[t-acme2]" in vm and f"{aext} => @@PIN:{aext}@@" in vm
    assert "[t-acme2]" in park and "context = parkedcalls-acme2" in park
    assert f"TENANT_{aext}=acme2" in gl
    assert "[trunk_acmeke]" in pj and "trunk_ethiotelecom" in pj               # every tenant's carriers on the shared phone server
    assert "trunk_acmeke" not in d.split("[cc-dial-out]")[1].split("\n[")[0]    # but forwarding uses the tenant's own carriers
    assert "trunk_acmeke" in d.split("[cc-dial-out-acme2]")[1].split("\n[")[0]
    with dbm.system_session("acme2") as db:
        r = dp.decide(db, aext, "+254711000000")
        assert r["CC_OUT_OK"] == "1", r
        assert r["CC_OUT_DIAL_1"] == "PJSIP/+254711000000@trunk_acmeke" and r["CC_OUT_N"] == "1"      # only its own carriers
        assert dp.decide(db, aext, "+251911234567")["CC_OUT_OK"] == "0"                                # not the other tenant's rules
        db.rollback()
