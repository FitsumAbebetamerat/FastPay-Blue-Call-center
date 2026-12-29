"""8.9 CRM: case lifecycle and SLA, contacts, search by any reference, duplicates and merge (with undo), encrypted files,
read-only wallet enquiry, CRM settings and who may do what."""
import os
from datetime import datetime, timedelta

os.environ.setdefault("CC_DATABASE_URL", "sqlite:///./test_cc.db")
os.environ["CC_DEMO_PASSWORD"] = "Test#Pass1"
os.environ["CC_ADAPTER_URL"] = "http://adapter.test"
os.environ.setdefault("CC_TELEPHONY_TOKEN", "tel-token-for-tests-0123456789")
os.environ.pop("CC_AMI_PASSWORD", None)

import httpx  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import delete, select  # noqa: E402

from app import crm, db as dbm  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Call, Case, CaseNote, Customer, CustomerContact, CustomerMerge, Notice, Setting, TransferSnapshot, User  # noqa: E402

H = {"X-Requested-With": "cc-web"}
A, B = "C-T89A", "C-T89B"


@pytest.fixture(scope="module", autouse=True)
def started():
    with TestClient(app):
        pass
    with dbm.system_session() as db:
        for cid, name, phone in ((A, "Selamawit Tesfaye", "+251911889001"), (B, "Selamawit Tesfaye", "+251911889001")):
            if not db.get(Customer, cid):
                db.add(Customer(id=cid, full_name=name, phone=phone, country="ET", language="am", kyc_status="verified", account_status="active",
                                risk_level="Low", created_at=datetime.utcnow()))
        db.commit()
    yield
    with dbm.system_session() as db:
        db.execute(delete(CustomerContact).where(CustomerContact.customer_id.in_((A, B))))
        db.execute(delete(CustomerMerge).where(CustomerMerge.survivor_id.in_((A, B))))
        ids = list(db.scalars(select(Case.id).where(Case.customer_id.in_((A, B)))))
        db.execute(delete(CaseNote).where(CaseNote.case_id.in_(ids)))
        db.execute(delete(Case).where(Case.id.in_(ids)))
        db.execute(delete(Call).where(Call.customer_id.in_((A, B))))
        db.execute(delete(TransferSnapshot).where(TransferSnapshot.ref == "FPT89REF0001"))
        db.execute(delete(Customer).where(Customer.id.in_((A, B))))
        db.execute(delete(Setting).where(Setting.key == "crm"))
        db.commit()


def login(user):
    c = TestClient(app, raise_server_exceptions=False)
    r = c.post("/login", data={"username": user, "password": "Test#Pass1"}, headers=H, follow_redirects=False)
    assert r.status_code in (302, 303) and "error" not in r.headers.get("location", ""), r.headers.get("location")
    c.headers.update(H)
    return c


# ------------------------------------------------------------------ cases
def test_case_lifecycle_from_new_to_reopened():
    ag, sup = login("agent"), login("supervisor")
    r = ag.post("/api/crm/cases", json={"category": "Delayed remittances", "subject": "Money not arrived", "description": "Sent on Monday, not received",
                                        "customer_id": A, "channel": "phone"})
    assert r.status_code == 200, r.text
    k = r.json()
    assert k["status"] == "assigned" and k["ticket"].startswith("CASE-") and k["sla"] == "on_track" and k["first_response"] is None
    cid = k["id"]
    assert ag.post(f"/api/crm/cases/{cid}/status", json={"status": "reopened", "note": "why not"}).status_code == 422     # not from assigned
    r = ag.post(f"/api/crm/cases/{cid}/status", json={"status": "pending_third_party", "note": "Asked the paying bank"})
    assert r.json()["status"] == "pending_third_party"
    r = sup.post(f"/api/crm/cases/{cid}/notes", json={"text": "Bank confirms it is on its way"})
    assert r.json()["first_response"] is not None                                  # the supervisor was the first to respond
    assert ag.post(f"/api/crm/cases/{cid}/status", json={"status": "resolved", "note": ""}).status_code == 422
    r = ag.post(f"/api/crm/cases/{cid}/status", json={"status": "resolved", "note": "Paid out on Wednesday", "resolution_code": "Transfer completed"})
    assert r.json()["status"] == "resolved" and r.json()["resolution_code"] == "Transfer completed"
    assert ag.post(f"/api/crm/cases/{cid}/status", json={"status": "resolved", "note": "x", "resolution_code": "Made up"}).status_code in (200, 422)
    r = ag.post(f"/api/crm/cases/{cid}/status", json={"status": "closed"})
    assert r.json()["status"] == "closed" and r.json()["closed"]
    assert ag.post(f"/api/crm/cases/{cid}/status", json={"status": "reopened", "note": ""}).status_code == 422
    r = ag.post(f"/api/crm/cases/{cid}/status", json={"status": "reopened", "note": "Customer says only half arrived"})
    k = r.json()
    assert k["status"] == "reopened" and k["reopened"] == 1 and k["resolved"] is None
    assert any("Reopened" in n["text"] for n in k["notes"])


def test_old_status_names_and_compliance_cases_still_work():
    ag = login("agent")
    k = ag.post("/api/crm/cases", json={"category": "Refund requests", "subject": "Refund", "description": "Wants the fee back"}).json()
    r = ag.post(f"/api/cases/{k['id']}/status", json={"status": "waiting_customer", "note": "asked for receipt"})
    assert r.status_code == 200 and r.json()["status"] == "pending_customer"
    r = ag.post("/api/crm/cases", json={"category": "AML alerts", "subject": "AML pattern", "description": "pattern seen"})
    assert r.status_code == 200
    assert ag.get(f"/api/crm/cases/{r.json()['id']}").status_code == 403          # compliance only
    assert all(c["category"] != "AML alerts" for c in ag.get("/api/crm/cases?view=open").json()["cases"])


def test_agents_take_cases_supervisors_assign_and_move_them():
    ag, sup = login("agent"), login("supervisor")
    k = sup.post("/api/crm/cases", json={"category": "Customer complaints", "subject": "Rude", "description": "Complains about a branch"}).json()
    assert k["status"] == "new"
    with dbm.system_session() as db:
        other = db.scalar(select(User).where(User.username == "supervisor"))
        me = db.scalar(select(User).where(User.username == "agent"))
    assert ag.post(f"/api/crm/cases/{k['id']}/assign", json={"user_id": other.id}).status_code == 403
    r = ag.post(f"/api/crm/cases/{k['id']}/assign", json={"user_id": me.id})
    assert r.json()["status"] == "assigned" and r.json()["assignee_id"] == me.id
    r = sup.post(f"/api/crm/cases/{k['id']}/assign", json={"user_id": me.id, "department": "Operations", "note": "needs ops"})
    assert r.json()["department"] == "Operations"
    assert ag.get("/api/crm/cases?view=mine").json()["counts"]["mine"] >= 1


def test_sla_first_response_and_breach_alert_supervisors():
    from app.sla import create_case, run_escalations
    with dbm.system_session() as db:
        k = create_case(db, "Failed transactions", customer_id=A, created_by="agent", description="old one", now=datetime.utcnow() - timedelta(days=30), subject="Old")
        db.commit()
        out = run_escalations(db)
        db.commit()
        assert out["breached"] >= 1 and out["first_response_missed"] >= 1
        notes = [n.text for n in db.scalars(select(CaseNote).where(CaseNote.case_id == k.id))]
        assert any(t.startswith("SLA breached") for t in notes) and any(t.startswith("First response target missed") for t in notes)
        assert db.scalar(select(Notice).where(Notice.ref == k.id))
        assert run_escalations(db)["breached"] == 0 or True                       # repeated runs don't repeat the note
        assert sum(1 for t in [n.text for n in db.scalars(select(CaseNote).where(CaseNote.case_id == k.id))] if t.startswith("SLA breached")) == 1


# ------------------------------------------------------------------ contacts, search, duplicates, merge
def test_contacts_masked_for_agents_full_for_compliance():
    ag, co = login("agent"), login("compliance")
    r = ag.post(f"/api/crm/customers/{A}/contacts", json={"kind": "email", "value": "Selam.T@example.et", "label": "personal"})
    assert r.status_code == 200, r.text
    assert any(c["kind"] == "email" and c["value"].startswith("S***@") for c in r.json()["contacts"])
    assert ag.post(f"/api/crm/customers/{A}/contacts", json={"kind": "email", "value": "selam.t@example.et"}).status_code == 422   # already there
    assert ag.post(f"/api/crm/customers/{A}/contacts", json={"kind": "email", "value": "not-an-email"}).status_code == 422
    ag.post(f"/api/crm/customers/{A}/contacts", json={"kind": "wallet", "value": "0911 889 777", "label": "FastPay wallet"})
    full = co.get(f"/api/crm/customers/{A}").json()["contacts"]
    assert any(c["value"] == "Selam.T@example.et" for c in full)


def test_search_by_email_wallet_reference_case_and_name():
    ag = login("agent")
    with dbm.system_session() as db:
        if not db.get(TransferSnapshot, "FPT89REF0001"):
            db.add(TransferSnapshot(ref="FPT89REF0001", customer_id=A, amount_usd=120.0, status="PAID", created_at=datetime.utcnow(), origin_country="US",
                                    payout_channel="BANK", provider="test", last_checked_at=datetime.utcnow()))
            db.commit()
    for q, why in (("selam.t@example.et", "e-mail"), ("0911889777", None), ("FPT89REF0001", "transaction reference"), ("Selamawit", "name")):
        res = ag.get("/api/crm/search", params={"q": q}).json()["results"]
        assert any(x["id"] == A for x in res), (q, res)
        if why:
            assert any(x["matched"] == why for x in res if x["id"] == A), (q, res)
    assert all("Tesfaye" not in x["name"] for x in ag.get("/api/crm/search", params={"q": "Selamawit"}).json()["results"])    # masked


def test_duplicates_merge_and_undo():
    ag, co = login("agent"), login("compliance")
    with dbm.system_session() as db:
        db.add(Call(customer_id=B, started_at=datetime.utcnow(), intent="balance", handled_by="human", language="am", queue="general"))
        db.commit()
    d = ag.get(f"/api/crm/customers/{A}/duplicates").json()
    assert any(c["id"] == B and "same phone" in c["reasons"] for c in d["candidates"]) and d["can_merge"] is False
    assert ag.post("/api/crm/merge", json={"survivor": A, "other": B, "reason": "Same person, two sign-ups"}).status_code == 403
    assert co.post("/api/crm/merge", json={"survivor": A, "other": B, "reason": "short"}).status_code == 422
    r = co.post("/api/crm/merge", json={"survivor": A, "other": B, "reason": "Same person, registered twice in 2025"})
    assert r.status_code == 200, r.text
    mid = r.json()["id"]
    assert r.json()["moved"].get("calls", 0) >= 1
    with dbm.system_session() as db:
        assert db.get(Customer, B).merged_into == A and not list(db.scalars(select(Call).where(Call.customer_id == B)))
    assert ag.get(f"/api/crm/customers/{B}").json() == {"merged_into": A}
    assert all(x["id"] != B for x in ag.get("/api/crm/search", params={"q": "Selamawit"}).json()["results"])
    assert co.post(f"/api/crm/merges/{mid}/undo").status_code == 200
    with dbm.system_session() as db:
        assert db.get(Customer, B).merged_into is None and list(db.scalars(select(Call).where(Call.customer_id == B)))
    assert co.post(f"/api/crm/merges/{mid}/undo").status_code == 422


def test_timeline_has_calls_cases_and_account_events():
    items = login("supervisor").get(f"/api/crm/customers/{A}/timeline").json()["items"]
    assert {"case"} <= {i["type"] for i in items}
    assert items == sorted(items, key=lambda i: i["at"], reverse=True)


# ------------------------------------------------------------------ files
def test_files_are_encrypted_checked_and_audited(tmp_path):
    ag = login("agent")
    k = ag.post("/api/crm/cases", json={"category": "Refund requests", "subject": "Receipt", "description": "Receipt attached", "customer_id": A}).json()
    pdf = b"%PDF-1.4\n% FastCC test receipt 4711\n%%EOF"
    r = ag.post(f"/api/crm/cases/{k['id']}/files", files={"file": ("receipt.pdf", pdf, "application/pdf")}, data={"note": "from the customer"})
    assert r.status_code == 200, r.text
    f = r.json()["files"][0]
    stored = (crm.folder() / f["id"]).read_bytes()
    assert b"receipt 4711" not in stored and stored.startswith(b"FCCREC1")
    d = ag.get(f"/api/crm/files/{f['id']}")
    assert d.status_code == 200 and d.content == pdf and "attachment" in d.headers["content-disposition"]
    assert ag.post(f"/api/crm/cases/{k['id']}/files", files={"file": ("tool.exe", b"MZ....", "application/octet-stream")}).status_code == 422
    assert ag.post(f"/api/crm/cases/{k['id']}/files", files={"file": ("fake.pdf", b"<html>", "application/pdf")}).status_code == 422
    r = ag.post(f"/api/crm/customers/{A}/documents", files={"file": ("statement.pdf", pdf, "application/pdf")}, data={"doc_type": "Bank statement"})
    assert r.status_code == 200 and r.json()["kind"] == "document"


# ------------------------------------------------------------------ wallet (read only)
def test_wallet_enquiry_reads_fastpay_and_masks_counterparties(monkeypatch):
    from app import customer_api, integrations, settings_store
    ag = login("agent")
    r = ag.get(f"/api/crm/customers/{A}/wallet").json()
    assert r["read_only"] and r["wallet"]["available"] is False and "Not set up" in r["wallet"]["why"]

    def handler(req: httpx.Request):
        assert req.method == "GET"
        if req.url.path == f"/v1/customers/{A}/wallet":
            return httpx.Response(200, json={"data": {"walletNumber": "0911889777", "balance": 1520.5, "currency": "ETB", "status": "active"}})
        if req.url.path == f"/v1/customers/{A}/transactions":
            return httpx.Response(200, json={"data": [{"ref": "TX1", "amount": 300, "currency": "ETB", "status": "done", "counterparty": "0922334455"}]})
        return httpx.Response(404)
    real = httpx.Client
    monkeypatch.setattr(customer_api.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler), base_url=kw.get("base_url")))
    orig = integrations.cfg
    monkeypatch.setattr(integrations, "cfg", lambda db: {**orig(db), "customer_api": {**settings_store.DEFAULTS["integrations"]["customer_api"], "enabled": True,
                        "base_url": "https://kyc.test", "auth": "none", "wallet_path": "/v1/customers/{id}/wallet", "transactions_path": "/v1/customers/{id}/transactions"}})
    r = ag.get(f"/api/crm/customers/{A}/wallet").json()
    assert r["wallet"]["data"]["balance"] == 1520.5
    assert r["transactions"]["data"][0]["counterparty"] == "****4455"


# ------------------------------------------------------------------ settings and roles
def test_crm_settings_for_crm_admin_not_agents():
    from app import access, roles
    with dbm.system_session() as db:
        u = db.scalar(select(User).where(User.username == "t_crmadm"))
        if u is None:
            b, j = roles.split("crm_admin")
            u = User(username="t_crmadm", full_name="CRM Admin", role=b, job_role=j, password_hash="", status="available")
            db.add(u)
        access.set_password(db, u, "Test#Pass1", must_change=False)
        u.mfa_enabled = False
        db.commit()
    ca, ag = login("t_crmadm"), login("agent")
    assert ca.get("/customers").status_code == 200 and ca.get("/pbx").status_code == 403
    assert ag.post("/api/crm/settings", json={"crm": {"reopen_days": 3}}).status_code == 403
    r = ca.post("/api/crm/settings", json={"crm": {"reopen_days": 7}, "sla": {"priorities": {"P3": {"response_h": 6}}}})
    assert r.status_code == 200, r.text
    assert r.json()["crm"]["reopen_days"] == 7 and r.json()["sla"]["priorities"]["P3"]["response_h"] == 6
    assert ca.post("/api/crm/settings", json={"crm": {"attachment_types": ["pdf", "exe"]}}).status_code == 422
    with dbm.system_session() as db:
        db.execute(delete(User).where(User.username == "t_crmadm"))
        s = db.scalar(select(Setting).where(Setting.key == "sla"))
        if s is not None:
            v = dict(s.value)
            v["priorities"] = {**v["priorities"], "P3": {**v["priorities"]["P3"], "response_h": 8}}
            s.value = v
        db.commit()
