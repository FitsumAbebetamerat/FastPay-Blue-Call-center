"""8.4.6: carriers by country (Ethiopia and other corridors), number formats, numbers (DIDs) with service lines, test calls, the
old pbx.env carrier slots, and the SLA engine across time zones (daylight saving, night shifts, weekends, holidays)."""
import os
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

os.environ.setdefault("CC_DATABASE_URL", "sqlite:///./test_cc.db")
os.environ["CC_DEMO_PASSWORD"] = "Test#Pass1"
os.environ["CC_ADAPTER_URL"] = "http://adapter.test"
os.environ.setdefault("CC_TELEPHONY_TOKEN", "tel-token-for-tests-0123456789")

import pytest  # noqa: E402
from sqlalchemy import select  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import db as dbm  # noqa: E402
from app import dialing, pbx, settings_store, sla, trunks  # noqa: E402
from app.main import app  # noqa: E402
from app.models import User  # noqa: E402

H = {"X-Requested-With": "cc-web"}
TOKEN = {"X-Telephony-Token": os.environ["CC_TELEPHONY_TOKEN"]}


@pytest.fixture(scope="module", autouse=True)
def started():
    with TestClient(app):
        pass
    yield
    with dbm._Session() as db:                       # leave the defaults for the modules that follow
        settings_store.put(db, "trunks", {"list": []}, "tests")
        tel = settings_store.DEFAULTS["telephony"]
        settings_store.put(db, "telephony", {k: tel[k] for k in ("home_country", "destinations", "blocked_prefixes", "max_outbound_calls")}, "tests")
        settings_store.put(db, "sla", {"calendar": settings_store.DEFAULTS["sla"]["calendar"]}, "tests")
        db.commit()


def login(user):
    c = TestClient(app)
    r = c.post("/login", data={"username": user, "password": "Test#Pass1"}, headers=H, follow_redirects=False)
    assert r.status_code in (302, 303), r.text
    return c


# ------------------------------------------------------------------ numbers and destinations
def test_numbers_from_any_country():
    assert dialing.e164("+251 91 123 4567") == "+251911234567"
    assert dialing.e164("0911234567", "ET") == "+251911234567"
    assert dialing.e164("911234567", "ET") == "+251911234567"
    assert dialing.e164("00251911234567") == "+251911234567"
    assert dialing.e164("(202) 555-0123", "US") == "+12025550123"
    assert dialing.e164("+44 20 7946 0958") == "+442079460958"
    for bad in ("12345", "+0123456789", "+1 012 555 0123"):
        with pytest.raises(ValueError):
            dialing.e164(bad)
    assert dialing.country_of("+251911234567") == ("ET", "Ethiopia") and dialing.country_of("+12025550123")[0] == "US"
    cfg = settings_store.DEFAULTS["telephony"]
    assert dialing.check_outbound("+12025550123", cfg) == "+1"
    with pytest.raises(ValueError, match="Ethiopia"):
        dialing.check_outbound("+251911234567", cfg)                 # off until an administrator switches it on
    with pytest.raises(ValueError, match="blocked"):
        dialing.check_outbound("+18765550100", cfg)                  # Jamaica inside +1: toll-fraud block
    with pytest.raises(ValueError, match="aren't switched on"):
        dialing.check_outbound("+442079460958", cfg)


def test_dialing_page_trunks_by_country_and_generated_dialplan():
    adm = login("admin")
    assert login("manager").get("/api/pbx/dialing").status_code == 403
    r = adm.post("/api/pbx/dialing", json={"value": {"home_country": "ET", "max_outbound_calls": 20, "blocked_prefixes": ["+1876", "+1900"],
                                                      "destinations": [{"prefix": "+1", "enabled": True}, {"prefix": "+251", "name": "Ethiopia", "enabled": True},
                                                                       {"prefix": "+254", "enabled": False}]}}, headers=H)
    assert r.status_code == 200, r.text
    assert [d["prefix"] for d in r.json()["destinations"]] == ["+1", "+251", "+254"] and r.json()["destinations"][2]["name"] == "Kenya"
    assert adm.post("/api/pbx/dialing", json={"value": {"home_country": "ET", "destinations": [{"prefix": "251x"}]}}, headers=H).status_code == 422
    # an Ethiopian carrier (national numbers, +251 only) and an international one (everything else)
    et = {"name": "Ethio Telecom", "host": "sip.ethiotelecom.example", "port": 5060, "transport": "udp", "auth": "ip", "media": "rtp",
          "signalling_ips": ["198.51.100.10/32"], "country": "ET", "prefixes": "+251", "number_format": "national", "caller_id": "+251116180000"}
    r = adm.post("/api/pbx/trunks", json={"value": et}, headers=H)
    assert r.status_code == 200, r.text
    intl = {"name": "Telnyx", "host": "sip.telnyx.com", "transport": "tls", "auth": "register", "username": "fastpay", "password": "Tel;nyx#1",
            "prefixes": [], "number_format": "e164_plus"}
    assert adm.post("/api/pbx/trunks", json={"value": intl}, headers=H).status_code == 200
    bad = adm.post("/api/pbx/trunks", json={"value": {**et, "name": "Bad", "country": ""}}, headers=H)
    assert bad.status_code == 422 and "national" in bad.json()["error"]
    ts = {t["name"]: t for t in adm.get("/api/pbx/trunks").json()["trunks"]}
    assert ts["Ethio Telecom"]["prefixes"] == ["+251"] and ts["Ethio Telecom"]["country"] == "ET"
    rc = adm.get("/api/pbx/route-check", params={"number": "0911234567"}).json()
    assert rc["ok"] and rc["number"] == "+251911234567" and [t["name"] for t in rc["trunks"]] == ["Ethio Telecom", "Telnyx"]
    assert rc["trunks"][0]["sends"] == "0911234567" and rc["trunks"][1]["sends"] == "+251911234567"
    rc = adm.get("/api/pbx/route-check", params={"number": "+1 202 555 0123"}).json()
    assert [t["name"] for t in rc["trunks"]] == ["Telnyx"]
    assert not adm.get("/api/pbx/route-check", params={"number": "+254712345678"}).json()["ok"]
    with dbm._Session() as db:
        dp = pbx.bundle(dbm.scope(db, dbm.ALL))["files"]["fastpay_dialplan.conf"]
    # 8.4.7: every outside call is decided by the platform (AGI), then dialled through the carriers it returns
    out = dp.split("[cc-out]")[1].split("\n[")[0]
    assert "AGI(${OUT_POLICY},number=${ARG1}" in out and "Dial(${CC_OUT_DIAL_${I}},60,${OPTS})" in out and "L(${CC_OUT_LIMIT}:60000)" in out
    assert 'Set(CC_NCC=251)' in dp and "[cc-e164]" in dp and "[cc-trunk-test]" in dp
    from app import dialing_policy
    from app.phone import extension
    with dbm.system_session("fastpay") as db:
        ext = extension(db, db.scalar(select(User).where(User.username == "agent")))
        d = dialing_policy.decide(db, ext, "0911234567")                                      # home country Ethiopia: national number
        assert d["CC_OUT_OK"] == "1" and d["CC_OUT_NUMBER"] == "+251911234567"
        assert d["CC_OUT_DIAL_1"] == "PJSIP/0911234567@trunk_ethiotelecom" and d["CC_OUT_DIAL_2"] == "PJSIP/+251911234567@trunk_telnyx"
        us = dialing_policy.decide(db, ext, "+12025550123")
        assert us["CC_OUT_OK"] == "1" and all("ethiotelecom" not in v for k, v in us.items() if k.startswith("CC_OUT_DIAL"))   # +1 not via Ethio
        assert dialing_policy.decide(db, ext, "+254712345678")["CC_OUT_OK"] == "0"            # Kenya switched off
        assert "blocked" in dialing_policy.decide(db, ext, "+18765550123")["CC_OUT_REASON"]
        db.rollback()
    # numbers (DIDs) in Ethiopia, with a service line and language
    nums = adm.get("/api/pbx").json()["config"]["numbers"]
    nums += [{"number": "+251 11 618 0000", "name": "Addis customer line", "service": "Remittance support", "language": "Amharic",
              "open": {"type": "queue", "target": "CS-Amharic"}, "closed": {"type": "ivr"}}]
    r = adm.post("/api/pbx/numbers", json={"value": nums}, headers=H)
    assert r.status_code == 200, r.text
    n = next(x for x in r.json()["value"] if x["number"] == "+251116180000")
    assert n["country"] == "ET" and n["service"] == "Remittance support" and n["language"] == "Amharic"
    with dbm._Session() as db:
        dp = pbx.bundle(db)["files"]["fastpay_dialplan.conf"]
    assert "exten => +251116180000,1,NoOp(Addis customer line)" in dp and "Set(__CC_SERVICE=Remittance support)" in dp
    # agents' click-to-call follows the same rules
    from app.telephony import normalise_number
    with dbm._Session() as db:
        tel = settings_store.get(db, "telephony")
    assert normalise_number("0911234567", tel) == "+251911234567"
    with pytest.raises(ValueError):
        normalise_number("+254712345678", tel)


def test_inbound_number_formats_in_the_dialplan():
    """What Asterisk will do with numbers carriers send, checked by running the generated cc-e164 rules in Python."""
    def e164_rule(n, cc):                                    # mirror of [cc-e164]
        n = "".join(ch for ch in n if ch in "+0123456789")
        if n.startswith("+"):
            return n
        if n.startswith("00"):
            return "+" + n[2:]
        if cc and n.startswith("0"):
            return "+" + cc + n[1:]
        if cc and len(n) <= 10 and not n.startswith(cc):
            return "+" + cc + n
        if not cc and len(n) == 10:
            return "+1" + n
        return "+" + n
    cases = [("0116180000", "251", "+251116180000"), ("116180000", "251", "+251116180000"), ("251116180000", "251", "+251116180000"),
             ("+251116180000", "251", "+251116180000"), ("0025111618", "251", "+25111618"), ("2025550100", "", "+12025550100"),
             ("12025550100", "1", "+12025550100"), ("2025550100", "1", "+12025550100")]
    for raw, cc, want in cases:
        assert e164_rule(raw, cc) == want, raw
    with dbm._Session() as db:
        dp = pbx.bundle(db)["files"]["fastpay_dialplan.conf"]
    rules = dp.split("[cc-e164]")[1].split("\n[")[0]
    for piece in ('GotoIf($["${N:0:1}" = "+"]?done)', 'GotoIf($["${N:0:2}" = "00"]?intl)', '(nat),Set(LOCAL(N)=+${ARG2}${N:1})',
                  '(bare),Set(LOCAL(N)=+${ARG2}${N})', '(nanp),Set(LOCAL(N)=+1${N})'):
        assert piece in rules


def test_test_call_without_phone_system_and_carrier_import():
    adm = login("admin")
    tid = next(t["id"] for t in adm.get("/api/pbx/trunks").json()["trunks"] if t["name"] == "Telnyx")
    os.environ.pop("CC_ARI_URL", None)
    r = adm.post(f"/api/pbx/trunks/{tid}/test-call", json={"number": "+12025550123"}, headers=H)
    assert r.status_code == 200 and r.json()["result"] == "not_connected"
    assert adm.post(f"/api/pbx/trunks/{tid}/test-call", json={"number": "+19005550123"}, headers=H).status_code == 422   # blocked even for tests
    assert login("manager").post(f"/api/pbx/trunks/{tid}/test-call", json={"number": "+12025550123"}, headers=H).status_code == 403
    # old pbx.env slots: only imported while there are no trunks
    c = TestClient(app)
    assert c.post("/api/telephony/import-carriers", json={"carriers": [{"slot": 1, "host": "x.example"}]}, headers=TOKEN).json()["reason"] == "trunks already set up"
    with dbm._Session() as db:
        saved = trunks.stored(db)
        settings_store.put(db, "trunks", {"list": []}, "tests")
        db.commit()
    sealed = trunks.seal("Old;Pass")
    r = c.post("/api/telephony/import-carriers", headers=TOKEN, json={"carriers": [
        {"slot": 1, "host": "fastpay.pstn.twilio.com", "user": "fp", "signalling": "54.172.60.0/30", "secret": sealed},
        {"slot": 2, "host": "carrier2.not-connected.invalid", "user": "none"}]})
    assert r.json() == {"imported": 1}
    with dbm._Session() as db:
        t = trunks.stored(db)[0]
        assert t["name"] == "Carrier 1 (from pbx.env)" and t["signalling_ips"] == ["54.172.60.0/30"] and trunks.unseal(t["secret"]) == "Old;Pass"
        settings_store.put(db, "trunks", {"list": saved}, "tests")
        db.commit()
    assert TestClient(app).post("/api/telephony/import-carriers", json={"carriers": []}).status_code == 401


def test_up_to_500_trunks():
    from app.api_pbx import MAX_TRUNKS
    assert MAX_TRUNKS >= 500


# ------------------------------------------------------------------ SLA engine and time zones
CAL = {"workdays": [1, 1, 1, 1, 1, 0, 0], "start": "08:00", "end": "17:00", "holidays": []}


def utc(*a):
    return datetime(*a)


def local(zone, *a):
    return datetime(*a, tzinfo=ZoneInfo(zone)).astimezone(timezone.utc).replace(tzinfo=None)


def test_weekend_rollover_and_holiday():
    tz = ZoneInfo("Africa/Addis_Ababa")
    # Friday 25 Dec 2026 is a holiday here; opened Thursday 16:00 local + 2 working hours -> Monday 09:00 local
    cal = {**CAL, "holidays": ["2026-12-25"]}
    got = sla.add_business_hours(local("Africa/Addis_Ababa", 2026, 12, 24, 16, 0), 2, cal, tz)
    assert got == local("Africa/Addis_Ababa", 2026, 12, 28, 9, 0)
    # opened Saturday: the clock starts Monday 08:00
    assert sla.add_business_hours(local("Africa/Addis_Ababa", 2026, 12, 26, 11, 0), 1, CAL, tz) == local("Africa/Addis_Ababa", 2026, 12, 28, 9, 0)


def test_daylight_saving_spring_forward_and_fall_back():
    tz = ZoneInfo("America/New_York")
    cal = {"workdays": [1] * 7, "start": "00:30", "end": "05:30", "holidays": []}
    # Sunday 8 March 2026: 02:00 -> 03:00. The 00:30-05:30 shift is only 4 real hours. 4 hours from 00:30 ends at 05:30 local.
    assert sla.add_business_hours(local("America/New_York", 2026, 3, 8, 0, 30), 4, cal, tz) == local("America/New_York", 2026, 3, 8, 5, 30)
    w = sla.windows(datetime(2026, 3, 8).date(), cal, tz)[0]
    assert (w[1] - w[0]) == timedelta(hours=4)
    # Sunday 1 November 2026: 02:00 -> 01:00. The same shift has 6 real hours; 5 hours from 00:30 EDT is 04:30 EST.
    w = sla.windows(datetime(2026, 11, 1).date(), cal, tz)[0]
    assert (w[1] - w[0]) == timedelta(hours=6)
    assert sla.add_business_hours(local("America/New_York", 2026, 11, 1, 0, 30), 5, cal, tz) == utc(2026, 11, 1, 9, 30)
    # a 24x7 clock is plain elapsed time whatever the zone
    p = {"response_h": 1, "days": 1, "escalate_pct": 50, "clock": "24x7"}
    t = local("America/New_York", 2026, 3, 7, 12, 0)
    assert sla.compute(p, t, cal, tz)["due"] - t == timedelta(hours=24)


def test_night_shift_past_midnight():
    tz = ZoneInfo("Africa/Addis_Ababa")
    cal = {"workdays": [1, 1, 1, 1, 1, 0, 0], "start": "22:00", "end": "06:00", "holidays": []}
    assert sla.day_hours(cal) == 8
    # Friday 23:00 + 2 h: still Friday's shift -> Saturday 01:00
    assert sla.add_business_hours(local("Africa/Addis_Ababa", 2026, 12, 18, 23, 0), 2, cal, tz) == local("Africa/Addis_Ababa", 2026, 12, 19, 1, 0)
    # Saturday 03:00 is inside Friday's shift; 3 h left until 06:00, then Monday 22:00 -> Monday 23:00
    assert sla.add_business_hours(local("Africa/Addis_Ababa", 2026, 12, 19, 3, 0), 4, cal, tz) == local("Africa/Addis_Ababa", 2026, 12, 21, 23, 0)
    assert sla.is_open(local("Africa/Addis_Ababa", 2026, 12, 19, 3, 0), cal, tz)                  # Saturday 03:00: Friday's shift
    assert not sla.is_open(local("Africa/Addis_Ababa", 2026, 12, 20, 3, 0), cal, tz)              # Sunday 03:00: Saturday is off
    assert not sla.is_open(local("Africa/Addis_Ababa", 2026, 12, 21, 12, 0), cal, tz)
    # holiday on Friday: Friday's night shift doesn't run, Thursday's does (until Friday 06:00)
    hol = {**cal, "holidays": ["2026-12-18"]}
    assert sla.is_open(local("Africa/Addis_Ababa", 2026, 12, 18, 5, 0), hol, tz) and not sla.is_open(local("Africa/Addis_Ababa", 2026, 12, 18, 23, 0), hol, tz)
    lines = "\n".join(pbx._hours_lines(cal, "Africa/Addis_Ababa"))
    assert "GotoIfTime(22:00-23:59,fri,*,*,Africa/Addis_Ababa?open)" in lines and "GotoIfTime(00:00-05:59,sat,*,*,Africa/Addis_Ababa?open)" in lines


def test_same_answer_whatever_the_server_zone():
    tz = ZoneInfo("Africa/Addis_Ababa")
    t = utc(2026, 12, 24, 12, 0)
    base = sla.add_business_hours(t, 13.5, CAL, tz)
    old = os.environ.get("TZ")
    for z in ("Pacific/Auckland", "America/Los_Angeles", "UTC"):
        os.environ["TZ"] = z
        time.tzset()
        assert sla.add_business_hours(t, 13.5, CAL, tz) == base
    if old is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = old
    time.tzset()


def test_preview_endpoint_and_calendar_checks():
    adm = login("admin")
    p = {"response_h": 4, "days": 3, "escalate_pct": 60, "clock": "business"}
    cal = {"timezone": "Africa/Addis_Ababa", "workdays": [1, 1, 1, 1, 1, 0, 0], "start": "08:00", "end": "17:00", "holidays": ["2026-12-25"]}
    a = adm.post("/api/sla/preview", json={"opened_at": "2026-12-24T13:00:00Z", "priority": p, "calendar": cal}, headers=H).json()
    b = adm.post("/api/sla/preview", json={"opened_at": "2026-12-24T08:00:00-05:00", "priority": p, "calendar": cal}, headers=H).json()
    c = adm.post("/api/sla/preview", json={"opened_at": "2026-12-24T22:00:00+09:00", "priority": p, "calendar": cal}, headers=H).json()
    assert a == b == c                                             # one instant, three ways of writing it: one answer
    assert a["zone"] == "Africa/Addis_Ababa" and a["opened_at"] == "2026-12-24T13:00:00Z"
    # 16:00 Addis Thursday; Friday holiday; first response 4 working hours: Thursday 1 h + Monday 3 h -> Monday 11:00 Addis = 08:00Z
    assert a["first_response_by"] == "2026-12-28T08:00:00Z"
    assert a["due"] == "2026-12-30T13:00:00Z"                      # 27 working hours: Thu 1 + Mon 9 + Tue 9 + Wed 8 -> Wed 16:00 Addis = 13:00Z
    r = adm.post("/api/sla/preview", json={"opened_at": "2026-12-24T13:00:00", "priority": p}, headers=H)
    assert r.status_code == 422 and "zone" in r.json()["error"]
    assert adm.post("/api/sla/preview", json={"opened_at": "2026-12-24T13:00:00Z", "priority": p, "calendar": {**cal, "timezone": "Mars/Base"}},
                    headers=H).status_code == 422
    r = adm.post("/api/settings/sla", json={"value": {"calendar": {**cal, "start": "22:00", "end": "06:00"}}}, headers=H)
    assert r.status_code == 200 and r.json()["value"]["calendar"]["start"] == "22:00"
    assert adm.post("/api/settings/sla", json={"value": {"calendar": {**cal, "start": "25:00"}}}, headers=H).status_code == 422
    # real cases use the same engine
    from app.models import User, Case
    with dbm._Session() as db:
        d = sla.deadlines(db, "P2", datetime(2026, 12, 24, 13, 0))
        exp = sla.compute(settings_store.get(db, "sla")["priorities"]["P2"], datetime(2026, 12, 24, 13, 0), settings_store.get(db, "sla")["calendar"],
                          ZoneInfo(sla.zone_name(db)))
        assert d["due"] == exp["due"] and db.query(Case).count() >= 0
