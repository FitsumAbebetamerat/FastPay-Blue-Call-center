"""HTTP client for Fastpay Connect (gateway.fastpayet.com).

Handles the OAuth2 client-credentials token, its refresh, correlation ids,
FastPay's error envelope, and one safe retry for read requests.

The contact center only *reads* from Fastpay Connect. This client deliberately
has no method for POST /banks/transfers or POST /mobile-money/transfers:
agents and the AI voice agent must never be able to send money.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any

import httpx

from .config import Settings


@dataclass
class FastPayError(Exception):
    http_status: int
    code: str = ""
    reason_code: str = ""
    description: str = ""
    recoverable: bool = False
    trace_id: str = ""

    def __str__(self) -> str:  # pragma: no cover - debug helper
        return f"{self.http_status} {self.code} {self.reason_code}: {self.description}"


def parse_error(resp: httpx.Response) -> FastPayError:
    """Turn FastPay's {errors:[...], meta:{traceId}} envelope into FastPayError."""
    try:
        body = resp.json()
    except ValueError:
        return FastPayError(resp.status_code, description=resp.text[:200], recoverable=resp.status_code >= 500)
    err = (body.get("errors") or [{}])[0]
    return FastPayError(
        http_status=resp.status_code,
        code=str(err.get("code", "")),
        reason_code=err.get("reasonCode", ""),
        description=err.get("description", ""),
        recoverable=bool(err.get("recoverable", resp.status_code >= 500)),
        trace_id=(body.get("meta") or {}).get("traceId", ""),
    )


class TokenManager:
    """Caches the access token and refreshes it shortly before expiry."""

    def __init__(self, settings: Settings, http: httpx.AsyncClient):
        self.s = settings
        self.http = http
        self._token: str | None = None
        self._expires_at = 0.0
        self._lock = asyncio.Lock()
        # The docs list form parameters but also say Content-Type must be JSON.
        # Try form first; switch to JSON permanently if the gateway answers 415.
        self._use_json = False

    def invalidate(self) -> None:
        self._token = None
        self._expires_at = 0.0

    async def get(self) -> str:
        if self._token and time.monotonic() < self._expires_at - self.s.token_refresh_margin_seconds:
            return self._token
        async with self._lock:
            if self._token and time.monotonic() < self._expires_at - self.s.token_refresh_margin_seconds:
                return self._token
            payload = {
                "grant_type": "client_credentials",
                "client_id": self.s.client_id,
                "client_secret": self.s.client_secret.get_secret_value(),
                "scope": self.s.scope,
            }
            resp = await self._request_token(payload)
            if resp.status_code == 415 and not self._use_json:
                self._use_json = True
                resp = await self._request_token(payload)
            if resp.status_code != 200:
                raise parse_error(resp)
            data = resp.json()["data"]
            self._token = data["accessToken"]
            self._expires_at = time.monotonic() + int(data.get("expiresIn", 300))
            return self._token

    async def _request_token(self, payload: dict) -> httpx.Response:
        url = f"{self.s.base_url}/api/v1/auth/token"
        if self._use_json:
            return await self.http.post(url, json=payload)
        return await self.http.post(url, data=payload)


class FastPayConnect:
    def __init__(self, settings: Settings, http: httpx.AsyncClient | None = None):
        self.s = settings
        self.http = http or httpx.AsyncClient(timeout=settings.timeout_seconds)
        self.tokens = TokenManager(settings, self.http)
        self._cache: dict[str, tuple[float, Any]] = {}

    async def aclose(self) -> None:
        await self.http.aclose()

    # ---------- low level ----------
    async def _call(self, method: str, path: str, *, correlation_id: str | None = None,
                    params: dict | None = None, json: dict | None = None, auth: bool = True) -> Any:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if correlation_id:
            headers["X-Correlation-ID"] = correlation_id
        url = f"{self.s.base_url}{path}"
        retried_auth = retried_upstream = False
        while True:
            if auth:
                headers["Authorization"] = f"Bearer {await self.tokens.get()}"
            try:
                resp = await self.http.request(method, url, headers=headers, params=params, json=json)
            except httpx.TimeoutException:
                raise FastPayError(504, "100502", "SERVICE_TIMEOUT", "Fastpay Connect did not answer in time", True)
            except httpx.TransportError as exc:
                raise FastPayError(503, "100402", "PAYMENT_SERVICE_CONNECTION_FAILED", f"Cannot reach Fastpay Connect: {type(exc).__name__}", True)
            if resp.status_code < 400:
                return resp.json().get("data")
            err = parse_error(resp)
            if auth and resp.status_code == 401 and not retried_auth:
                self.tokens.invalidate()  # expired or revoked token: get a new one and try once more
                retried_auth = True
                continue
            if method == "GET" and err.recoverable and resp.status_code in (502, 503, 504) and not retried_upstream:
                retried_upstream = True
                await asyncio.sleep(0.5)
                continue
            raise err

    async def _cached(self, key: str, loader):
        hit = self._cache.get(key)
        if hit and time.monotonic() - hit[0] < self.s.reference_cache_seconds:
            return hit[1]
        value = await loader()
        self._cache[key] = (time.monotonic(), value)
        return value

    # ---------- Fastpay Connect operations used by the contact center ----------
    async def transfer_status(self, reference: str, correlation_id: str | None = None) -> dict:
        """GET /api/v2/transfers/{transactionReference}/status (bank and mobile money)."""
        return await self._call("GET", f"/api/v2/transfers/{reference}/status", correlation_id=correlation_id)

    async def exchange_rates(self, *, from_ccy: str = "USD", to_ccy: str = "ETB",
                             payout_channel: str | None = None, provider_code: str | None = None) -> list[dict]:
        params = {"from": from_ccy, "to": to_ccy}
        if payout_channel:
            params["payoutChannel"] = payout_channel
        if provider_code:
            params["providerCode"] = provider_code
        return await self._call("GET", "/api/v1/exchange-rates", params=params) or []

    async def bank_channels(self) -> list[dict]:
        return await self._cached("banks", lambda: self._call("GET", "/api/v1/payout-channels/banks"))

    async def mobile_money_channels(self) -> list[dict]:
        return await self._cached("mm", lambda: self._call("GET", "/api/v1/payout-channels/mobile-money"))

    async def bank_account_inquiry(self, bic: str, account_number: str) -> dict:
        return await self._call("POST", "/api/v1/banks/accounts/inquiry", json={"bic": bic, "accountNumber": account_number})

    async def wallet_inquiry(self, mobile_money_code: str, msisdn: str) -> dict:
        return await self._call("POST", "/api/v1/mobile-money/accounts/inquiry",
                                json={"mobileMoneyCode": mobile_money_code, "msisdn": msisdn})

    async def error_codes(self) -> dict[str, dict]:
        async def load():
            rows = await self._call("GET", "/api/v1/system/error-codes", auth=False) or []
            return {str(r["code"]): r for r in rows}
        return await self._cached("errors", load)
