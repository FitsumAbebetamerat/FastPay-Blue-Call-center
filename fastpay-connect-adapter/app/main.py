"""FastPay contact-center adapter.

Implements the contact center's integration contract (fastpay-callcenter-api.yaml)
on top of Fastpay Connect. Endpoints that Fastpay Connect has no data for answer
501 with the system that has to supply them, never with made-up data.

Run:  uvicorn app.main:app --port 8080
Deploy behind the platform API gateway, which authenticates the agent or AI
agent and sets X-User-Scopes. Do not expose this service directly.
"""
from __future__ import annotations

import logging
import re
import uuid
from contextlib import asynccontextmanager
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Path, Query, Request
from pathlib import Path as FilePath

from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field, model_validator

from .config import Settings, config_stamp, get_settings
from .fastpay_client import FastPayConnect, FastPayError
from .mapping import initials_name, map_transfer, mask, name_match

log = logging.getLogger("fastpay_adapter")
REF_RE = r"^[A-Za-z0-9]{1,30}$"


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not hasattr(app.state, "fastpay"):
        app.state.fastpay = FastPayConnect(get_settings())
        app.state.fastpay_stamp = config_stamp()
    yield
    await app.state.fastpay.aclose()


app = FastAPI(title="FastPay Contact Center Adapter", version="1.0.0", lifespan=lifespan,
              description="Contact-center contract on top of Fastpay Connect. Read-only: it cannot send money.")

_origins = [o.strip() for o in get_settings().admin_origins.split(",") if o.strip()]
if _origins:
    app.add_middleware(CORSMiddleware, allow_origins=_origins, allow_methods=["GET", "POST"],
                       allow_headers=["Content-Type", "X-User-Scopes", "X-Call-Id", "X-Request-Id"])


@app.get("/admin", include_in_schema=False)
async def admin_console(settings: Settings = Depends(get_settings)):
    """The configuration console with the API setup wizard. Same origin as the API, so its checks work without CORS."""
    page = FilePath(settings.admin_page)
    if not page.is_absolute():
        page = FilePath(__file__).resolve().parent.parent / page
    if not page.is_file():
        raise HTTPException(404, {"code": "ADMIN_PAGE_MISSING", "message": f"Put the console at {settings.admin_page}"})
    return FileResponse(page, media_type="text/html", headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY"})


# ---------------- shared dependencies ----------------
async def fp(request: Request) -> FastPayConnect:
    """The Fastpay Connect client; rebuilt when the settings file changes (new address or keys from the platform)."""
    st = request.app.state
    stamp = config_stamp()
    if getattr(st, "fastpay_stamp", None) is not None and stamp != st.fastpay_stamp:
        old, st.fastpay, st.fastpay_stamp = st.fastpay, FastPayConnect(get_settings()), stamp
        log.info("Fastpay Connect settings changed: client rebuilt")
        try:
            await old.aclose()
        except Exception:  # noqa: BLE001
            pass
    return st.fastpay


def scopes(x_user_scopes: str = Header(default="")) -> set[str]:
    return set(x_user_scopes.split())


def require(scope: str):
    def check(s: set[str] = Depends(scopes)):
        if scope not in s:
            raise HTTPException(403, {"code": "FORBIDDEN", "message": f"Missing scope {scope}"})
    return check


def correlation(x_call_id: str | None = Header(default=None), x_request_id: str | None = Header(default=None)) -> str:
    return x_call_id or x_request_id or str(uuid.uuid4())


def error_body(code: str, message: str, request_id: str, retryable: bool, upstream: dict | None = None):
    body = {"code": code, "message": message, "requestId": request_id, "retryable": retryable}
    if upstream:
        body["upstream"] = upstream
    return body


@app.exception_handler(FastPayError)
async def fastpay_error(request: Request, exc: FastPayError):
    rid = request.headers.get("x-call-id") or request.headers.get("x-request-id") or str(uuid.uuid4())
    upstream = {"code": exc.code, "reasonCode": exc.reason_code, "traceId": exc.trace_id}
    log.warning("fastpay_error path=%s status=%s code=%s reason=%s trace=%s", request.url.path, exc.http_status, exc.code, exc.reason_code, exc.trace_id)
    if exc.http_status in (401, 403):
        # FastPay rejected *our* credentials: a configuration problem, not the agent's fault.
        return JSONResponse(status_code=502, content=error_body("FASTPAY_AUTH_FAILED", "The contact center could not sign in to Fastpay Connect. Tell your supervisor.", rid, False, upstream))
    if exc.http_status == 404:
        return JSONResponse(status_code=404, content=error_body("NOT_FOUND", exc.description or "Not found in Fastpay Connect.", rid, False, upstream))
    if exc.http_status in (400, 409, 422):
        return JSONResponse(status_code=exc.http_status, content=error_body(exc.reason_code or "INVALID_REQUEST", exc.description, rid, exc.recoverable, upstream))
    status = 504 if exc.http_status == 504 else 503
    return JSONResponse(status_code=status, content=error_body("FASTPAY_UNAVAILABLE", "Fastpay Connect is not answering right now. Try again in a minute, or raise a case.", rid, True, upstream))


@app.exception_handler(HTTPException)
async def http_error(request: Request, exc: HTTPException):
    rid = request.headers.get("x-call-id") or str(uuid.uuid4())
    d = exc.detail if isinstance(exc.detail, dict) else {"code": "ERROR", "message": str(exc.detail)}
    return JSONResponse(status_code=exc.status_code, content=error_body(d["code"], d["message"], rid, False, d.get("upstream")) | ({"suppliedBy": d["suppliedBy"]} if "suppliedBy" in d else {}))


# ---------------- endpoints backed by Fastpay Connect ----------------
@app.get("/v1/health", tags=["Health"])
async def health(client: FastPayConnect = Depends(fp), settings: Settings = Depends(get_settings)):
    try:
        codes = await client.error_codes()
        return {"status": "ok", "system": "fastpay-connect", "environment": settings.environment, "errorCodesLoaded": len(codes)}
    except FastPayError as e:
        return JSONResponse(status_code=503, content={"status": "down", "system": "fastpay-connect", "reason": e.reason_code or e.description})


@app.get("/v1/transactions/{reference}", tags=["Transactions"], dependencies=[Depends(require("transactions:read"))])
async def get_transaction(reference: str = Path(pattern=REF_RE), s: set[str] = Depends(scopes),
                          cid: str = Depends(correlation), client: FastPayConnect = Depends(fp),
                          settings: Settings = Depends(get_settings)):
    """Live status of one payout. Backed by GET /api/v2/transfers/{transactionReference}/status."""
    data = await client.transfer_status(reference, correlation_id=cid)
    out = map_transfer(data or {}, s, settings.stuck_transfer_hours)
    log.info("transfer_status call=%s ref=%s status=%s", cid, mask(reference), out["customerFacingStatus"])
    return out


PayoutMethod = Literal["bank_account", "mobile_wallet"]


@app.get("/v1/quotes", tags=["Rates & Fees"], dependencies=[Depends(require("rates:read"))])
async def get_quote(sendCurrency: str = Query("USD", pattern=r"^[A-Z]{3}$"),
                    receiveCurrency: str = Query("ETB", pattern=r"^[A-Z]{3}$"),
                    sendAmount: Decimal | None = Query(None, gt=0, le=10000),
                    payoutMethod: PayoutMethod | None = None,
                    providerCode: str | None = Query(None, pattern=r"^[A-Z_]{2,30}$"),
                    client: FastPayConnect = Depends(fp)):
    """Indicative exchange rate. Backed by GET /api/v1/exchange-rates.

    Fastpay Connect gives rates but no fee, so `fee` is null: the fee comes from the sending system.
    """
    channel = {"bank_account": "BANK", "mobile_wallet": "MOBILE_MONEY"}.get(payoutMethod or "")
    rates = await client.exchange_rates(from_ccy=sendCurrency, to_ccy=receiveCurrency,
                                        payout_channel=channel, provider_code=providerCode if channel == "MOBILE_MONEY" else None)
    rows = [{"payoutChannel": r.get("payoutChannel"), "providerCode": r.get("providerCode"), "exchangeRate": r.get("exchangeRate")} for r in rates]
    selected = rows[0] if len(rows) == 1 else None
    receive = None
    if selected and sendAmount is not None and selected["exchangeRate"] is not None:
        receive = {"amount": str((sendAmount * Decimal(str(selected["exchangeRate"]))).quantize(Decimal("0.01"), ROUND_HALF_UP)), "currency": receiveCurrency}
    return {
        "rates": rows,
        "selected": selected,
        "sendAmount": {"amount": str(sendAmount), "currency": sendCurrency} if sendAmount is not None else None,
        "indicativeReceiveAmount": receive,
        "fee": None,
        "feeNote": "Fastpay Connect does not return fees. Quote the fee from the sending system.",
        "indicative": True,
        "disclaimer": "Rates are indicative and may differ when the transfer is made.",
        "source": "fastpay-connect",
    }


@app.get("/v1/payout-channels", tags=["Payout"], dependencies=[Depends(require("payout:read"))])
async def payout_channels(client: FastPayConnect = Depends(fp)):
    """Active banks and mobile money wallets. Backed by GET /api/v1/payout-channels/banks and /mobile-money."""
    banks, wallets = await client.bank_channels(), await client.mobile_money_channels()
    return {
        "banks": [{"name": b.get("name"), "bic": b.get("bic")} for b in banks or []],
        "mobileMoney": [{"name": m.get("name"), "providerCode": m.get("mobileMoneyCode")} for m in wallets or []],
        "cashPickup": [],
        "note": "Fastpay Connect pays out to bank accounts and mobile money only. Cash pickup is not offered through it.",
    }


class BeneficiaryCheck(BaseModel):
    type: Literal["bank_account", "mobile_wallet"]
    bic: str | None = Field(None, pattern=r"^[A-Z0-9]{8,11}$")
    accountNumber: str | None = Field(None, pattern=r"^\d{6,20}$")
    providerCode: str | None = Field(None, pattern=r"^[A-Z_]{2,30}$")
    msisdn: str | None = Field(None, pattern=r"^251\d{9}$")
    expectedName: str = Field(min_length=2, max_length=120, description="Name the customer says the recipient has")

    @model_validator(mode="after")
    def fields_for_type(self):
        if self.type == "bank_account" and not (self.bic and self.accountNumber):
            raise ValueError("bank_account needs bic and accountNumber")
        if self.type == "mobile_wallet" and not (self.providerCode and self.msisdn):
            raise ValueError("mobile_wallet needs providerCode and msisdn")
        return self


@app.post("/v1/beneficiaries/verify", tags=["Payout"], dependencies=[Depends(require("beneficiary:verify"))])
async def verify_beneficiary(body: BeneficiaryCheck, s: set[str] = Depends(scopes), client: FastPayConnect = Depends(fp)):
    """Check that a recipient account exists and the name matches what the customer said.

    Backed by POST /api/v1/banks/accounts/inquiry or /mobile-money/accounts/inquiry.
    Agents see a match result and initials, not the full registered name.
    """
    if body.type == "mobile_wallet":
        d = await client.wallet_inquiry(body.providerCode, body.msisdn) or {}
        first, middle, last = d.get("firstName"), d.get("middleName"), d.get("lastName")
        acct = body.msisdn
    else:
        d = await client.bank_account_inquiry(body.bic, body.accountNumber) or {}
        # Bank inquiry response shape is not documented in the example; accept common name fields.
        full = d.get("accountHolderName") or d.get("accountName") or d.get("fullName") or d.get("name") or ""
        parts = full.split()
        first, middle, last = (parts[0] if parts else None), (" ".join(parts[1:-1]) or None), (parts[-1] if len(parts) > 1 else None)
        acct = body.accountNumber
    out = {
        "accountFound": True,
        "nameMatch": name_match(body.expectedName, first, middle, last),
        "holderInitials": initials_name(first, middle, last),
        "accountMasked": mask(acct),
        "source": "fastpay-connect",
    }
    if "pii:unmasked" in s:
        out["holderName"] = " ".join(filter(None, [first, middle, last]))
    return out


@app.get("/v1/error-codes/{code}", tags=["Health"])
async def explain_error(code: str = Path(pattern=r"^\d{6}$"), client: FastPayConnect = Depends(fp)):
    """Plain explanation of a Fastpay Connect error code, for agents and the Copilot."""
    row = (await client.error_codes()).get(code)
    if not row:
        raise HTTPException(404, {"code": "UNKNOWN_ERROR_CODE", "message": f"{code} is not in the Fastpay Connect registry"})
    return {"code": code, "reasonCode": row.get("reasonCode"), "category": row.get("category"),
            "description": row.get("description"), "retryable": bool(row.get("recoverable"))}


# ---------------- contract endpoints Fastpay Connect cannot serve ----------------
GAPS = {
    ("GET", "/v1/customers/search"): "FastPay customer & wallet system (sender app)",
    ("GET", "/v1/customers/{customerId}"): "FastPay customer & wallet system (sender app)",
    ("POST", "/v1/customers/{customerId}/verify-identity"): "FastPay customer & wallet system (sender app)",
    ("GET", "/v1/customers/{customerId}/kyc-status"): "FastPay KYC system",
    ("GET", "/v1/customers/{customerId}/transactions"): "FastPay sending system (customer transfer history)",
    ("GET", "/v1/transactions/{reference}/timeline"): "FastPay sending system (status history)",
    ("POST", "/v1/transactions/{reference}/requests"): "FastPay back office (refund, reversal, cancel, hold)",
    ("POST", "/v1/fraud/reports"): "FastPay fraud team system",
    ("POST", "/v1/notifications/sms"): "FastPay or the platform's notification service",
    ("GET", "/v1/payout-locations"): "Not offered: Fastpay Connect pays to bank accounts and mobile money only",
}


def _gap(system: str):
    async def handler():
        raise HTTPException(501, {"code": "NOT_PROVIDED_BY_FASTPAY_CONNECT",
                                  "message": f"Fastpay Connect has no endpoint for this. Needs: {system}.",
                                  "suppliedBy": system})
    return handler


for (method, path), system in GAPS.items():
    app.add_api_route(path, _gap(system), methods=[method], tags=["Not in Fastpay Connect"],
                      summary=f"Not available yet. Needs: {system}", status_code=501)
