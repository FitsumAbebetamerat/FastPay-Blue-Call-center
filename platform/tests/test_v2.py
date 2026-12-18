"""Phases 1-6 additions: SLA, telephony, cases, screening, AML, fraud, risk, KYC, AI, knowledge, analytics, settings."""
import json
import os
from datetime import date, datetime, timedelta

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import db as dbm
from app.main import app
from app.models import Alert, Case, Customer, KycReview, ScreeningHit, TransferSnapshot, User, WatchlistEntry
from app.security import hash_password

PW = "Test#Pass1"
H = {"X-Requested-With": "cc-web"}
SAMPLES = os.path.join(os.path.dirname(__file__), "..", "sample_data")


@pytest.fixture(scope="module")
def server():
    with TestClient(app) as c:
        with dbm._Session() as db:
            if not db.scalar(select(User).where(User.username == "compliance2")):
                db.add(User(username="compliance2", full_name="Second Officer", role="compliance", password_hash=hash_password(PW)))
                db.commit()
        yield c


def login(user):
    c = TestClient(app)
    r = c.post("/login", data={"username": user, "password": PW}, follow_redirects=False)
    assert "error" not in r.headers["location"], r.headers["location"]
    c.headers.update(H)
    return c


# ---------------- pure engines ----------------
def test_mrz_icao_specimens_and_tampering():
    from app.kyc import build_td3, parse_mrz
    td3 = "P<UTOERIKSSON<<ANNA<MARIA<<<<<<<<<<<<<<<<<<<\nL898902C36UTO7408122F1204159ZE184226B<<<<<10"
    m = parse_mrz(td3)
    assert m["valid"] and m["surname"] == "ERIKSSON" and m["date_of_birth"] == date(1974, 8, 12)
    td1 = "I<UTOD231458907<<<<<<<<<<<<<<<\n7408122F1204159UTO<<<<<<<<<<<6\nERIKSSON<<ANNA<MARIA<<<<<<<<<<"
    assert parse_mrz(td1)["valid"]
    assert not parse_mrz(td3.replace("L898902C36", "L898902C37"))["valid"]
    made = build_td3("ABEBE", "HANNA", "EP1234567", "ETH", date(1990, 3, 12), "F", date(2031, 1, 1))
    m2 = parse_mrz(made)
    assert m2["valid"] and m2["document_number"] == "EP1234567" and m2["expiry_date"] == date(2031, 1, 1)


@pytest.mark.parametrize("a,b,hit", [("Mohammed Ahmed Ali", "Muhammad Ahmed Ali", True), ("Ali Ahmed Mohammed", "Mohammed Ahmed Ali", True),
                                     ("Osama bin Laden", "Usama bin Ladin", True), ("Abebe Kebede", "Abebe Bekele", False), ("Kebede", "Kebede Alemu Tadesse", False),
                                     ("Meron Alemu", "Meron Abate", False)])
def test_name_matching(a, b, hit):
    from app.screening import name_score, normalize
    assert (name_score(normalize(a), normalize(b)) >= 82) == hit


def test_erlang_c_known_value():
    from app.analytics import agents_needed, erlang_c
    assert abs(erlang_c(10, 12) - 0.4494) < 0.001
    r = agents_needed(100, 180, 80, 20)  # 5 erlangs
    assert r["agents"] >= 6 and r["service_level"] >= 80


def test_business_hours_skip_weekend(server):
    from app.sla import _cal, add_business_hours
    with dbm._Session() as db:
        tz, cal = _cal(db)
        fri_1600_utc = datetime(2026, 12, 4, 13, 0)  # Fri 16:00 Nairobi
        out = add_business_hours(fri_1600_utc, 2, cal, tz)
        assert out == datetime(2026, 12, 7, 6, 0)  # Mon 09:00 Nairobi


# ---------------- Phase 1: cases, requests, escalation, telephony ----------------
def test_agent_case_flow_and_compliance_restrictions(server):
    a = login("agent")
    r = a.post("/api/cases", json={"category": "Delayed remittances", "description": "Transfer not received after 2 days", "customer_id": "C-100010"})
    assert r.status_code == 200 and r.json()["priority"] == "P2"
    cid = r.json()["id"]
    assert a.post(f"/api/cases/{cid}/notes", json={"text": "Called customer back"}).status_code == 200
    assert a.post(f"/api/cases/{cid}/status", json={"status": "resolved", "note": ""}).status_code == 422
    assert a.post(f"/api/cases/{cid}/status", json={"status": "resolved", "note": "Paid after check"}).json()["status"] == "resolved"
    r = a.post("/api/cases", json={"category": "AML alerts", "description": "Customer mentions cash business"}).json()
    assert a.get(f"/api/cases/{r['id']}").status_code == 403
    assert a.post(f"/api/cases/{r['id']}/status", json={"status": "closed", "note": "done here"}).status_code == 403
    c = login("compliance")
    assert c.post(f"/api/cases/{r['id']}/status", json={"status": "closed", "note": "Reviewed, nothing unusual"}).status_code == 200


def test_agent_request_then_supervisor_approves(server):
    a = login("agent")
    rid = a.post("/api/requests", json={"type": "refund", "transfer_ref": "FPA2600000001", "amount_usd": 120, "reason": "Duplicate transfer"}).json()["id"]
    s = login("supervisor")
    assert s.post(f"/api/requests/{rid}/decision", json={"decision": "approved"}).json()["status"] == "approved"


def test_escalation_job(server):
    from app.sla import create_case, run_escalations
    with dbm._Session() as db:
        c = create_case(db, "Fraud investigations", customer_id=None, created_by="test", description="old", now=datetime.utcnow() - timedelta(hours=30))
        db.commit()
        out = run_escalations(db)
        db.commit()
        assert out["escalated"] >= 1 and db.get(Case, c.id).status == "escalated"


def test_telephony_routing_and_events(server, monkeypatch):
    monkeypatch.setenv("CC_TELEPHONY_TOKEN", "tel-secret")
    c = TestClient(app)
    assert c.post("/api/telephony/route", json={}).status_code == 401
    T = {"X-Telephony-Token": "tel-secret"}
    r = c.post("/api/telephony/route", json={"language": "English", "intent": "Report fraud", "agents_free": 0}, headers=T).json()
    assert r["route"] == "ai_then_callback"
    with dbm._Session() as db:
        from app.telephony import decide_route
        night = datetime(2026, 12, 2, 20, 0)  # 23:00 Nairobi, Wednesday
        assert decide_route(db, "Amharic", "Transaction status", 3, now=night)["route"] == "ai"
        day = datetime(2026, 12, 2, 8, 0)
        assert decide_route(db, "Amharic", "Transaction status", 2, now=day)["route"] == "human"
        p = decide_route(db, "Tigrinya", "Transaction status", 0, now=day)
        assert p["route"] == "queue_then_ai" and p.get("ai_review")
        phone = db.scalar(select(Customer.phone).where(Customer.id == "C-100020"))
    ev = {"external_id": "ast-1700000000.1", "started_at": "2026-12-01T06:00:00Z", "language": "Amharic", "intent": "Transaction status", "handled_by": "human",
          "agent_username": "agent", "caller_phone": phone, "wait_s": 22, "handle_s": 300, "disposition": "resolved"}
    r1 = c.post("/api/telephony/calls", json=ev, headers=T).json()
    r2 = c.post("/api/telephony/calls", json={**ev, "csat": 5}, headers=T).json()
    assert r1["call_id"] == r2["call_id"] and r1["customer_id"] == "C-100020"


# ---------------- Phase 3: Customer 360, KYC ----------------
def test_customer_360_permissions(server):
    a = login("agent").get("/api/customers/C-100050").json()
    assert "***" in a["profile"]["phone"] and "risk" not in a and "screening" not in a
    c = login("compliance").get("/api/customers/C-100050").json()
    assert c["profile"]["sanctions"] == "potential_match" and c["screening"] and c["risk"]["factors"]
    assert any(f["factor"] == "Sanctions screening" for f in c["risk"]["factors"])


def test_kyc_upload_checks(server):
    from app.kyc import build_td3
    c = login("compliance")
    with dbm._Session() as db:
        cu = db.get(Customer, "C-100200")
        sur, given, dob = cu.full_name.split()[-1], " ".join(cu.full_name.split()[:-1]), cu.date_of_birth
    png = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000" "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082")
    mrz = build_td3(sur, given, "EP0000001", "ETH", dob, "F", date(2030, 1, 1))  # number already used by C-100050's document
    r = c.post("/api/kyc/customers/C-100200/documents", data={"doc_type": "passport", "mrz_text": mrz}, files={"file": ("p.png", png, "image/png")})
    assert r.status_code == 200
    checks = {x["check"]: x["result"] for x in r.json()["checks"]}
    assert checks["MRZ check digits (ICAO 9303)"] == "pass" and checks["Name matches profile"] == "pass"
    assert checks["Document used by another customer"] == "fail" and checks["Face match with selfie"] == "not_connected"
    did = r.json()["id"]
    assert c.post(f"/api/kyc/documents/{did}/decision", json={"decision": "accepted"}).status_code == 422
    assert c.post("/api/kyc/customers/C-100200/documents", data={"doc_type": "passport"}, files={"file": ("x.exe", b"MZ\x90\x00", "application/octet-stream")}).status_code == 422


def test_edd_needs_checklist_and_two_people(server):
    c1, c2 = login("compliance"), login("compliance2")
    with dbm._Session() as db:
        from app.kyc import open_review
        r = open_review(db, db.get(Customer, "C-100300"), "edd")
        db.commit()
        rid, n = r.id, len(r.checklist)
    assert c1.post(f"/api/kyc/reviews/{rid}/decision", json={"decision": "approve", "note": "ok"}).status_code == 422
    for i in range(n):
        c1.post(f"/api/kyc/reviews/{rid}/checklist", json={"index": i, "done": True})
    assert c1.post(f"/api/kyc/reviews/{rid}/decision", json={"decision": "approve", "note": "Docs fine"}).json()["status"] == "awaiting_second_approval"
    assert c1.post(f"/api/kyc/reviews/{rid}/decision", json={"decision": "approve", "note": "again"}).status_code == 403
    assert c2.post(f"/api/kyc/reviews/{rid}/decision", json={"decision": "approve", "note": "Agree"}).json()["status"] == "approved"


def test_lifecycle_expires_documents(server):
    from app.kyc import run_lifecycle
    with dbm._Session() as db:
        cu = db.get(Customer, "C-100400")
        cu.kyc_status, cu.kyc_expiry = "verified", date.today() - timedelta(days=1)
        db.commit()
        out = run_lifecycle(db)
        db.commit()
        assert out["documents_expired"] >= 1 and db.get(Customer, "C-100400").kyc_status == "expired"
        assert db.scalar(select(KycReview).where(KycReview.customer_id == "C-100400", KycReview.review_type == "document_expiry"))


def test_risk_override_needs_reason_and_never_blocks(server):
    c = login("compliance")
    assert c.post("/api/compliance/customers/C-100500/risk", json={"action": "override", "level": "High", "reason": "short"}).status_code == 422
    r = c.post("/api/compliance/customers/C-100500/risk", json={"action": "override", "level": "High", "reason": "Customer linked to an open investigation"}).json()
    assert r["level"] == "High"
    with dbm._Session() as db:
        assert db.get(Customer, "C-100500").account_status == "active"


# ---------------- Phase 4: screening and AML ----------------
def test_seeded_screening_hits(server):
    with dbm._Session() as db:
        hits = {h.customer_id: h for h in db.scalars(select(ScreeningHit))}
    assert {"C-100050", "C-100051", "C-100052", "C-100053"} <= set(hits)
    assert hits["C-100053"].evidence.get("id_number") == "exact match"
    assert all(h.status != "confirmed" for h in hits.values())  # never automatic


def test_hit_review_four_eyes(server):
    c1, c2 = login("compliance"), login("compliance2")
    hits = {h["customer_id"]: h for h in c1.get("/api/compliance/hits").json()}
    fp = hits["C-100051"]["id"]
    assert c1.post(f"/api/compliance/hits/{fp}/review", json={"decision": "false_positive", "note": ""}).status_code == 422
    assert c1.post(f"/api/compliance/hits/{fp}/review", json={"decision": "false_positive", "note": "Different date of birth and passport"}).json()["status"] == "false_positive"
    hid = hits["C-100050"]["id"]
    assert c1.post(f"/api/compliance/hits/{hid}/review", json={"decision": "confirm", "note": "DOB and passport match"}).json()["status"] == "confirm_pending"
    assert c1.post(f"/api/compliance/hits/{hid}/review", json={"decision": "confirm", "note": "me again"}).status_code == 403
    assert c2.post(f"/api/compliance/hits/{hid}/review", json={"decision": "confirm", "note": "Agree"}).json()["status"] == "confirmed"
    cust = c1.get("/api/customers/C-100050").json()
    assert cust["profile"]["sanctions"] == "confirmed_match" and cust["profile"]["account"] == "active"  # account change is a separate human action
    # a cleared match isn't raised again on rescreen
    c1.post("/api/jobs/screening")
    assert all(h["customer_id"] != "C-100051" for h in c1.get("/api/compliance/hits").json())


def test_un_list_update_removes_entries(server):
    c = login("compliance")
    xml = open(os.path.join(SAMPLES, "un_consolidated_SAMPLE.xml"), "rb").read()
    trimmed = xml.replace(xml[xml.index(b"<INDIVIDUAL>\n      <DATAID>900003"):xml.index(b"</INDIVIDUAL>", xml.index(b"900003")) + len(b"</INDIVIDUAL>")], b"")
    r = c.post("/api/compliance/watchlists/upload", data={"kind": "un_xml"}, files={"file": ("un.xml", trimmed, "text/xml")}).json()
    assert r["removed"] == 1 and r["updated"] == 3
    with dbm._Session() as db:
        assert db.scalar(select(WatchlistEntry).where(WatchlistEntry.reference == "TEST.i.003")).active is False
    assert c.post("/api/compliance/watchlists/upload", data={"kind": "un_xml"}, files={"file": ("bad.xml", b"<not xml", "text/xml")}).status_code == 422


def test_aml_alerts_from_planted_patterns(server):
    with dbm._Session() as db:
        rules = {(a.rule, a.customer_id) for a in db.scalars(select(Alert).where(Alert.kind == "aml"))}
        assert ("structuring", "C-100060") in rules and ("velocity", "C-100061") in rules
        assert any(r == "many_senders_one_beneficiary" for r, _ in rules)
        s = db.scalar(select(Alert).where(Alert.rule == "structuring"))
        assert s.case_id and s.evidence["count"] >= 3


def test_alert_close_needs_reason_and_escalate_makes_case(server):
    c = login("compliance")
    al = [a for a in c.get("/api/compliance/alerts?kind=aml").json() if not a["case_id"]][0]
    assert c.post(f"/api/compliance/alerts/{al['id']}/status", json={"status": "closed_no_action", "note": "ok"}).status_code == 422
    r = c.post(f"/api/compliance/alerts/{al['id']}/status", json={"status": "escalated", "note": "needs a look"}).json()
    assert r["case_id"]


# ---------------- Phase 5: fraud ----------------
def test_fraud_alerts_and_network(server):
    with dbm._Session() as db:
        rules = {a.rule for a in db.scalars(select(Alert).where(Alert.kind == "fraud"))}
    assert {"shared_device", "rapid_new_beneficiaries", "amount_anomaly", "reversal_pattern"} <= rules
    net = login("compliance").get("/api/compliance/customers/C-100080/network").json()
    assert {"C-100081", "C-100082", "C-100083"} <= set(net["customers"]) and any(s["kind"] == "device" for s in net["shared"])


# ---------------- Phase 2: AI and knowledge ----------------
def test_kb_answer_cites_approved_docs_only(server):
    a = login("agent")
    r = a.post("/api/kb/ask", json={"question": "Can I ask the customer for their one-time code?"}).json()
    assert not r["not_found"] and r["sources"] and r["_meta"]["label"] == "Test provider - not AI"
    assert all("sample" in s["doc"].lower() for s in r["sources"])
    s = login("supervisor")
    s.post("/api/kb/docs", data={"title": "Secret draft zebra procedure", "category": "Ops", "body": "Zebra crossing rule: always wave the zebra flag twice before payout."})
    assert login("agent").post("/api/kb/ask", json={"question": "zebra flag"}).json()["not_found"]
    d = [x for x in s.get("/api/kb/docs").json() if x["title"].startswith("Secret draft")][0]
    assert login("manager").post(f"/api/kb/docs/{d['id']}/approve").json()["status"] == "approved"
    assert not login("agent").post("/api/kb/ask", json={"question": "zebra flag"}).json()["not_found"]


def test_compliance_only_docs_hidden_from_agents(server):
    r = login("agent").post("/api/kb/ask", json={"question": "tipping-off rule compliance review"}).json()
    assert all("tipping" not in (s["doc"].lower()) for s in r.get("sources", []))


def test_ai_grounding_drops_unsupported_facts(server, monkeypatch):
    from app import ai
    monkeypatch.setattr(ai.TestProvider, "complete", lambda self, s, u, m: (json.dumps({"intent": "x", "suggested_reply": "y", "facts_used": [{"text": "made up", "source": "F99"}],
                                                                                       "recommendations": [], "warnings": [], "unresolved": [], "sentiment": "calm"}), 10, 10))
    r = login("agent").post("/api/ai/copilot", json={"transcript": [{"who": "C", "text": "where is my money"}], "transfer_ref": "FPA2600000001"}).json()
    assert r["facts_used"] == [] and r["_meta"]["unsupported_items_dropped"] == 1


def test_claude_provider_request(server, monkeypatch):
    monkeypatch.setenv("CC_ANTHROPIC_API_KEY", "sk-test")
    adm = login("admin")
    assert adm.post("/api/settings/ai", json={"value": {"provider": "anthropic"}}).status_code == 200
    reply = {"content": [{"type": "text", "text": json.dumps({"summary": "Customer asked about a delay.", "outcome": "resolved", "follow_ups": [], "sentiment": "calm"})}],
             "usage": {"input_tokens": 120, "output_tokens": 40}}
    try:
        with respx.mock() as m:
            route = m.post("https://api.anthropic.com/v1/messages").respond(200, json=reply)
            r = login("agent").post("/api/ai/summary", json={"transcript": [{"who": "C", "text": "My number is +251911223344, where is my transfer?"}]}).json()
            req = route.calls[0].request
            body = json.loads(req.content)
            assert req.headers["x-api-key"] == "sk-test" and req.headers["anthropic-version"] == "2023-06-01"
            assert body["model"] == "claude-sonnet-5-5" and "+251911223344" not in req.content.decode()  # phone masked before sending
            assert r["summary"].startswith("Customer asked") and r["_meta"]["is_ai"]
            m.post("https://api.anthropic.com/v1/messages").respond(529, json={"error": "overloaded"})
            assert login("agent").post("/api/ai/summary", json={"transcript": [{"who": "C", "text": "hi"}]}).status_code == 503
    finally:
        adm.post("/api/settings/ai", json={"value": {"provider": "test"}})
    log = adm.get("/api/ai/log").json()
    assert any(x["provider"] == "anthropic" and x["status"] == "ok" and x["tokens"] == 160 for x in log["calls"])


def test_investigation_and_str_draft(server):
    c = login("compliance")
    inv = c.post("/api/ai/investigate/C-100060").json()
    assert inv["facts"] and all(f["source"] in {x["id"] for x in inv["facts_given"]} for f in inv["facts"])
    d = c.post("/api/ai/str-draft/C-100060").json()
    assert d["narrative"].startswith("DRAFT") and "not submitted" in d["submission"]
    assert login("agent").post("/api/ai/investigate/C-100060").status_code == 403


def test_ai_feature_switch(server):
    adm = login("admin")
    adm.post("/api/settings/ai", json={"value": {"features": {"copilot": True, "call_summary": False, "knowledge_answers": True, "investigation_assistant": True, "str_draft": True}}})
    try:
        assert login("agent").post("/api/ai/summary", json={"transcript": [{"who": "C", "text": "hi"}]}).status_code == 503
    finally:
        adm.post("/api/settings/ai", json={"value": {"features": {"copilot": True, "call_summary": True, "knowledge_answers": True, "investigation_assistant": True, "str_draft": True}}})


# ---------------- Phase 6 and settings ----------------
def test_staffing_and_segments(server):
    m = login("manager")
    s = m.get("/api/analytics/staffing?weeks=4&service_level=80&answer_s=20&shrinkage=30").json()
    assert len(s["grid"]) == 168 and any(g["agents"] > 0 for g in s["grid"])
    seg = m.get("/api/analytics/segments").json()
    assert seg["segments"] and "Not a trained prediction model" in seg["note"]


def test_scheduled_report_runs(server):
    m = login("manager")
    sid = m.post("/api/report-schedules", json={"report_id": "kyc_expiring", "frequency": "weekly", "weekday": 0, "hour_local": 7, "recipients": "ops@fastpay.example", "params": {"days": "60"}}).json()["id"]
    with dbm._Session() as db:
        from app.models import ReportSchedule
        db.get(ReportSchedule, sid).next_run_at = datetime.utcnow() - timedelta(minutes=1)
        db.commit()
    login("admin").post("/api/jobs/reports")
    sch = [x for x in m.get("/api/report-schedules").json() if x["id"] == sid][0]
    assert sch["runs"] and "email not connected" in sch["runs"][0]["delivery"]
    csv = m.get(f"/api/report-runs/{sch['runs'][0]['id']}.csv")
    assert csv.status_code == 200 and "Customer ID" in csv.text
    assert login("supervisor").get(f"/api/report-runs/{sch['runs'][0]['id']}.csv").status_code == 404


def test_settings_permissions_and_validation(server):
    c = login("compliance")
    assert c.post("/api/settings/aml", json={"value": {"large_single_usd": 2500}}).json()["value"]["large_single_usd"] == 2500
    assert c.post("/api/settings/aml", json={"value": {"large_single_usd": "lots"}}).status_code == 422
    assert c.post("/api/settings/aml", json={"value": {"nonsense": 1}}).status_code == 422
    assert c.post("/api/settings/ai", json={"value": {"provider": "anthropic"}}).status_code == 403
    assert login("admin").post("/api/settings/ai", json={"value": {"provider": "openai"}}).status_code == 422
    rows = login("admin").get("/api/reports/audit").json()["rows"]
    assert any(r["action"] == "setting_changed" and "large_single_usd" in r["detail"] for r in rows)


def test_customer_import_screens_new_customers(server):
    csvtext = "id,full_name,phone,country,date_of_birth,nationality,kyc_status\nC-900001,Daniel Fikre Mekonen,+15550001111,US,1975-04-11,ET,pending\nC-900002,Ordinary Person,+15550002222,US,1990-01-01,ET,pending\n"
    r = login("admin").post("/api/admin/import/customers", files={"file": ("c.csv", csvtext, "text/csv")}).json()
    assert r["added"] == 2
    with dbm._Session() as db:
        hits = [h.customer_id for h in db.scalars(select(ScreeningHit).where(ScreeningHit.customer_id.in_(["C-900001", "C-900002"])))]
    assert hits == ["C-900001"]


# ---------------- adverse media ----------------
def _second_compliance_officer():
    from app import db as dbm
    from app.models import User
    from app.security import hash_password
    from datetime import datetime
    with dbm._Session() as db:
        from sqlalchemy import select
        if not db.scalar(select(User).where(User.username == "compliance2")):
            db.add(User(username="compliance2", full_name="Second Officer", role="compliance", password_hash=hash_password(PW), password_changed_at=datetime.utcnow()))
            db.commit()


def test_adverse_media_manual_and_four_eyes(server):
    c1 = login("compliance")
    c2 = login("compliance2")
    cid = c1.get("/api/customers?q=C-1000").json()[0]["id"]
    body = {"headline": "Local trader charged over remittance fraud ring", "category": "fraud", "url": "https://news.example/article/1",
            "publisher": "Example News", "published_on": "2026-11-30", "subject_name": "Someone Else Entirely"}
    f = c1.post(f"/api/compliance/customers/{cid}/adverse-media", json=body, headers=H).json()
    assert f["status"] == "pending_review" and f["severity"] == "high" and f["name_score"] < 90
    assert c1.post(f"/api/compliance/customers/{cid}/adverse-media", json=body, headers=H).status_code == 409  # same article twice
    assert c1.post(f"/api/compliance/customers/{cid}/adverse-media", json={**body, "url": "javascript:alert(1)"}, headers=H).status_code == 422
    d = c1.get(f"/api/customers/{cid}").json()
    assert d["profile"]["adverse_media"] == "potential_match" and any(x["id"] == f["id"] for x in d["adverse_media"])
    assert any(r["factor"] == "Adverse media" for r in d["risk"]["factors"])
    assert c1.post(f"/api/compliance/adverse-media/{f['id']}/review", json={"decision": "confirm", "note": ""}, headers=H).status_code == 422  # reason required
    assert c1.post(f"/api/compliance/adverse-media/{f['id']}/review", json={"decision": "confirm", "note": "Same person: DOB in court record"}, headers=H).json()["status"] == "confirm_pending"
    assert c1.post(f"/api/compliance/adverse-media/{f['id']}/review", json={"decision": "confirm", "note": "me again"}, headers=H).status_code == 403  # same officer
    r = c2.post(f"/api/compliance/adverse-media/{f['id']}/review", json={"decision": "confirm", "note": "Agreed"}, headers=H).json()
    assert r["status"] == "confirmed" and r["case_id"]
    d = c1.get(f"/api/customers/{cid}").json()
    assert d["profile"]["adverse_media"] == "confirmed_match" and any(k["id"] == r["case_id"] and k["category"] == "Enhanced Due Diligence" for k in d["cases"])
    assert c1.get("/api/compliance/overview").json()["adverse_pending"] >= 0
    ag = login("agent")
    assert ag.get("/api/compliance/adverse-media").status_code == 403
    assert "adverse_media" not in ag.get(f"/api/customers/{cid}").json()  # no tipping-off


def test_adverse_media_provider_contract(server):
    import httpx
    import respx
    from app import db as dbm, settings_store
    from app.models import Customer
    c1 = login("compliance")
    cid = c1.get("/api/customers?q=C-1001").json()[0]["id"]
    assert c1.post(f"/api/compliance/customers/{cid}/adverse-media/search", headers=H).status_code == 409  # no provider yet
    with dbm._Session() as db:
        name = db.get(Customer, cid).full_name
        settings_store.put(db, "adverse_media", {"provider": "testnews", "api_url": "https://news-provider.test/search"}, "test")
        db.commit()
    try:
        results = {"results": [
            {"id": "A1", "subject_name": name, "headline": "Regulator fines money transfer agent", "url": "https://n.test/a1", "category": "regulatory", "published_on": "2026-10-01"},
            {"id": "A2", "subject_name": "Completely Different Person", "headline": "Unrelated story", "category": "fraud"},
            {"id": "A3", "subject_name": name, "headline": "Odd category", "category": "weird"}]}
        with respx.mock() as mock:
            route = mock.post("https://news-provider.test/search").mock(return_value=httpx.Response(200, json=results))
            out = c1.post(f"/api/compliance/customers/{cid}/adverse-media/search", headers=H).json()
            assert out == {"provider": "testnews", "results": 3, "new": 2, "name_mismatch_skipped": 1}
            sent = route.calls[0].request
            assert b'"name"' in sent.content and b"categories" in sent.content
            again = c1.post(f"/api/compliance/customers/{cid}/adverse-media/search", headers=H).json()
            assert again["new"] == 0  # the same articles are never raised twice
        fs = [f for f in c1.get(f"/api/customers/{cid}").json()["adverse_media"] if f["source"] == "testnews"]
        assert {f["category"] for f in fs} == {"regulatory", "other"}
        with respx.mock() as mock:
            mock.post("https://news-provider.test/search").mock(return_value=httpx.Response(500))
            assert c1.post(f"/api/compliance/customers/{cid}/adverse-media/search", headers=H).status_code == 502
    finally:
        with dbm._Session() as db:
            settings_store.put(db, "adverse_media", {"provider": "none", "api_url": ""}, "test")
            db.commit()


# ---------------- vendor connectors: speech ----------------
def test_speech_routes_per_language(server, monkeypatch):
    from app import db as dbm, settings_store, speech
    monkeypatch.setenv("CC_AZURE_SPEECH_KEY", "k")
    monkeypatch.setenv("CC_SPEECH_HTTP_TOKEN", "t")
    with dbm._Session() as db:
        st = {r["language"]: r for r in speech.status(db)}
        assert st["Amharic"]["stt"]["ready"] is False  # no region yet
        settings_store.put(db, "speech", {"azure_region": "eastus", "http_url": "https://speech-bridge.test"}, "test")
        db.commit()
        st = {r["language"]: r for r in speech.status(db)}
        assert st["Amharic"]["ai_voice_agent"] is True and st["Tigrinya"]["ai_voice_agent"] is False  # Tigrinya: recordings only
        with respx.mock() as mock:
            stt = mock.post("https://eastus.stt.speech.microsoft.com/speech/recognition/conversation/cognitiveservices/v1").mock(
                return_value=httpx.Response(200, json={"RecognitionStatus": "Success", "DisplayText": "x", "NBest": [{"Confidence": 0.91, "Display": "ገንዘቤ አልደረሰም"}]}))
            r = speech.stt(db, b"RIFF....", "Amharic")
            assert r == {"text": "ገንዘቤ አልደረሰም", "confidence": 0.91, "provider": "azure", "status": "Success"}
            req = stt.calls[0].request
            assert req.url.params["language"] == "am-ET" and req.headers["Ocp-Apim-Subscription-Key"] == "k" and "samplerate=8000" in req.headers["content-type"]
            tts = mock.post("https://eastus.tts.speech.microsoft.com/cognitiveservices/v1").mock(return_value=httpx.Response(200, content=b"RIFFwav"))
            assert speech.tts(db, "እንኳን ደህና መጡ <&>", "Amharic")["audio"] == b"RIFFwav"
            body = tts.calls[0].request.content.decode()
            assert "am-ET-MekdesNeural" in body and "&lt;&amp;&gt;" in body and tts.calls[0].request.headers["X-Microsoft-OutputFormat"] == "riff-8khz-16bit-mono-pcm"
            mock.post("https://speech-bridge.test/stt").mock(return_value=httpx.Response(200, json={"text": "maallaqni koo hin dhufne", "confidence": 0.7}))
            assert speech.stt(db, b"RIFF", "Afaan Oromo")["provider"] == "http"
        with pytest.raises(speech.SpeechNotConnected):
            speech.tts(db, "hello", "Tigrinya")  # studio recordings only
        settings_store.put(db, "speech", {"azure_region": "", "http_url": ""}, "test")
        db.commit()
    a = login("admin")
    assert {r["language"] for r in a.get("/api/connectors/status").json()["speech"]} >= {"Amharic", "Tigrinya"}


# ---------------- vendor connectors: identity verification ----------------
def test_identity_verification_session_and_signed_callback(server, monkeypatch):
    import hashlib
    import hmac
    import time
    from app import db as dbm, settings_store
    from app.models import KycDocument
    monkeypatch.setenv("CC_IDV_WEBHOOK_SECRET", "whsec")
    c1 = login("compliance")
    with dbm._Session() as db:
        doc = db.scalar(select(KycDocument).limit(1))
        cid, doc_id = doc.customer_id, doc.id
    assert c1.post(f"/api/kyc/customers/{cid}/idv", json={"document_id": doc_id}).status_code == 409  # not connected yet
    with dbm._Session() as db:
        settings_store.put(db, "id_verification", {"provider": "testidv", "api_url": "https://idv.test", "public_base_url": "https://cc.example"}, "test")
        db.commit()
    try:
        with respx.mock() as mock:
            route = mock.post("https://idv.test/sessions").mock(return_value=httpx.Response(200, json={"session_id": "V-1", "link": "https://idv.test/s/V-1"}))
            s = c1.post(f"/api/kyc/customers/{cid}/idv", json={"document_id": doc_id}).json()
            sent = json.loads(route.calls[0].request.content)
            assert s["link"] == "https://idv.test/s/V-1" and sent["callback_url"] == "https://cc.example/api/idv/callback" and sent["reference"] == s["reference"]
        body = json.dumps({"reference": s["reference"], "status": "completed", "results": {
            "face_match": {"result": "pass", "score": 0.95}, "liveness": {"result": "pass"}, "document_authenticity": {"result": "fail", "detail": "font mismatch"}}}).encode()
        def signed(b, ts=None, secret="whsec"):
            ts = str(int(ts or time.time()))
            return {"X-IDV-Timestamp": ts, "X-IDV-Signature": hmac.new(secret.encode(), ts.encode() + b"." + b, hashlib.sha256).hexdigest(), "Content-Type": "application/json"}
        anon = TestClient(app)
        assert anon.post("/api/idv/callback", content=body, headers=signed(body, secret="wrong")).status_code == 401
        assert anon.post("/api/idv/callback", content=body, headers=signed(body, ts=time.time() - 3600)).status_code == 401  # too old
        r = anon.post("/api/idv/callback", content=body, headers=signed(body)).json()
        assert r["status"] == "completed" and r["failed_checks"] == ["Document authenticity (forensic)"]
        assert anon.post("/api/idv/callback", content=body, headers=signed(body)).json()["duplicate"] is True  # replay changes nothing
        with dbm._Session() as db:
            checks = {x["check"]: x["result"] for x in db.get(KycDocument, doc_id).checks}
        assert checks["Face match with selfie"] == "pass" and checks["Liveness"] == "pass" and checks["Document authenticity (forensic)"] == "fail"
        sess = c1.get(f"/api/kyc/customers/{cid}/idv").json()["sessions"][0]
        assert sess["case_id"]  # a failed check opens an Identity mismatches case for a person to decide
    finally:
        with dbm._Session() as db:
            settings_store.put(db, "id_verification", {"provider": "none", "api_url": "", "public_base_url": ""}, "test")
            db.commit()
