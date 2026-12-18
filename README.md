# FastPay AI Contact Center

Web platform for agents, supervisors, managers and compliance, connected to FastPay through Fastpay Connect.

| Folder | What it is |
|---|---|
| `platform/` | The platform: role pages, 16 reports, compliance and KYC workspace, screening, AML and fraud monitoring, risk scoring, knowledge base, AI (Claude), staffing and segments, background worker |
| `fastpay-connect-adapter/` | Read-only connector to Fastpay Connect, plus a stand-in FastPay for demos |
| `infra/` | Docker Compose, nginx, PostgreSQL roles, backup/restore, monitoring |
| `docs/PHASE_STATUS.md` | What is built, not connected, or not built in each of the six phases |
| `docs/ARCHITECTURE.md` | **Start here:** addresses per role, reports, security, sizing, how to deploy and run it, what still has to be connected |
| `fastpay-callcenter-api.yaml` | Integration contract, with each endpoint mapped to Fastpay Connect |

## Try it on a laptop (no Docker)

```bash
# 1. stand-in FastPay and the adapter
cd fastpay-connect-adapter && pip install -r requirements.txt
uvicorn tools.mock_fastpay:app --port 9001 &
FASTPAY_BASE_URL=http://127.0.0.1:9001/b2b-test FASTPAY_CLIENT_ID=demo FASTPAY_CLIENT_SECRET=demo-secret uvicorn app.main:app --port 8080 &

# 2. the platform, with SQLite and sample data
cd ../platform && pip install -r requirements.txt
CC_DEMO_PASSWORD='Choose-a-password1' CC_ADAPTER_URL=http://127.0.0.1:8080 uvicorn app.main:app --port 8000
```

Open http://localhost:8000 and sign in as `agent`, `supervisor`, `manager`, `compliance` or `admin` with the password you chose. All sample data is fictional. For OCR install Tesseract; for background jobs run `python -m app.jobs` in a second terminal.

## Deploy on a server

Follow **`INSTALL.md`**: fill in `infra/.env`, add the TLS certificate, `docker compose --env-file .env up -d --build`, then create the first administrator with `python -m app.manage create-user`.

## Tests

`cd platform && pytest -q` (144 tests; set `CC_DATABASE_URL` to a migrated PostgreSQL database to run them there) and `cd fastpay-connect-adapter && pytest -q` (35 tests).
