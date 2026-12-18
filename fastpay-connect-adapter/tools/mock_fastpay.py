"""Local stand-in for Fastpay Connect, for demos and wizard testing without FastPay credentials.

Responses copy the examples in Fastpay Connect's OpenAPI document (v1.0.0).
NOT FastPay: never point production at this.

Run:   uvicorn tools.mock_fastpay:app --port 9001
Then:  FASTPAY_BASE_URL=http://127.0.0.1:9001/b2b-test FASTPAY_CLIENT_ID=demo FASTPAY_CLIENT_SECRET=demo-secret uvicorn app.main:app --port 8080
"""
import secrets
import time
import uuid
from datetime import datetime, timezone

from fastapi import FastAPI, Header, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

CLIENT_ID, CLIENT_SECRET, SCOPE = "demo", "demo-secret", "unified_fastpay_payout_scope"
P = "/b2b-test"
app = FastAPI(title="Mock Fastpay Connect (demo only)")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])
TOKENS: dict[str, float] = {}


def meta():
    return {"traceId": str(uuid.uuid4()), "timestamp": datetime.now(timezone.utc).isoformat()}


def err(status, code, reason, desc, recoverable=False):
    return JSONResponse(status_code=status, content={"errors": [{"code": code, "source": "GATEWAY", "reasonCode": reason, "description": desc, "recoverable": recoverable, "details": None}], "meta": meta()})


def authed(authorization: str | None):
    tok = (authorization or "").removeprefix("Bearer ").strip()
    return TOKENS.get(tok, 0) > time.time()


@app.post(P + "/api/v1/auth/token")
async def token(request: Request):
    ct = request.headers.get("content-type", "")
    body = await request.json() if ct.startswith("application/json") else dict(await request.form())
    if body.get("grant_type") != "client_credentials" or body.get("client_id") != CLIENT_ID or body.get("client_secret") != CLIENT_SECRET:
        return err(401, "100103", "INVALID_CREDENTIALS", "Invalid credentials provided")
    if body.get("scope") != SCOPE:
        return err(403, "100201", "ACCESS_DENIED", "Access denied - insufficient permissions")
    t = secrets.token_urlsafe(24)
    TOKENS[t] = time.time() + 300
    return {"data": {"accessToken": t, "expiresIn": 300, "tokenType": "Bearer"}, "meta": meta()}


@app.get(P + "/api/v1/system/error-codes")
async def error_codes():
    rows = [("100101", "AUTHENTICATION_FAILED", 401, "Authentication", False, "Authentication credentials are invalid"),
            ("100103", "INVALID_CREDENTIALS", 401, "Authentication", False, "Invalid credentials provided"),
            ("100201", "ACCESS_DENIED", 403, "Authorization", False, "Access denied - insufficient permissions"),
            ("100012", "RESOURCE_NOT_FOUND", 404, "Validation", False, "Requested resource not found"),
            ("100607", "INSUFFICIENT_BALANCE", 422, "Merchant_Financial", False, "Insufficient merchant balance")]
    return {"data": [{"code": c, "reasonCode": r, "httpStatus": h, "category": cat, "recoverable": rec, "description": d} for c, r, h, cat, rec, d in rows], "meta": meta()}


@app.get(P + "/api/v1/payout-channels/banks")
async def banks(authorization: str | None = Header(None)):
    if not authed(authorization):
        return err(401, "100101", "AUTHENTICATION_FAILED", "Authentication credentials are invalid")
    return {"data": [{"name": "Commercial Bank of Ethiopia", "bic": "CBERETAA"}], "meta": meta()}


@app.get(P + "/api/v1/payout-channels/mobile-money")
async def wallets(authorization: str | None = Header(None)):
    if not authed(authorization):
        return err(401, "100101", "AUTHENTICATION_FAILED", "Authentication credentials are invalid")
    return {"data": [{"name": "Telebirr", "mobileMoneyCode": "TELEBIRR"}], "meta": meta()}


@app.get(P + "/api/v1/exchange-rates")
async def rates(authorization: str | None = Header(None), payoutChannel: str | None = None, providerCode: str | None = None):
    if not authed(authorization):
        return err(401, "100101", "AUTHENTICATION_FAILED", "Authentication credentials are invalid")
    rows = [{"payoutChannel": "BANK", "providerCode": None, "baseCurrency": "USD", "targetCurrency": "ETB", "exchangeRate": 182},
            {"payoutChannel": "MOBILE_MONEY", "providerCode": "CBE_BIRR", "baseCurrency": "USD", "targetCurrency": "ETB", "exchangeRate": 180.5},
            {"payoutChannel": "MOBILE_MONEY", "providerCode": "TELEBIRR", "baseCurrency": "USD", "targetCurrency": "ETB", "exchangeRate": 181.25}]
    rows = [r for r in rows if (not payoutChannel or r["payoutChannel"] == payoutChannel) and (not providerCode or r["providerCode"] == providerCode)]
    return {"data": rows, "meta": meta()}


@app.post(P + "/api/v1/mobile-money/accounts/inquiry")
async def wallet_inquiry(request: Request, authorization: str | None = Header(None)):
    if not authed(authorization):
        return err(401, "100101", "AUTHENTICATION_FAILED", "Authentication credentials are invalid")
    b = await request.json()
    if not str(b.get("msisdn", "")).startswith("251"):
        return err(400, "100001", "VALIDATION_FAILED", "Request validation failed", True)
    if b["msisdn"] != "251900000014":
        return err(404, "100012", "RESOURCE_NOT_FOUND", "The requested resource was not found")
    return {"data": {"mobileMoneyCode": b.get("mobileMoneyCode"), "msisdn": b["msisdn"], "firstName": "Abdi", "middleName": "Tiruneh", "lastName": "Sonessa"}, "meta": meta()}


@app.post(P + "/api/v1/banks/accounts/inquiry")
async def bank_inquiry(request: Request, authorization: str | None = Header(None)):
    if not authed(authorization):
        return err(401, "100101", "AUTHENTICATION_FAILED", "Authentication credentials are invalid")
    return {"data": {"accountNumber": (await request.json()).get("accountNumber"), "accountHolderName": "Kibrom Abrha Abay"}, "meta": meta()}


@app.get(P + "/api/v2/transfers/{ref}/status")
async def status(ref: str, authorization: str | None = Header(None)):
    if not authed(authorization):
        return err(401, "100101", "AUTHENTICATION_FAILED", "Authentication credentials are invalid")
    if ref != "TXN20260510001":
        return err(404, "100012", "RESOURCE_NOT_FOUND", "No transfer found for the given transaction reference")
    return {"data": {"transactionReference": ref, "paymentMethod": "Telebirr", "sourceCurrency": "USD", "sourceAmount": 1000, "payoutCurrency": "ETB",
                     "payoutAmount": 178000, "exchangeRate": 178, "feeAmount": 0.25, "accountNumber": "251900000014", "processorReference": "M123456789",
                     "status": "COMPLETED", "responseDescription": "The transfer has been completed successfully.", "processedAt": "2026-06-09T12:00:10Z"}, "meta": meta()}
