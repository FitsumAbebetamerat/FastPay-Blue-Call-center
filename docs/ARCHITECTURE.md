# FastPay AI Contact Center: architecture and operations

**Status:** second release (1 December 2026). All six phases have working, tested engines: see `docs/PHASE_STATUS.md` for item-by-item status. Items that need outside accounts (SIP trunk, speech provider, Claude API key, identity-verification vendor, FastPay customer APIs) are built as integration points and labelled "not connected".

## 1. Who uses what

All staff use one web address. After signing in, each person goes to the page for their role and can only open the pages and data that role allows.

| Address | Who | What they do there |
|---|---|---|
| `https://<domain>/login` | Everyone | Sign in |
| `https://<domain>/agent` | Agents (and supervisors) | Agent desktop: call handling, AI Copilot, **live transfer lookup** from Fastpay Connect, *My open cases* |
| `https://<domain>/supervisor` | Supervisors, managers | Team status, calls in the last hour, **approve or reject** refunds/reversals/holds, reassign cases at risk, review AI-handled calls |
| `https://<domain>/manager` | Managers, compliance, supervisors, admins | Analytics overview and **16 reports**, filters, CSV export, print |
| `https://<domain>/compliance` | Compliance officers | Screening matches, AML and fraud alerts, KYC reviews, Customer 360 with risk, documents, linked customers and AI investigation assistant, watchlist import, rules and thresholds |
| `https://<domain>/ivr` | Administrators, managers (edit); supervisors (view, test) | IVR call flow designer, test phone, prompts and recordings, versions, recent IVR calls |
| `https://<domain>/knowledge` | Everyone | Ask approved procedures (answers cite sources); supervisors and above add documents, managers and compliance approve |
| `https://<domain>/admin` | Administrators | Configuration console and the Fastpay Connect **API setup** wizard |
| `https://<domain>/staff` | Administrators | **Staff & access**: add staff, roles, two-step sign-in, unlock, security policy |
| `https://<domain>/account` | Everyone | Own password, two-step sign-in, sign out everywhere, recent sign-ins |

Who can open which page:

| Page | Agent | Supervisor | Manager | Compliance | Admin |
|---|:-:|:-:|:-:|:-:|:-:|
| /agent | ✓ | ✓ | | | |
| /supervisor | | ✓ | ✓ | | |
| /manager | | ✓ | ✓ | ✓ | ✓ |
| /compliance | | | | ✓ | |
| /knowledge | ✓ | ✓ | ✓ | ✓ | ✓ |
| /ivr | | ✓ (view) | ✓ | | ✓ |
| /admin | | | | | ✓ |

The manager page also has **Staffing (Erlang C)**, **Customer segments**, **Scheduled reports**, **Platform settings** (SLA, routing; AI and telephony for admins) and **AI activity**.

## 1b. Added on 17 December 2026

- **Staff access control** (`app/access.py`, `app/api_access.py`): two-step sign-in (TOTP; secrets encrypted with a key derived from `CC_SECRET_KEY`), idle and absolute session limits, sign out everywhere (session version), office-IP rule for administrators, password policy and database lockout. A person whose password is temporary or expired, or who still needs two-step sign-in, can only reach My account until it's fixed.
- **Firewalls** (`infra/firewall`): nftables for the app server and the PBX, fail2ban, Asterisk SIP ACL.
- **Call forecast** (`analytics.forecast`, Reports › Call forecast) feeding Erlang C staffing.
- **Adverse media** (`app/adverse_media.py`, Compliance › Adverse media and Customer 360).
- **Connectors** (`app/speech.py`, `app/idv.py`, Platform settings › Connectors): speech per language, identity verification with signed callbacks (`POST /api/idv/callback`, public, HMAC-authenticated).
- **AI voice agent** (`app/voice_agent.py`, `voice-agent` service on 9093): Asterisk `AudioSocket` → speech-to-text → fixed rules → Claude (grounded) → text-to-speech; `fastpay-ai-after` AGI step tells the dialplan whether to queue the caller for a person. Text test on IVR › AI agent test.

## 2. Reports

| Group | Report | Who can run it |
|---|---|---|
| Contact center | Daily calls and handling (people vs AI, containment, waiting, handle time, CSAT) | Manager, supervisor, admin |
| | Agent performance | Manager, supervisor |
| | Calls by language | Manager, supervisor, admin |
| | Why customers call | Manager, supervisor, admin |
| | AI calls waiting for review | Supervisor, manager |
| Cases | Case SLA compliance | Manager, supervisor, compliance |
| | Open case backlog by age | Manager, supervisor, compliance |
| KYC & compliance | **KYC disabled and restricted accounts** (reason, since, days, next action, owner team; filters for status, reason, minimum days) | Manager, supervisor, compliance |
| | ID documents expiring soon | Manager, supervisor, compliance |
| | KYC verifications waiting | Manager, compliance |
| | KYC status by country | Manager, compliance |
| | High and critical risk customers | Compliance only |
| Transfers | Transfer status overview | Manager, supervisor, compliance |
| | Transfers not final (after N hours) | Manager, supervisor, compliance |
| | Corridors and payout channels | Manager, compliance |
| Administration | Audit log | Admin, compliance |

**Data protection built into the reports**
- Names show as initials and phone numbers are masked for everyone except Compliance.
- Screening matches and fraud holds appear to non-compliance roles as *Compliance hold (details restricted)*, so nobody outside Compliance learns about a sanctions or fraud review (no tipping-off).
- Raw Fastpay Connect statuses (e.g. `SUSPENDED`) are shown only to managers and compliance; everyone else sees the customer-facing status.
- Every report view and CSV download is written to the audit log. CSV cells are protected against spreadsheet formula injection.

To add a report: write one function in `platform/app/reports.py` and register it in `REPORTS` with the roles that may run it. The pages pick it up automatically.

## 3. How it fits together

```mermaid
flowchart LR
  subgraph Internet
    U[Staff browsers]
  end
  subgraph DMZ
    P[nginx proxy<br/>TLS, rate limits]
  end
  subgraph App["Application network"]
    PL[Platform<br/>FastAPI: pages, reports,<br/>approvals, audit]
    AD[FastPay adapter<br/>read-only]
  end
  subgraph Data["Data network (no internet)"]
    DB[(PostgreSQL 16)]
  end
  subgraph FastPay
    FC[Fastpay Connect API]
    FS[Sender / KYC / back-office<br/>systems - APIs to come]
  end
  subgraph Telephony["Telephony (to connect)"]
    PBX[Asterisk / FreeSWITCH<br/>SIP trunk]
    VA[AI voice agent<br/>STT, LLM, TTS]
  end
  U -->|HTTPS 443| P --> PL
  PL --> DB
  PL -->|role-based scopes| AD -->|OAuth2| FC
  PBX -. call events .-> PL
  VA -. transfer lookups .-> AD
  FS -. customer and KYC sync .-> PL
```

**Containers** (`infra/docker-compose.yml`)

| Service | Purpose | Networks | Exposed |
|---|---|---|---|
| `proxy` (nginx 1.27) | TLS, HTTP→HTTPS, login rate limit, blocks `/metrics` and API docs from outside | frontend | 80, 443 |
| `platform` | Pages, sign-in, reports, supervisor actions, FastPay proxy | frontend, backend, data | no |
| `adapter` | Fastpay Connect connector (token, mapping, masking). Cannot send money | backend, egress | no |
| `db` (PostgreSQL 16) | All platform data | data (internal) | no |
| `migrate` | Applies database migrations, then exits | data | no |
| `ivr` | FastAGI IVR server for Asterisk (port 4573, PBX network only) | data, backend | 4573 to the PBX only |
| `worker` | Background jobs: SLA escalation and reports (5 min), AML and fraud monitoring (hourly), rescreening, KYC lifecycle and risk (daily) | data | no |
| `mock-fastpay` *(profile demo)* | Stand-in FastPay for demos | backend | no |
| `prometheus`, `grafana` *(profile monitoring)* | Metrics and alerts | frontend | via proxy, internal IPs only |

Only the proxy is reachable from outside. The database network and the platform–adapter network have no internet access; only the adapter can reach FastPay.

## 3a. IVR

```
Caller -> SIP trunk -> Asterisk -> AGI(agi://ivr:4573) -> IVR engine (platform database, Fastpay Connect via the adapter)
                                   <- prompts to play, keys to collect
                                   <- IVR_ROUTE / IVR_QUEUE / IVR_INTENT / IVR_LANG / IVR_PRIORITY / IVR_SESSION / IVR_CUSTOMER
       Asterisk dialplan -> Queue(CS-<language>) for people, or the AI voice agent
```

* **Default flow:** language (6) → welcome → business-hours check → main menu: 1 transfer status (known caller: date of birth, then latest transfer; otherwise reference digits), 2 exchange rates, 3 how to send, 4 fraud (priority 10 straight to people or a priority callback), 5 identity documents, 0 a person.
* **Safety:** callers hear only the customer-facing status, never amounts, names or compliance reasons. Date of birth is never logged. If FastPay or the IVR fails, the caller goes to a person.
* **Changing the flow:** the IVR page → Start a draft → edit nodes, keys and prompts → Check → Save. Someone other than the last editor publishes. Test any version on the test phone first.
* **Recordings:** IVR page → Prompts & recordings → download the CSV for translators and the studio; files go in `sounds/fastpay/<en|am|om|ti|ar|fr>/<prompt>.wav` on the phone server. Until a language has text, callers hear English.
* **Reports:** IVR performance (self-service rate, hand-offs, hang-ups) and IVR menu choices.

## 4. Security

| Area | What's in place |
|---|---|
| Sign-in | Passwords hashed with PBKDF2-SHA256 (310,000 rounds). Account locks for 15 minutes after 5 failures; nginx also limits `/login` to 10 requests a minute per address. |
| Sessions | Signed token in an `HttpOnly`, `Secure`, `SameSite=Strict` cookie, 8 hours. Changes (POST) must come from the same site. |
| Roles | Checked on every page and every API call, not just in the menus. |
| Separation of duties | Nobody can approve their own request. Holds, and refunds or reversals over 1,000 USD, need a manager or compliance officer. |
| FastPay access | The browser never talks to the adapter. The platform sets the adapter's scopes from the user's role and ignores any scopes the browser sends. |
| Four-eyes | Confirming a sanctions match, approving EDD and high-risk KYC reviews, and approving knowledge documents all need a second, different person. |
| AI | Personal data masked before it leaves (configurable); every reply checked for unsupported facts; full AI log; any AI feature can be switched off. |
| Database | Two roles. `cc_owner` runs migrations; the app runs as `cc_app`, which can't change the schema and can only **add to and read** the audit log (tested: UPDATE/DELETE on `audit_log` are refused). |
| Transport | TLS 1.2+ with HSTS. Security headers (no framing, no sniffing, strict referrer). |
| Secrets | Only in the server's `.env` (chmod 600) or your vault. The app refuses to start in production with the development secret key. Demo users and sample data are refused in production. |

**Before production, add:** single sign-on with MFA (Azure AD, Google Workspace or Keycloak) in front of the platform; this release has username/password only. Also add a WAF or the office/VPN allow-list for `/admin` (template in `nginx.conf`).

## 5. Sizing and hosting

Keep customer data in-country or in an approved region, as your regulator requires. On-premises, private cloud and a local cloud region all work: everything runs in standard containers.

| Stage | Setup | Server size (starting point) |
|---|---|---|
| UAT / pilot (up to ~30 agents) | Everything on one VM with Docker Compose | 4 vCPU, 16 GB RAM, 200 GB SSD |
| Production, phase 1 | App VM (proxy, platform, adapter) + separate database VM, or a managed PostgreSQL | App: 4 vCPU / 8 GB. DB: 4 vCPU / 16 GB / 500 GB SSD |
| Production, growth | 2+ app VMs behind a load balancer, PostgreSQL primary + standby, Kubernetes optional | Scale the platform horizontally; it keeps no state in memory except the login-attempt counter |

Telephony and the AI voice agent need their own capacity (see section 7); size them after the call-volume forecast.

**Availability targets:** 99.9% for the web platform. Recovery point (RPO) 24 h with nightly backups, 15 minutes once PostgreSQL WAL archiving is turned on. Recovery time (RTO) 4 h on a rebuilt server.

## 6. Running it

**First deployment (UAT)**
1. Install Docker Engine and the Compose plugin on the server. Copy the `fastpay-callcenter` folder to `/opt/fastpay-cc`.
2. `cd infra && cp .env.example .env && chmod 600 .env`. Fill in the passwords (`openssl rand -hex 32` for each) and the Fastpay Connect client ID and secret.
3. Put the TLS certificate in `infra/nginx/certs/` (`fullchain.pem`, `privkey.pem`).
4. `docker compose --env-file .env up -d --build`. The `migrate` service creates the tables, then the platform starts.
5. Create the first administrator: `docker compose exec platform python -m app.manage create-user <name> admin "<Full name>"`. Then open `https://<domain>/login`. For a demo with sample data, set `CC_SEED_DEMO_DATA=true` and `CC_DEMO_PASSWORD` **before the first start**, and add `--profile demo` to use the stand-in FastPay.
6. Sign in as admin, open **API setup**, and run the checks against Fastpay Connect.

**Every day:** `scripts/backup.sh` from cron (keeps 14 days; copy `infra/backups` off the server). Watch the Grafana alerts: platform down, overdue cases over 50, more than 10 approvals waiting, or no calls for an hour during business hours.

**Updates:** `git pull && docker compose --env-file .env up -d --build`. Migrations run automatically before the new platform starts.

**Restore:** `scripts/restore.sh backups/cc-YYYYMMDD-HHMM.dump`. It asks you to type RESTORE, then replaces the database.

**Health:** `GET /healthz` (checks the database), `GET /metrics` (Prometheus, internal only).

## 7. What still has to be connected

See `docs/PHASE_STATUS.md` for the full list. In short: Fastpay Connect credentials; FastPay customer, KYC and back-office APIs (until then: CSV import of customers); a SIP trunk and Asterisk server (templates in `infra/asterisk/`); a speech provider for the six languages; a Claude API key; an identity-verification vendor; the real UN list and your own lists; SSO with MFA; SMTP for report emails.

## 8. Code layout

```
fastpay-callcenter/
  platform/                 FastAPI platform (pages, reports, approvals, audit)
    app/                    config, db, models, security, reports, seed, main, api_v2
    web/                    login, agent, supervisor, manager, admin pages + nav.js
    app/                    + screening, monitoring (AML+fraud), risk, kyc, ai, knowledge, sla, telephony, analytics, jobs, settings_store, ivr, fastagi
    sample_data/            fictional UN-format list, internal and PEP lists
    migrations/             Alembic (0001 schema, 0002 least-privilege grants, 0003 phases 1-6, 0004 IVR)
    tests/                  79 tests
  fastpay-connect-adapter/  Fastpay Connect connector (35 tests) + stand-in FastPay
  infra/                    docker-compose.yml, nginx, postgres roles, backup/restore, monitoring, asterisk templates
  docs/ARCHITECTURE.md      this file
  docs/PHASE_STATUS.md      what is built, not connected or not built, per phase
  fastpay-callcenter-api.yaml  integration contract
```
