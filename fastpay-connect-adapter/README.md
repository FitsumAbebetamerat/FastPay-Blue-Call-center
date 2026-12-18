# FastPay Contact Center Adapter (Fastpay Connect)

This service connects the AI Remittance Contact Center (agent desktop, AI voice agent, Copilot) to **Fastpay Connect**, FastPay's B2B payout API (`https://gateway.fastpayet.com/b2b-test`, OpenAPI 3.1, v1.0.0).

It exposes the contact center's own contract (`fastpay-callcenter-api.yaml`) and fills it from Fastpay Connect where Fastpay Connect has the data. Where it doesn't, the endpoint answers **501** and names the system that has to supply it. It never invents data.

**It is read-only.** It has no route to Fastpay Connect's `POST /banks/transfers` or `POST /mobile-money/transfers`, so no agent and no AI can send money through the contact center. A test checks this.

## How the contact center lines up with Fastpay Connect

| Contact-center need | Adapter endpoint | Fastpay Connect endpoint | Fit |
|---|---|---|---|
| Transfer status for the caller | `GET /v1/transactions/{reference}` | `GET /api/v2/transfers/{transactionReference}/status` | Direct |
| Exchange rate question | `GET /v1/quotes` | `GET /api/v1/exchange-rates` | Partial: rate only, **no fee**; rates are indicative |
| Where can the recipient be paid | `GET /v1/payout-channels` | `GET /api/v1/payout-channels/banks` + `/mobile-money` | Direct (bank and wallet; **no cash pickup**) |
| Wrong-beneficiary disputes | `POST /v1/beneficiaries/verify` | `POST /api/v1/banks/accounts/inquiry`, `POST /api/v1/mobile-money/accounts/inquiry` | Direct |
| Explain an error to the agent | `GET /v1/error-codes/{code}` | `GET /api/v1/system/error-codes` (public, 60 codes) | Direct |
| Find and verify the caller | `/v1/customers/search`, `/verify-identity` | none | **Gap**: FastPay customer & wallet (sender) system |
| Caller's transfer history | `/v1/customers/{id}/transactions` | none (status by reference only) | **Gap**: FastPay sending system |
| KYC status | `/v1/customers/{id}/kyc-status` | none | **Gap**: FastPay KYC system |
| Refund, reversal, cancel, hold | `/v1/transactions/{ref}/requests` | none | **Gap**: FastPay back office |
| Fraud report | `/v1/fraud/reports` | none | **Gap**: FastPay fraud system |
| SMS to customer | `/v1/notifications/sms` | none | **Gap**: FastPay or platform notifications |
| Status-change push | webhooks | none (polling only) | **Gap**: the adapter polls instead (see below) |

### Status mapping

Agents and the AI only read out the **approved message**. The raw FastPay status is returned only to tokens with `compliance:read` or `operations:read`.

| Fastpay Connect | Customer-facing | Approved message | Final? | Check again |
|---|---|---|---|---|
| `AUTHORIZED` | in_progress | Your transfer is on its way and is being credited to the recipient. | no | 60 s |
| `COMPLETED` | paid | Your transfer has been paid to the recipient. | yes | – |
| `REVERSED` | reversed | Your transfer was returned. We'll explain the next steps. | yes | – |
| `FAILED` | unsuccessful | Your transfer could not be completed. We'll help you with the next steps. | yes | – |
| `CANCELLED` | cancelled | Your transfer was cancelled. | yes | – |
| `SUSPENDED` | under_review | Your transfer is going through a standard check. | no | 1 h |
| `TIMEOUT` | in_progress | We're confirming the final status with the receiving bank or wallet. | no | 2 min |
| `UNKNOWN` / anything new | in_progress | (same) | no | 5 min |

`TIMEOUT`, `UNKNOWN` and unrecognised values set `agentHint: raise_case_if_not_final_soon`. Any transfer still not final `FASTPAY_STUCK_TRANSFER_HOURS` (default 24) after `processedAt` sets `agentHint: raise_delayed_remittance_case`.

## What the adapter handles for you

- **Sign-in:** OAuth2 client credentials at `POST /api/v1/auth/token` with scope `unified_fastpay_payout_scope`. Tokens last about 300 s; the adapter caches them and refreshes 30 s early. On a 401 it gets a new token and retries once. FastPay's docs list *form* parameters but also say requests must be JSON, so the adapter sends form first and switches to JSON if the gateway answers 415.
- **Tracing:** the call id (`X-Call-Id`) is sent as `X-Correlation-ID`, and FastPay's `traceId` is returned in errors, so any call can be traced end to end.
- **Errors:** FastPay's `{errors:[{code, reasonCode, recoverable}], meta:{traceId}}` envelope becomes the contract's error format. If FastPay rejects the adapter's own credentials, agents see "could not sign in to Fastpay Connect, tell your supervisor" (502), not an access error.
- **Retries:** read requests that fail with a recoverable 502/503/504 are retried once. Nothing that changes state is retried.
- **Privacy:** account numbers and wallet numbers are masked. Account-holder names come back as a match result and initials ("Abdi T. S."). Full values only for `pii:unmasked`.
- **Caching:** payout channels and the error-code registry are cached for 15 minutes.

## Set up the connection (admin page)

The adapter serves the configuration console at **`/admin`**. Open **API setup** in the sidebar for a six-step guide:

1. **Environment**: Fastpay Connect test (UAT) address from FastPay's docs, or the live address FastPay gives you.
2. **Sign-in details**: client ID, and where the secret is stored. The page never saves the secret.
3. **Test the connection**: six read-only checks (gateway, sign-in, payout channels, exchange rates, wallet name check, transfer status), run **through the adapter** (recommended), **from the browser** (secret typed once, kept in memory only), or as **copyable terminal commands**. Failures say what to do in plain words.
4. **Choose features**: what agents and the AI may use, and which FastPay systems are still missing.
5. **Status updates**: how often to check transfers with open cases, and the approved message for each status.
6. **Review & finish**: checklist plus a ready-made `.env` for the adapter.

Protect `/admin` at the API gateway so only administrators can open it. To open the console from another site, list it in `FASTPAY_ADMIN_ORIGINS`.

### Try it without FastPay credentials

`tools/mock_fastpay.py` is a stand-in that answers like Fastpay Connect (examples from its docs). Demo only.

```bash
uvicorn tools.mock_fastpay:app --port 9001 &
FASTPAY_BASE_URL=http://127.0.0.1:9001/b2b-test FASTPAY_CLIENT_ID=demo FASTPAY_CLIENT_SECRET=demo-secret \
  uvicorn app.main:app --port 8080
# open http://localhost:8080/admin#apisetup
```

## Run it

```bash
cp .env.example .env          # then set FASTPAY_CLIENT_ID / FASTPAY_CLIENT_SECRET from the vault
pip install -r requirements.txt
uvicorn app.main:app --port 8080
# interactive docs: http://localhost:8080/docs
pytest -q                      # 35 tests against a mocked Fastpay Connect
```

Or with Docker: `docker build -t fastpay-cc-adapter . && docker run --env-file .env -p 8080:8080 fastpay-cc-adapter`.

Put the adapter **behind the platform API gateway**. The gateway authenticates the agent or AI agent and sets `X-User-Scopes` (for example `transactions:read rates:read payout:read beneficiary:verify`). The adapter trusts that header, so it must not be reachable directly.

## Before go-live: questions for FastPay

1. **Fees:** Fastpay Connect returns rates but no fee. Which system quotes fees to customers?
2. **Customer side:** which API gives customer lookup by phone, identity checks and a customer's transfer history? Fastpay Connect only knows payouts by reference.
3. **References:** the status endpoint needs the partner `transactionReference`. Is that the reference customers see in the FastPay app, or a different one? If different, we need a lookup.
4. **Refunds, reversals, holds:** is there an API for back-office requests, or should cases go to FastPay operations by email/ticket?
5. **Push updates:** is a webhook planned? Until then the platform polls `GET /api/v2/transfers/{ref}/status` for transfers with open cases, using the check-again times above.
6. **Token request format:** form or JSON (the docs say both)?
7. **Bank account inquiry:** the response fields aren't in the docs' example; the adapter accepts `accountHolderName`, `accountName`, `fullName` or `name`. Please confirm.
8. **Production:** base URL, client id, IP allow-listing and rate limits.

Response shapes used in the tests are copied from the examples in Fastpay Connect's OpenAPI document.
