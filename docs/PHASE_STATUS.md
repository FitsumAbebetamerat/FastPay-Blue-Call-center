# Phase status: 24 December 2026 (8.4.7: tenants, calling policy and spend, emergency calls, exports, languages, licensing)

**8.4.7 (24 Dec 2026):** strict multi-tenancy (ORM filter + PostgreSQL row-level security, per-tenant settings, branding, domain, files, phone-system namespaces); outbound calls to any country decided per call by the platform (rules, limits, budgets, cut-off, alerts); emergency calls with location (PIDF-LO), call-back number and instant alerts; branded Excel/PDF exports; live SLA countdowns; 12 languages (drafts) with right-to-left Arabic; own prompts and hold music, codec licensing checks (docs/LICENSING.md). 208 tests on SQLite and PostgreSQL.

**8.4.6 (24 Dec 2026):** carriers in any country with destinations, number formats, test call and database storage (old pbx.env carriers imported once); outbound dialing by country with blocked prefixes and a call limit; inbound numbers in any format turned into +E.164 with service lines; SLA engine on UTC instants (overnight shifts, daylight saving, holidays) with a server-side calculator; Workspace for agents, supervisors (team, alerts, listen/whisper/barge, move calls) and managers (operations, carriers, routing). 193 platform tests. **Still not built:** emergency-number routing, live carrier test.

**Built** = working code with automated tests (tested on SQLite and on PostgreSQL 16 as the restricted app account).
**Not connected** = the integration point exists, but it needs an outside account, vendor or hardware we don't have yet. It is labelled as such in the product and never pretends to work.
**Not built** = still to do.

All data in the demo is fictional, including the sample watchlists. Tests: platform 144, adapter 35, plus end-to-end tests against Asterisk 24: two browsers (13 checks) and PBX features (12 checks).

## Phase 1: Core platform & contact center

| Item | Status | Notes |
|---|---|---|
| Infrastructure | Built | Docker Compose: proxy, platform, background worker, adapter, PostgreSQL, monitoring. Images not yet built on a real server |
| Authentication & authorization | Built | 5 roles, permissions on every page and API, audit. 17 Dec: Staff & access page (add staff with one-time password, roles, disable, reset, unlock, reset two-step, sign out everywhere); two-step sign-in with authenticator apps (TOTP, required for chosen roles, always for admins); idle timeout, 12-hour maximum session, sign out everywhere; office-IP rule for admin accounts; password policy (length, mix, no reuse of last 5, expiry, forced change); lockout stored in the database. **Single sign-on (SSO): not built** |
| Customer management | Built | Search, Customer 360, CSV import from FastPay (screened and risk-scored on import). Live sync API: needs FastPay |
| Telephony integration | Built (tested on Asterisk 24, carriers not connected) | Routing-decision API and call-event intake with token; Asterisk dialplan and queue templates. 17 Dec 2026: dial pad on the agent desktop (keypad, colleagues, team lines, call a customer by ID without seeing the full number, call back after a call, tones during a call), internal extensions (extension_base + user id) and team lines 2001-2004, outbound limited to US/Canada with Caribbean and premium-rate area codes blocked, every call audited; click-to-call through Asterisk ARI (`CC_ARI_URL`), tested against a simulated ARI only; `from-agents` dialplan with primary/backup carrier failover and a `pjsip.conf` template for two carriers and agents' phones. Until ARI is set the dial pad runs in practice mode and dials nothing. 18 Dec 2026: **FastCC = Asterisk 24.0.0 LTS included as source** (`infra/asterisk/source`, with pjproject/jansson/libjwt and checksums) plus `install-asterisk.sh` (build, config from `pbx.env`, staff phones from a CSV, check) and full configuration: TLS-only SIP, two carriers, call recording, queue announcements and hold music, call-back voicemail, conference rooms, transfers, supervisor listen/coach/join, desk-phone codes, ARI, Prometheus metrics, hang-up report to the platform, agent desktop status pauses the phone in every queue. Built and run here; inbound IVR→queue→agent, AI fallback, click-to-call, toll-fraud block, queue pause, supervisor listen and TLS tested with simulated carriers and phones. **Missing:** real carriers and phones, SRTP with real devices, public-CA certificate, load test |
| Phone system (PBX) configuration | Built (tested on Asterisk 24, no real carriers) | 18 Dec 2026: Phone system page: extensions for everyone (new Office role with a My phone page), number routing open/closed, queues/ACD with skill levels, ring and hunt groups, hours and holidays, forwarding, follow-me, do not disturb (at once), pickup, intercom, paging, park, voicemail (email needs an email server on the PBX), blocklist, speed dials. Admin / manager / supervisor-for-team permissions, all audited. FastCC applies changes within a minute, checks the version is live, rolls back if not. Recordings in the platform since 8.6.3 (Calls & recordings: find, play, download, access by role, audit, keep rule). **Missing:** voicemail email server set-up |
| Browser phones and live monitor | Built (tested with real browsers on Asterisk 24, no real carriers) | 18 Dec 2026: the phone is built into the agent, supervisor, manager and compliance pages (SIP over WebSocket through nginx, encrypted WebRTC voice): ring with who is calling, answer, mute, hold, keypad, blind transfer, headset choice, no-audio warning, click-to-call answers by itself. Desk phones and softphone apps still supported per person (Staff & access). Staff phones sync from the platform to FastCC every 5 minutes; passwords derived on both sides, never sent. Supervisors and managers: Live now board (calls, waiting by queue, agent states, phone signed in, service level), Listen / Coach / Join from their browser (audited), pause/resume an agent. Agent status turns "On call" by itself. **Missing:** tests on real networks and headsets, agents outside the office/VPN (STUN/TURN), wallboard TV view |
| IVR | Built (not connected) | Flow engine with six languages, menus, date-of-birth verification, self-service transfer status and exchange rates from Fastpay Connect, fraud priority, after-hours handling, routing to people or the AI agent. FastAGI server for Asterisk, tested on a real Asterisk 24 (18 Dec 2026); a missing recording is now skipped instead of dropping the call. Designer with two-person publishing, test phone, prompt list for translators and studio, IVR reports. **Missing:** prompt translations and recordings (English text only), a live Asterisk, speech recognition in the IVR |
| Human agent desktop | Built | Live transfer lookup, create case, request refund/hold, ask the knowledge base, my cases. 17 Dec 2026: agent cockpit (own calls, handle time, satisfaction, first-contact resolution, queue load in the agent's languages, open cases; status switch, audited), next-best-action card, approved quick replies, one-click pre-filled real case and hold request, mute, hold timer, caller mood and call-length meters, keyboard shortcuts. Call screen still the practice simulation until telephony is connected; caller mood follows the practice script until a speech provider is connected |
| Call management | Built (not connected) | Call records from PBX events, matched to customers by phone |
| Transaction inquiry | Built | Fastpay Connect adapter (needs your FastPay test credentials to go live) |
| Case management | Built | Create, notes, status, SLA on the working calendar, automatic escalation and breach notes, compliance cases closable only by Compliance |
| Basic reporting | Built | 16 reports, CSV, print, audit |

## Phase 2: AI contact center

| Item | Status | Notes |
|---|---|---|
| AI provider | Built | Claude (Anthropic API) adapter, tested against a simulated API. Add `CC_ANTHROPIC_API_KEY` and switch provider in Platform settings. Until then a labelled test stand-in runs (not AI) |
| AI governance | Built | Versioned prompts, JSON-only replies, unsupported "facts" dropped, personal data masked before sending (configurable), AI log with model, prompt, tokens, latency, feedback; features can be switched off |
| Knowledge base (RAG) | Built | Versioned documents, approval by someone other than the author, expiry, audience (staff / compliance), BM25 search, answers cite sources or say "not covered" |
| AI Copilot (live call) | Built (API) | Grounded on transfer status, account state and approved documents. Wiring into a live call screen waits for telephony |
| Call summaries | Built (API) | |
| Speech-to-text / text-to-speech | Built (not connected) | Routed per language: Azure Speech REST for English, Amharic (am-ET, voices Mekdes/Ameha), Arabic, French; a general bridge for a local provider for Afaan Oromo and Tigrinya (poorly covered or not covered by the big clouds); studio recordings only where there is no voice. Tested against simulated providers. Needs accounts |
| AI voice agent | Built (not connected) | Asterisk AudioSocket audio, end-of-speech detection, fixed rules before the AI (fraud, asks for a person, not understood twice, complaints, too long), date-of-birth verification before any account data, Claude answers grounded on FastPay data and approved documents, handover with priority, summary and call record into the supervisors' AI review queue. Text test page on the IVR page. Real calls only with a speech provider and the Claude API (never the test stand-in). Tested with a simulated Asterisk; on the real Asterisk 24 the AudioSocket connection and the hand-back to people (no speech account) were tested |
| Intelligent call routing | Built | Rules engine (after-hours AI, always-human intents, pilot languages, queue limits) used by the PBX |

## Phase 3: AI KYC & customer intelligence

| Item | Status | Notes |
|---|---|---|
| Document intake and OCR | Built | JPG/PNG/TIFF/PDF, stored by hash, Tesseract OCR |
| Passport / ID card MRZ | Built | ICAO 9303 TD3 and TD1 with all check digits; tested on the ICAO specimens |
| Expiry, profile match, duplicates | Built | Expiry, name and birth-date vs profile, same document on another customer, possible duplicate identity |
| Face match, liveness, forensic authenticity, registry | Built (not connected) | Vendor-neutral connector: verification link for the customer, signed (HMAC) results replace the "not connected" checks; a failed check opens an Identity mismatches case; nothing approved automatically. Tested against a simulated vendor. Needs a vendor |
| Customer risk scoring | Built | Configurable points model, every factor with evidence, override with reason, never blocks a customer by itself. Country risk lists intentionally empty until Compliance loads current FATF/national lists |
| Customer 360 | Built | Profile, risk, screening, alerts, documents, reviews, transfers, cases, calls, linked customers; what each role sees is restricted |
| KYC lifecycle | Built | Daily job: expired documents, periodic reviews by risk level, EDD for high/critical; two-person approval for high-risk and EDD |
| Enhanced due diligence | Built | Checklist (source of funds, wealth, senior approval) must be complete before approval |

## Phase 4: AML & compliance

| Item | Status | Notes |
|---|---|---|
| Sanctions screening | Built | UN consolidated list (XML) import with removals, own lists (CSV); fuzzy, word-order and transliteration-aware matching; birth date, nationality and ID adjust the score |
| PEP screening | Built | Same engine on PEP lists you load. A commercial PEP/adverse-media provider can be added later |
| Adverse media | Built | Findings recorded by officers, or from a news-screening provider through a standard connector (name-mismatch filter, never the same article twice). Same review rules as sanctions: reason to clear, two officers to confirm; confirmed opens an Enhanced Due Diligence case and raises the risk score. Provider: not connected |
| Human review | Built | Clearing needs a reason; confirming needs two different officers; cleared matches aren't raised again |
| Continuous monitoring | Built | Rescreen daily and after every list import |
| Transaction monitoring | Built | Large transfer, structuring, velocity vs expected, new-beneficiary large, many senders to one beneficiary, high-risk country; thresholds per sending country |
| AML cases | Built | High alerts open cases automatically; decisions need reasons |
| Investigation assistant | Built | Facts with sources vs possibilities to check |
| Regulatory report preparation | Built (draft) | STR narrative draft marked "DRAFT - not submitted"; only an officer files it. Regulator-specific format: not built |

## Phase 5: AI fraud intelligence

| Item | Status | Notes |
|---|---|---|
| Fraud rules | Built | Device shared by several customers, many new beneficiaries quickly, reversal/cancellation patterns |
| Anomaly detection | Built | Robust z-score against each customer's own history (statistical, not a trained model) |
| Network analysis | Built | Customers linked through shared devices, IP addresses and beneficiaries (two steps) |
| Fraud scoring and investigation | Built | Severity scores, alerts to cases, same review workflow as AML |
| Machine-learning models | Not built | Needs labelled fraud history to train and validate fairly |

## Phase 6: Analytics & enterprise

| Item | Status | Notes |
|---|---|---|
| Executive dashboards | Built | KPIs vs previous period, charts, "needs attention" |
| Workforce management | Built | Erlang C staffing by hour and weekday with service level and shrinkage |
| Customer segmentation | Built | Rule-based (recency, frequency, value), customers at risk of leaving |
| Scheduled reports | Built | Daily/weekly/monthly, stored for download. **Email delivery not connected** |
| AI quality assurance | Built | Review queue for AI calls, AI log with feedback |
| Predictive analytics | Built (call volume) | 14-day call forecast per hour (weekday pattern, damped trend, likely range), checked every day against the last week it didn't see and against "same as last week"; feeds the Erlang C staffing plan. Statistical, not a trained model. **Trained prediction models: not built** (need real history) |
| Multi-country | Partial | Tenant field everywhere, per-country AML thresholds, calendars, languages |
| SaaS commercialisation | Not built | Billing, tenant onboarding |

## Commercial product programme (from 23 December 2026)

Plan and decisions: the Phase 1 report (Claude doc "FastCC - Phase 1 inspection and plan"). Releases: see CHANGELOG.md.

| Phase | Release | State |
|---|---|---|
| 1 Inspection, licences, tenant design, plan | report | **Done**, approved 23 Dec 2026 (all recommendations) |
| 2 Name, time zone, 24-hour clock (+ decision 1: phone system pages admin/manager only) | 8.4.0 | **Done** and tested |
| 3 Role tests for every route, tenant layer, security, toll-fraud limits | 8.5 | Next |
| 4 SIP trunk page, emergency calling, compliance controls | 8.6 | Planned; no live trunk before this gate |
| 5-11 My Phone, metrics and staff, SMTP/billing/API, languages, licensing, capacity, docs | 8.7-9.3 | Planned |

## Installer and self-running package (22 December 2026)

| Item | State |
|---|---|
| `installer/fastpay-blue.sh` (Ubuntu 22.04/24.04): installs everything missing, builds Asterisk 24, writes settings with fresh secrets, runs all services with automatic restart | **Built and tested** on Ubuntu 24.04: laptop mode (test call from 7000 through the IVR to an agent's browser phone with two-way audio; a killed service came back by itself) and server mode (PostgreSQL migrated, HTTPS with HTTP/2 and HSTS, admin created, agent's browser phone registered over HTTPS) |
| Windows: `Install FastCC.bat` (WSL + Ubuntu 24.04 + the installer, carries on after a restart), `Start`/`Stop FastCC.bat`, desktop shortcut | **Built, not yet tried on a Windows PC** (no Windows here). Expect small fixes on the first run |
| systemd services in server mode | Written, **not tested** (this test machine has no systemd; the built-in supervisor was used) |
| Signed `.exe` installer | Not built: an unsigned .exe is blocked by SmartScreen and antivirus. Needs FastPay's code-signing certificate |
| Docker images (Option B) | Unchanged, still not built end to end |

## Security of the installation (17 December 2026)

| Item | Status | Notes |
|---|---|---|
| Host firewalls | Built | nftables rules for the app server and the PBX from one settings file (infra/firewall): web from staff ranges, IVR and AI ports from the PBX only, SIP/TLS and voice only from the two carriers and agents' phones, ARI from the app server only, SIP flood bans, optional outbound limits, automatic rollback. Tested in isolated test networks; not yet on the real servers |
| fail2ban, Asterisk SIP access list | Built | SSH and failed SIP registrations; ACL inside Asterisk as a second barrier |
| Proxy hardening | Built | Client address can't be faked; two-step code page rate-limited; phone-server-only paths refused from elsewhere |

## What only you or FastPay can unblock

1. Fastpay Connect test client ID and secret.
2. FastPay APIs or exports for customers, KYC status, customer transfer history, and back-office requests.
3. A Claude API key (and a decision on sending personal data to it). Needed for the AI voice agent on real calls.
4. Two SIP carriers and a server for FastCC (Asterisk 24 LTS is included: `infra/asterisk`); an Azure Speech account (English, Amharic, Arabic, French) and a provider for Afaan Oromo and Tigrinya.
5. An identity-verification vendor (face match, liveness, document forensics).
6. The real UN list file, your internal lists, and current high-risk country lists from Compliance.
7. Your identity provider if you want single sign-on (two-step sign-in is built in), SMTP for report emails, and an adverse media provider if you want automatic news screening.
