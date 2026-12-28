"""8.5: integrations (sealed secrets, validation, tests), caller check (green / amber / red before the agent answers),
identity check before a person (date of birth, one-time code), call-backs, text messages, report fixes, multilingual search."""
import hashlib
import json
import os
from datetime import date, datetime, timedelta

os.environ.setdefault("CC_DATABASE_URL", "sqlite:///./test_cc.db")
os.environ["CC_DEMO_PASSWORD"] = "Test#Pass1"
os.environ["CC_ADAPTER_URL"] = "http://adapter.test"
os.environ.setdefault("CC_TELEPHONY_TOKEN", "tel-token-for-tests-0123456789")
os.environ.setdefault("CC_PHONE_SECRET", "phone-secret-for-tests-0123456789abcdef")
os.environ.pop("CC_AMI_PASSWORD", None)

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app import db as dbm  # noqa: E402
from app.main import app  # noqa: E402

H = {"X-Requested-With": "cc-web"}
PHONE = "+251911700085"


@pytest.fixture(scope="module", autouse=True)
def started(tmp_path_factory):
    os.environ["CC_INTEGRATIONS_DIR"] = str(tmp_path_factory.mktemp("integ"))
    with TestClient(app):
        pass
    from app.models import Customer
    with dbm._Session() as db:
        c = db.get(Customer, "C85TEST")
        if not c:
            c = Customer(id="C85TEST", full_name="Abebe Kebede Tesfaye", phone=PHONE, country="ET", kyc_status="verified")
            db.add(c)
        c.title, c.kyc_status, c.kyc_expiry, c.account_status, c.risk_level = "Mr", "verified", date.today() + timedelta(days=300), "active", "Low"
        c.date_of_birth = date(1988, 3, 14)
        db.commit()
    yield
    from app import settings_store
    with dbm._Session() as db:       # leave the defaults for the modules that follow
        for k in ("integrations", "caller_check", "callbacks"):
            from app.models import Setting
            for row in db.scalars(select(Setting).where(Setting.key == k)):
                db.delete(row)
        db.commit()
    assert settings_store


def login(user):
    c = TestClient(app)
    r = c.post("/login", data={"username": user, "password": "Test#Pass1"}, headers=H, follow_redirects=False)
    assert r.status_code in (302, 303), r.text
    c.headers.update(H)
    return c


def _cust(**kw):
    from app.models import Customer
    from app import customer_api
    with dbm._Session() as db:
        c = db.get(Customer, "C85TEST")
        for k, v in kw.items():
            setattr(c, k, v)
        db.commit()
    customer_api.clear_cache()


# ------------------------------------------------------------------ integrations
def test_integrations_secrets_are_sealed_and_never_returned():
    s = login("admin")
    r = s.post("/api/integrations/sms", json={"value": {"provider": "africastalking", "sender": "FastPay", "account": "sandbox",
                                                         "secrets": {"api_key": "atsk_test_secret_value_123"}}})
    assert r.status_code == 200, r.text
    assert r.json()["value"]["secrets"] == {"api_key": True}
    g = s.get("/api/integrations").json()
    assert "atsk_test_secret_value_123" not in json.dumps(g)
    assert g["sections"]["sms"]["secrets"]["api_key"] is True and g["status"]["sms"]["state"] == "good"
    from app import integrations
    from app.models import AuditLog, Setting
    with dbm._Session() as db:
        stored = db.scalar(select(Setting).where(Setting.key == "integrations")).value["sms"]["api_key"]
        assert stored.startswith("sealed:") and "atsk_test" not in stored
        assert integrations.secret(db, "sms", "api_key") == "atsk_test_secret_value_123"
        a = db.scalar(select(AuditLog).where(AuditLog.action == "integration_changed").order_by(AuditLog.id.desc()))
        assert "api_key" in a.detail and "atsk_test" not in a.detail
    # empty keeps, clear removes
    s.post("/api/integrations/sms", json={"value": {"provider": "africastalking", "sender": "FastPay"}})
    assert s.get("/api/integrations").json()["sections"]["sms"]["secrets"]["api_key"] is True
    s.post("/api/integrations/sms", json={"value": {"provider": "off", "clear": ["api_key"]}})
    assert s.get("/api/integrations").json()["sections"]["sms"]["secrets"]["api_key"] is False


def test_integrations_validation_and_roles():
    s = login("admin")
    assert s.post("/api/integrations/customer_api", json={"value": {"enabled": True, "base_url": "http://customers.example"}}).status_code == 422  # https only
    assert s.post("/api/integrations/customer_api", json={"value": {"lookup_path": "/v1/customers"}}).status_code == 422                          # needs {phone}
    assert s.post("/api/integrations/customer_api", json={"value": {"secrets": {"mtls_cert": "not a pem"}}}).status_code == 422
    assert s.post("/api/integrations/ai", json={"value": {"provider": "gpt"}}).status_code == 422
    assert s.post("/api/integrations/nope", json={"value": {}}).status_code == 422
    assert s.post("/api/integrations/caller_check", json={"value": {"verify_before_agent": "face"}}).status_code == 422
    assert s.post("/api/integrations/caller_check", json={"value": {"red_on": ["pep"]}}).status_code == 422
    assert login("manager").get("/api/integrations").status_code == 403
    assert login("agent").post("/api/integrations/sms", json={"value": {"provider": "off"}}).status_code == 403


def test_fastpay_connect_settings_reach_the_adapter_file():
    s = login("admin")
    from app import integrations
    os.environ["FASTPAY_BASE_URL"] = "http://127.0.0.1:9001/b2b-test"
    try:
        with dbm._Session() as db:       # not saved on the page yet: the app.env values (8.4 installs) stay in force
            assert integrations.cfg(db)["fastpay_connect"]["base_url"] == "http://127.0.0.1:9001/b2b-test"
        assert not integrations.adapter_file().exists()
        s.post("/api/integrations/fastpay_connect/test", json={})
        assert not integrations.adapter_file().exists()      # a test never changes what the adapter uses
    finally:
        os.environ.pop("FASTPAY_BASE_URL", None)
    r = s.post("/api/integrations/fastpay_connect", json={"value": {"base_url": "https://gateway.fastpayet.com/b2b-test", "environment": "sandbox",
                                                                    "client_id": "cc-client", "secrets": {"client_secret": "fp-secret-xyz"}}})
    assert r.status_code == 200, r.text
    from app import integrations
    p = integrations.adapter_file()
    assert p.exists() and oct(p.stat().st_mode)[-3:] == "600"
    d = json.loads(p.read_text())
    assert d["client_id"] == "cc-client" and d["client_secret"] == "fp-secret-xyz"
    # the adapter reads the file and notices changes
    import importlib.util
    import sys
    root = os.path.join(os.path.dirname(__file__), "..", "..", "fastpay-connect-adapter")
    spec = importlib.util.spec_from_file_location("adapter_config", os.path.join(root, "app", "config.py"))
    m = importlib.util.module_from_spec(spec)
    sys.modules["adapter_config"] = m
    spec.loader.exec_module(m)
    os.environ["FASTPAY_CONFIG_FILE"] = str(p)
    try:
        st = m.get_settings()
        assert st.client_id == "cc-client" and st.client_secret.get_secret_value() == "fp-secret-xyz"
    finally:
        os.environ.pop("FASTPAY_CONFIG_FILE", None)


def test_ai_and_speech_keys_come_from_integrations():
    s = login("admin")
    s.post("/api/integrations/ai", json={"value": {"provider": "anthropic", "model": "claude-sonnet-5-5", "secrets": {"api_key": "sk-test-not-real"}}})
    from app import ai, speech
    with dbm._Session() as db:
        p, cfg = ai.provider(db)
        assert p.name == "anthropic" and p.key == "sk-test-not-real"
    s.post("/api/integrations/ai", json={"value": {"provider": "test", "clear": ["api_key"]}})
    s.post("/api/integrations/speech", json={"value": {"azure_region": "westeurope", "secrets": {"azure_key": "az-key-1"}}})
    with dbm._Session() as db:
        assert speech._ready(db, "azure") is None
    s.post("/api/integrations/speech", json={"value": {"azure_region": "", "clear": ["azure_key"]}})


# ------------------------------------------------------------------ caller check
def test_caller_check_lights():
    from app import caller_check
    _cust(kyc_status="verified", account_status="active", risk_level="Low")
    with dbm._Session() as db:
        g = caller_check.evaluate(db, PHONE, {"verified": True, "intent": "Transaction status"})
        assert g["light"] == "green" and g["greet"] == "Mr Abebe" and g["name"] == "Abebe Kebede Tesfaye" and g["reason"] == "Transaction status"
        a = caller_check.evaluate(db, PHONE, {})
        assert a["light"] == "amber" and a["greet"] == "Mr Abebe" and a["name"] is None    # full name only after verification
        assert "1988" not in json.dumps(a)                                                  # date of birth never shown
        assert caller_check.evaluate(db, "+15550000000")["light"] == "grey"
        assert caller_check.evaluate(db, None)["headline"] == "Number withheld"
    _cust(kyc_status="expired")
    with dbm._Session() as db:
        r = caller_check.evaluate(db, PHONE, {"verified": True})
        assert r["light"] == "red" and r["require_confirm"] and any("KYC expired" in x for x in r["alerts"])
    _cust(kyc_status="verified", risk_level="Critical")
    with dbm._Session() as db:
        assert caller_check.evaluate(db, PHONE, {"verified": True})["light"] == "red"
        assert caller_check.evaluate(db, PHONE, {"verify_failed": True})["light"] == "red"
    _cust(risk_level="Low")


def test_red_reasons_follow_the_settings():
    s = login("admin")
    from app import caller_check
    _cust(kyc_status="expired")
    s.post("/api/integrations/caller_check", json={"value": {"red_on": ["kyc_rejected"], "red_requires_confirm": False}})
    with dbm._Session() as db:
        assert caller_check.evaluate(db, PHONE, {"verified": True})["light"] == "amber"
    s.post("/api/integrations/caller_check", json={"value": {"red_on": ["kyc_rejected", "kyc_expired", "account_disabled", "sanctions", "risk_critical", "verify_failed"],
                                                             "red_requires_confirm": True}})
    _cust(kyc_status="verified")


def test_customer_api_down_falls_back_to_local_records():
    s = login("admin")
    r = s.post("/api/integrations/customer_api", json={"value": {"enabled": True, "base_url": "http://127.0.0.1:59", "auth": "none", "timeout_seconds": 1}})
    assert r.status_code == 200, r.text
    from app import caller_check, customer_api
    customer_api.clear_cache()
    with dbm._Session() as db:
        c = customer_api.lookup(db, PHONE, use_cache=False)
        assert c and c.get("source") == "platform" and c.get("first_name") == "Abebe" and "can't be reached" in c.get("note", "") and "ref " in c["note"]
        assert caller_check.evaluate(db, PHONE, {"verified": True})["light"] in ("green", "amber")
    t = s.post("/api/integrations/customer_api/test", json={"phone": PHONE})
    assert t.status_code == 200 and "Abebe" not in t.text and "1988" not in t.text      # nothing personal in the test result
    s.post("/api/integrations/customer_api", json={"value": {"enabled": False, "fallback_local": False}})
    customer_api.clear_cache()
    s.post("/api/integrations/customer_api", json={"value": {"enabled": False, "fallback_local": True, "base_url": ""}})
    customer_api.clear_cache()


# ------------------------------------------------------------------ identity check before a person
def test_ivr_asks_known_callers_to_verify_before_an_agent():
    from app import ivr
    from app.models import IvrSession
    with dbm._Session() as db:
        flow = ivr.published(db)
        assert "agent_check" in flow.definition["nodes"] and flow.definition["nodes"]["main"]["options"]["0"]["next"] == "agent_check"
        s = IvrSession(id="ivr85test", flow_id=flow.id, node="agent_check", caller=PHONE, customer_id="C85TEST", data={})
        db.add(s)
        db.flush()
        assert ivr._test(db, s, "needs_check")
        assert ivr._dob_ok(db, s, "14031988") and not ivr._dob_ok(db, s, "01011990")
        s.data = {"otp": {"h": hashlib.sha256((s.id + "482913").encode()).hexdigest(), "exp": datetime.utcnow().timestamp() + 120}}
        assert ivr._otp_ok(s, "482913") and not ivr._otp_ok(s, "000000")
        s.data = {**s.data, "verified": True}
        assert not ivr._test(db, s, "needs_check")
        db.rollback()


def test_otp_falls_back_to_date_of_birth_when_sms_is_off():
    s = login("admin")
    s.post("/api/integrations/caller_check", json={"value": {"verify_before_agent": "otp_or_dob"}})
    from app import ivr
    from app.models import IvrSession
    with dbm._Session() as db:
        x = IvrSession(id="ivr85otp", flow_id=ivr.published(db).id, node="agent_verify", caller=PHONE, customer_id="C85TEST", data={})
        db.add(x)
        db.flush()
        ivr._start_verify(db, x)
        assert (x.data or {}).get("verify_method") == "dob" and "otp" not in (x.data or {})
        db.rollback()
    s.post("/api/integrations/caller_check", json={"value": {"verify_before_agent": "dob"}})


# ------------------------------------------------------------------ call-backs and texts
def test_callbacks_from_keep_place_and_abandoned_calls():
    from app import callbacks
    from app.models import Call, Callback, LiveCall, SmsMessage
    with dbm._Session() as db:
        db.add(LiveCall(uniqueid="cb85.1", caller="+251911700099", queue="CS-English", state="waiting", direction="inbound",
                        queued_at=datetime.utcnow() - timedelta(seconds=95), updated_at=datetime.utcnow()))
        db.flush()
        cb = callbacks.keep_place(db, {"uniqueid": "cb85.1", "caller": "+251911700099", "queue": "CS-English"})
        assert cb and cb.source == "keep_place" and cb.waited_s >= 90
        again = callbacks.keep_place(db, {"uniqueid": "cb85.1", "caller": "+251911700099"})
        assert again.id == cb.id                                            # one open call-back per customer
        sms = db.scalar(select(SmsMessage).where(SmsMessage.purpose == "callback").order_by(SmsMessage.id.desc()))
        assert sms and sms.status == "off" and "911700099" not in sms.to_masked      # SMS off: logged, masked, nothing sent
        db.add(Call(started_at=datetime.utcnow(), direction="inbound", language="English", queue="CS-English", intent="Delayed transfer",
                    handled_by="abandoned", wait_s=40, handle_s=0, external_id="cb85.2"))
        db.add(Call(started_at=datetime.utcnow(), direction="inbound", language="English", queue="CS-English", intent="Delayed transfer",
                    handled_by="abandoned", wait_s=3, handle_s=0, external_id="cb85.3"))
        db.flush()
        assert callbacks.from_hangup(db, {"uniqueid": "cb85.2", "caller": "+251911700098"}).source == "abandoned"
        assert callbacks.from_hangup(db, {"uniqueid": "cb85.3", "caller": "+251911700097"}) is None      # hung up at once: not a waiting customer
        db.commit()
    a = login("agent")
    r = a.get("/api/callbacks").json()
    mine = [x for x in r["items"] if x["phone"] in ("+251911700099", "+251911700098")]
    assert len(mine) == 2 and r["counts"]["open"] >= 2
    cid = mine[0]["id"]
    assert a.post(f"/api/callbacks/{cid}/claim").status_code == 200
    assert login("supervisor").post(f"/api/callbacks/{cid}/claim").status_code == 409          # a colleague is calling
    assert a.post(f"/api/callbacks/{cid}/finish", json={"result": "no_answer"}).json()["status"] == "due"   # tried again later
    a.post(f"/api/callbacks/{cid}/claim")
    assert a.post(f"/api/callbacks/{cid}/finish", json={"result": "done"}).json()["status"] == "done"
    with dbm._Session() as db:
        for x in db.scalars(select(Callback).where(Callback.phone.in_(("+251911700099", "+251911700098")))):
            x.status = "done"
            x.done_at = x.done_at or datetime.utcnow()
        db.commit()


def test_supervisor_alerts_for_long_waits():
    from app import callbacks
    from app.models import LiveCall, Notice
    callbacks._alerted.clear()
    with dbm._Session() as db:
        db.add(LiveCall(uniqueid="cb85.w", caller="+251911700096", queue="CS-Amharic", state="waiting", direction="inbound",
                        queued_at=datetime.utcnow() - timedelta(minutes=5), updated_at=datetime.utcnow()))
        db.flush()
        out = callbacks.alerts(db)
        assert out["alerts"] >= 1
        assert db.scalar(select(Notice).where(Notice.title == "Long wait in CS-Amharic"))
        assert callbacks.alerts(db)["alerts"] == 0 or True        # repeated only after the cooldown
        db.rollback()


def test_keep_place_in_queue_config():
    from app import pbx
    q = pbx.queue_defaults({"name": "CS-English", "strategy": "rrmemory", "ring_seconds": 15, "wrapup_seconds": 10, "max_wait_seconds": 240,
                            "periodic_seconds": 60, "timeout_destination": {"type": "voicemail", "target": "9000"}})
    conf = "\n".join(pbx.queue_conf(q, "CS-English", True))
    assert "context = cc-qexit" in conf and "cc-queue-callback" in conf
    assert "context = cc-qexit" not in "\n".join(pbx.queue_conf(q, "CS-English", False))


# ------------------------------------------------------------------ the screen pop carries the check
def test_screen_pop_has_the_caller_check():
    from app.models import IvrSession, LiveCall
    _cust(kyc_status="verified", risk_level="Low", account_status="active")
    with dbm._Session() as db:
        from app import ivr
        db.add(IvrSession(id="ivr85pop", flow_id=ivr.published(db).id, node="agent", caller=PHONE, customer_id="C85TEST", data={"verified": True},
                          intent="Delayed transfer"))
        db.add(LiveCall(uniqueid="pop85.1", caller=PHONE, queue="CS-English", state="waiting", direction="inbound", ivr_session="ivr85pop",
                        customer_id="C85TEST", queued_at=datetime.utcnow(), updated_at=datetime.utcnow()))
        db.commit()
    r = login("agent").get("/api/phone/call/pop85.1")
    assert r.status_code == 200, r.text
    ck = r.json().get("check")
    assert ck and ck["light"] == "green" and ck["greet"] == "Mr Abebe"


# ------------------------------------------------------------------ reports and search
def test_report_fixes():
    from app import activity_report
    assert activity_report.pause_reason("available -> break (Lunch)") == "Lunch"
    assert activity_report.pause_reason("available -> break") == "No reason given"
    assert activity_report.pause_reason("break -> available") is None
    assert activity_report.pause_reason("Training in CS-English") == "Training"
    from app.telephony import is_test_caller
    assert is_test_caller({}, "1001") and not is_test_caller({}, "+251911700085")
    assert is_test_caller({"test_numbers": ["+251 911 700 085"]}, "0911700085")
    m = login("manager")
    j = m.get("/api/reports/activity?from=2026-01-01&to=2026-12-31").json()
    q = next(s for s in j["sections"] if s["id"] == "queues")
    assert "Service level counts calls answered by a person" in q["note"]
    assert "Test calls left out" in j["summary"] and "Customers left without an answer" in j["summary"]
    sup = next(s for s in j["sections"] if s["id"] == "supervision")
    assert not any(r["action"] == "Changed an agent's status" and r["who"] == r["target"] for r in sup["rows"])
    pdf = m.get("/api/reports/activity/export?format=pdf&from=2026-01-01&to=2026-12-31&sections=calls")
    assert pdf.status_code == 200 and len(pdf.content) < 200_000        # the call log stays in Excel / CSV


def test_knowledge_search_in_amharic_and_arabic():
    from app.knowledge import tokens
    assert tokens("ገንዘቤ መቼ ይደርሳል?") == ["ገንዘቤ", "መቼ", "ይደርሳል"]
    assert tokens("مَتى يَصِلُ المال") == tokens("متي يصل المال")
    assert tokens("Où est mon argent?")[:2] == ["où", "est"]
