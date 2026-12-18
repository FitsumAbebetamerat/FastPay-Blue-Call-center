"""Tests against a mocked Fastpay Connect. Response shapes are copied from the
Fastpay Connect OpenAPI examples (gateway.fastpayet.com/b2b-test/v3/api-docs)."""
import json

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.config import Settings, get_settings
from app.fastpay_client import FastPayConnect
from app.main import app

BASE = "https://fp.test/b2b-test"
META = {"meta": {"traceId": "550e8400-e29b-41d4-a716-446655440000", "timestamp": "2026-06-08T19:54:44Z"}}
TOKEN = {"data": {"accessToken": "tok-1", "expiresIn": 300, "tokenType": "Bearer"}, **META}
AGENT = {"X-User-Scopes": "transactions:read rates:read payout:read beneficiary:verify", "X-Call-Id": "CALL-1"}
COMPLIANCE = {**AGENT, "X-User-Scopes": AGENT["X-User-Scopes"] + " compliance:read"}


def err(code, reason, desc, recoverable=False):
    return {"errors": [{"code": code, "source": "GATEWAY", "reasonCode": reason, "description": desc, "recoverable": recoverable, "details": None}], **META}


def status_body(status="COMPLETED", account="1000123456789", processed=None):
    from datetime import datetime, timedelta, timezone
    processed = processed or (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    return {"data": {"transactionReference": "AGY7E64CE8BD", "paymentMethod": "Commercial Bank of Ethiopia",
                     "sourceCurrency": "USD", "sourceAmount": 1000, "payoutCurrency": "ETB", "payoutAmount": 178000,
                     "exchangeRate": 178, "feeAmount": 0.25, "accountNumber": account, "processorReference": "FTIBM128232671",
                     "status": status, "responseDescription": "Provider text", "processedAt": processed}, **META}


@pytest.fixture
def settings():
    return Settings(base_url=BASE, client_id="cid", client_secret=SecretStr("sec"), stuck_transfer_hours=24)


@pytest.fixture
def client(settings):
    app.state.fastpay = FastPayConnect(settings, httpx.AsyncClient(timeout=2))
    app.dependency_overrides[get_settings] = lambda: settings
    with respx.mock(assert_all_called=False) as mock:
        mock.post(f"{BASE}/api/v1/auth/token").respond(200, json=TOKEN)
        with TestClient(app) as c:
            c.mock = mock
            yield c
    app.dependency_overrides.clear()
    del app.state.fastpay


# ---------------- authentication ----------------
def test_token_is_fetched_once_and_reused(client):
    route = client.mock.get(f"{BASE}/api/v2/transfers/AGY7E64CE8BD/status").respond(200, json=status_body())
    for _ in range(3):
        assert client.get("/v1/transactions/AGY7E64CE8BD", headers=AGENT).status_code == 200
    assert client.mock.routes[0].call_count == 1
    assert route.calls[0].request.headers["Authorization"] == "Bearer tok-1"
    assert route.calls[0].request.headers["X-Correlation-ID"] == "CALL-1"


def test_token_request_switches_to_json_after_415(client):
    tok = client.mock.post(f"{BASE}/api/v1/auth/token")
    tok.side_effect = [httpx.Response(415, json=err("100001", "VALIDATION_FAILED", "Content-Type must be 'application/json'", True)),
                       httpx.Response(200, json=TOKEN)]
    client.mock.get(f"{BASE}/api/v2/transfers/AGY7E64CE8BD/status").respond(200, json=status_body())
    assert client.get("/v1/transactions/AGY7E64CE8BD", headers=AGENT).status_code == 200
    first, second = tok.calls[0].request, tok.calls[1].request
    assert first.headers["content-type"].startswith("application/x-www-form-urlencoded")
    assert json.loads(second.content)["grant_type"] == "client_credentials"


def test_expired_token_is_refreshed_and_request_retried(client):
    r = client.mock.get(f"{BASE}/api/v2/transfers/AGY7E64CE8BD/status")
    r.side_effect = [httpx.Response(401, json=err("100102", "TOKEN_EXPIRED", "expired", True)), httpx.Response(200, json=status_body())]
    assert client.get("/v1/transactions/AGY7E64CE8BD", headers=AGENT).status_code == 200
    assert client.mock.routes[0].call_count == 2


def test_bad_fastpay_credentials_are_reported_as_configuration_problem(client):
    client.mock.post(f"{BASE}/api/v1/auth/token").respond(401, json=err("100103", "INVALID_CREDENTIALS", "Invalid credentials provided"))
    res = client.get("/v1/transactions/AGY7E64CE8BD", headers=AGENT)
    assert res.status_code == 502 and res.json()["code"] == "FASTPAY_AUTH_FAILED"
    assert "sec" not in res.text  # secret never leaks


# ---------------- transfer status ----------------
def test_completed_bank_transfer_mapped_and_masked(client):
    client.mock.get(f"{BASE}/api/v2/transfers/AGY7E64CE8BD/status").respond(200, json=status_body())
    d = client.get("/v1/transactions/AGY7E64CE8BD", headers=AGENT).json()
    assert d["customerFacingStatus"] == "paid" and d["isFinal"] is True
    assert d["payoutMethod"] == "bank_account"
    assert d["beneficiaryAccountMasked"] == "*********6789"
    assert d["receiveAmount"] == {"amount": "178000.00", "currency": "ETB"}
    assert d["internalStatus"] is None and d["processorReference"] is None
    assert "beneficiaryAccount" not in d


def test_suspended_hidden_from_agent_visible_to_compliance(client):
    client.mock.get(f"{BASE}/api/v2/transfers/AGY7E64CE8BD/status").respond(200, json=status_body("SUSPENDED"))
    agent = client.get("/v1/transactions/AGY7E64CE8BD", headers=AGENT).json()
    assert agent["customerFacingStatus"] == "under_review"
    assert agent["approvedMessage"] == "Your transfer is going through a standard check."
    assert agent["internalStatus"] is None and agent["providerDescription"] is None
    comp = client.get("/v1/transactions/AGY7E64CE8BD", headers=COMPLIANCE).json()
    assert comp["internalStatus"] == "SUSPENDED" and comp["providerDescription"] == "Provider text"


@pytest.mark.parametrize("status,face,final", [("AUTHORIZED", "in_progress", False), ("REVERSED", "reversed", True),
                                                ("FAILED", "unsuccessful", True), ("CANCELLED", "cancelled", True),
                                                ("TIMEOUT", "in_progress", False), ("UNKNOWN", "in_progress", False),
                                                ("SOMETHING_NEW", "in_progress", False)])
def test_every_fastpay_status_maps(client, status, face, final):
    client.mock.get(f"{BASE}/api/v2/transfers/AGY7E64CE8BD/status").respond(200, json=status_body(status))
    d = client.get("/v1/transactions/AGY7E64CE8BD", headers=AGENT).json()
    assert (d["customerFacingStatus"], d["isFinal"]) == (face, final)
    if status in ("TIMEOUT", "UNKNOWN", "SOMETHING_NEW"):
        assert d["agentHint"] == "raise_case_if_not_final_soon"


def test_old_unfinished_transfer_suggests_delayed_case(client):
    client.mock.get(f"{BASE}/api/v2/transfers/AGY7E64CE8BD/status").respond(200, json=status_body("AUTHORIZED", processed="2026-01-01T00:00:00Z"))
    assert client.get("/v1/transactions/AGY7E64CE8BD", headers=AGENT).json()["agentHint"] == "raise_delayed_remittance_case"


def test_mobile_money_detected_from_msisdn(client):
    client.mock.get(f"{BASE}/api/v2/transfers/TXN20260510001/status").respond(200, json=status_body(account="251900000014"))
    d = client.get("/v1/transactions/TXN20260510001", headers=AGENT).json()
    assert d["payoutMethod"] == "mobile_wallet" and d["beneficiaryAccountMasked"].endswith("0014")


def test_unknown_reference_is_404(client):
    client.mock.get(f"{BASE}/api/v2/transfers/NOPE123/status").respond(404, json=err("100012", "RESOURCE_NOT_FOUND", "No transfer found"))
    res = client.get("/v1/transactions/NOPE123", headers=AGENT)
    assert res.status_code == 404 and res.json()["upstream"]["traceId"]


def test_upstream_outage_retried_once_then_reported(client):
    r = client.mock.get(f"{BASE}/api/v2/transfers/AGY7E64CE8BD/status").respond(502, json=err("100404", "DOWNSTREAM_SERVICE_ERROR", "down", True))
    res = client.get("/v1/transactions/AGY7E64CE8BD", headers=AGENT)
    assert r.call_count == 2 and res.status_code == 503 and res.json()["retryable"] is True


def test_reference_must_be_alphanumeric(client):
    assert client.get("/v1/transactions/AB%2F..%2Fx", headers=AGENT).status_code in (404, 422)
    assert client.get("/v1/transactions/AB-12", headers=AGENT).status_code == 422


def test_scope_required(client):
    res = client.get("/v1/transactions/AGY7E64CE8BD", headers={"X-User-Scopes": "rates:read"})
    assert res.status_code == 403


# ---------------- rates, channels, beneficiary ----------------
def test_quote_for_telebirr(client):
    r = client.mock.get(f"{BASE}/api/v1/exchange-rates").respond(200, json={"data": [
        {"payoutChannel": "MOBILE_MONEY", "providerCode": "TELEBIRR", "baseCurrency": "USD", "targetCurrency": "ETB", "exchangeRate": 181.25}], **META})
    d = client.get("/v1/quotes", params={"sendAmount": "200", "payoutMethod": "mobile_wallet", "providerCode": "TELEBIRR"}, headers=AGENT).json()
    q = r.calls[0].request.url.params
    assert (q["from"], q["to"], q["payoutChannel"], q["providerCode"]) == ("USD", "ETB", "MOBILE_MONEY", "TELEBIRR")
    assert d["indicativeReceiveAmount"] == {"amount": "36250.00", "currency": "ETB"}
    assert d["fee"] is None and d["indicative"] is True


def test_quote_with_several_rates_selects_none(client):
    client.mock.get(f"{BASE}/api/v1/exchange-rates").respond(200, json={"data": [
        {"payoutChannel": "BANK", "providerCode": None, "exchangeRate": 182},
        {"payoutChannel": "MOBILE_MONEY", "providerCode": "CBE_BIRR", "exchangeRate": 180.5}], **META})
    d = client.get("/v1/quotes", params={"sendAmount": "100"}, headers=AGENT).json()
    assert len(d["rates"]) == 2 and d["selected"] is None and d["indicativeReceiveAmount"] is None


def test_payout_channels_combined_and_cached(client):
    b = client.mock.get(f"{BASE}/api/v1/payout-channels/banks").respond(200, json={"data": [{"name": "Commercial Bank of Ethiopia", "bic": "CBERETAA"}]})
    m = client.mock.get(f"{BASE}/api/v1/payout-channels/mobile-money").respond(200, json={"data": [{"name": "Telebirr", "mobileMoneyCode": "TELEBIRR"}], **META})
    for _ in range(2):
        d = client.get("/v1/payout-channels", headers=AGENT).json()
    assert d["banks"][0]["bic"] == "CBERETAA" and d["mobileMoney"][0]["providerCode"] == "TELEBIRR" and d["cashPickup"] == []
    assert b.call_count == 1 and m.call_count == 1


def test_wallet_name_check(client):
    client.mock.post(f"{BASE}/api/v1/mobile-money/accounts/inquiry").respond(200, json={"data": {
        "mobileMoneyCode": "TELEBIRR", "msisdn": "251900000014", "firstName": "Abdi", "middleName": "Tiruneh", "lastName": "Sonessa"}, **META})
    body = {"type": "mobile_wallet", "providerCode": "TELEBIRR", "msisdn": "251900000014"}
    full = client.post("/v1/beneficiaries/verify", json={**body, "expectedName": "Abdi Sonessa"}, headers=AGENT).json()
    assert full["nameMatch"] == "match" and full["holderInitials"] == "Abdi T. S." and "holderName" not in full
    part = client.post("/v1/beneficiaries/verify", json={**body, "expectedName": "Abdi Kebede"}, headers=AGENT).json()
    assert part["nameMatch"] == "partial"
    none = client.post("/v1/beneficiaries/verify", json={**body, "expectedName": "Meron Alemu"}, headers=AGENT).json()
    assert none["nameMatch"] == "no_match"


def test_wallet_check_validates_input(client):
    res = client.post("/v1/beneficiaries/verify", json={"type": "mobile_wallet", "providerCode": "TELEBIRR", "msisdn": "0911000000", "expectedName": "Abdi"}, headers=AGENT)
    assert res.status_code == 422


def test_error_code_explained(client):
    client.mock.get(f"{BASE}/api/v1/system/error-codes").respond(200, json={"data": [
        {"code": "100607", "reasonCode": "INSUFFICIENT_BALANCE", "category": "Merchant_Financial", "description": "Insufficient merchant balance", "recoverable": False}], **META})
    d = client.get("/v1/error-codes/100607").json()
    assert d["reasonCode"] == "INSUFFICIENT_BALANCE" and d["retryable"] is False


# ---------------- gaps and safety ----------------
@pytest.mark.parametrize("method,path", [("GET", "/v1/customers/search"), ("POST", "/v1/customers/C1/verify-identity"),
                                         ("GET", "/v1/customers/C1/transactions"), ("POST", "/v1/transactions/AB1/requests"),
                                         ("POST", "/v1/fraud/reports"), ("POST", "/v1/notifications/sms"), ("GET", "/v1/payout-locations")])
def test_gaps_answer_501_with_owner(client, method, path):
    res = client.request(method, path, headers=AGENT)
    assert res.status_code == 501 and res.json()["code"] == "NOT_PROVIDED_BY_FASTPAY_CONNECT" and res.json()["suppliedBy"]


def test_adapter_cannot_send_money():
    paths = {(m, r.path) for r in app.routes for m in getattr(r, "methods", [])}
    assert not any("transfers" in p and m == "POST" for m, p in paths)
    assert not hasattr(FastPayConnect, "bank_transfer") and not hasattr(FastPayConnect, "mobile_money_transfer")


def test_admin_console_served(client, tmp_path, settings):
    page = tmp_path / "console.html"
    page.write_text("<!DOCTYPE html><title>console</title>")
    app.dependency_overrides[get_settings] = lambda: settings.model_copy(update={"admin_page": str(page)})
    res = client.get("/admin")
    assert res.status_code == 200 and "console" in res.text and res.headers["x-frame-options"] == "DENY"


def test_admin_console_missing_is_404(client, settings):
    app.dependency_overrides[get_settings] = lambda: settings.model_copy(update={"admin_page": "/nonexistent/x.html"})
    assert client.get("/admin").status_code == 404
