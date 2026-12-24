# Fast Blue CC: Asterisk 24 LTS phone server

Fast Blue CC is the phone server of the contact center. It is open-source **Asterisk 24.0.0 (LTS)**, included here
as source code, with the configuration for FastPay's call flow. It connects the SIP carriers, plays the IVR,
queues callers, rings agents' phones, records calls, and tells the platform how each call went.

Asterisk 24 is a Long Term Support release (announced 5 November 2026): bug fixes for 4 years, then security fixes for 1 more.

## What is in this folder

| File | What it is |
|---|---|
| `source/asterisk-24.0.0.tar.gz` | Official Asterisk 24.0.0 source (github.com/asterisk/asterisk, tag 24.0.0). License: GPL v2 (`COPYING` inside) |
| `source/third-party/` | The libraries Asterisk bundles: pjproject 2.17 (SIP), jansson 2.15.1, libjwt 1.15.3, from github.com/asterisk/third-party. Checksums match the official ones |
| `source/SHA256SUMS` | The installer refuses to build if any bundled file was changed |
| `install-asterisk.sh` | Builds, installs and configures everything (see below) |
| `pbx.env.example` | Every setting the configuration needs: addresses, carriers, ARI password, caller ID |
| `agents.csv.example` | Staff phones: extension, name, role, queues |
| `extensions.conf` | The call flow (dialplan) |
| `pjsip.conf` | SIP: TLS-only transport, two carriers, staff phone templates, address allow-list |
| `queues.conf` | One queue per language + team lines, with position and wait-time announcements |
| `voicemail.conf`, `confbridge.conf`, `features.conf`, `musiconhold.conf` | Call-backs, conference rooms, transfer keys, hold music |
| `http.conf`, `ari.conf` | ARI for the platform (click-to-call, queue pause), private network only |
| `prometheus.conf` | Health metrics for monitoring (`/metrics` on port 8088) |
| `modules.conf`, `asterisk.conf`, `logger.conf`, `rtp.conf`, `cdr.conf`, ... | Server settings; unused modules are not loaded; Asterisk runs as user `asterisk`, not root |

Source code is included so the build needs no downloads and can't change under you. Ask your lawyers about GPL
obligations if FastPay ever distributes Asterisk to others (running it yourself creates none).

## Install (separate server: Ubuntu 24.04, 2+ CPUs, 4 GB RAM, public IP, in a US or Canadian region)

```bash
# 1. Build and install Asterisk 24 (20-40 minutes)
sudo ./install-asterisk.sh --build

# 2. Settings: fill in every value (addresses, carriers, ARI password = CC_ARI_PASSWORD on the platform)
sudo mkdir -p /etc/fastpay-blue
sudo cp pbx.env.example /etc/fastpay-blue/pbx.env && sudo chmod 600 /etc/fastpay-blue/pbx.env
sudo nano /etc/fastpay-blue/pbx.env
# Put a TLS certificate from a public CA for the PBX host name in /etc/asterisk/keys/pbx.crt and pbx.key
# (without one the installer makes a temporary self-signed certificate; carriers may refuse it)
sudo ./install-asterisk.sh --config

# 3. Staff phones (extension = 1000 + the person's user id in the platform; the dial pad shows each one)
cp agents.csv.example agents.csv && nano agents.csv
# Staff phones and the whole phone system come from the platform every minute (needs PHONE_SECRET, CC_PLATFORM_URL, CC_TELEPHONY_TOKEN in pbx.env):
sudo ./install-asterisk.sh --sync
# ...or by hand from a CSV (agents.csv.example), e.g. before the platform is installed:
# sudo ./install-asterisk.sh --agents agents.csv

# 4. Firewall (infra/firewall, role "pbx"), then check
sudo ./install-asterisk.sh --check
```

On the app server, set `CC_ARI_URL=http://<PBX_PRIVATE_IP>:8088`, `CC_ARI_USER`, `CC_ARI_PASSWORD`, `CC_PHONE_SECRET`
and `CC_PBX_PRIVATE_IP` in `.env`, and
set `CC_AGI_BIND` to the app server's private address so the PBX can reach the IVR (4573) and AI voice agent (9093).
Add the PBX to monitoring: `infra/monitoring/prometheus.yml`, job `fastpay-blue`.

Phones: any SIP desk phone or softphone that supports TLS and SRTP (for example Yealink, Poly, Zoiper, MicroSIP),
signing in to `<PBX host>:5061` over TLS with the extension and password from step 3.

## Phones: in the browser, or a desk phone / app

Every agent, supervisor, manager and compliance officer gets a phone extension (1000 + their user id in the platform).
On **Staff & access**, each person's phone is one of:

* **In the page** (default): the phone is built into the agent, supervisor, manager and compliance pages. Nothing to
  install: sign in, allow the microphone once, keep the page open. Calls ring in the page with who is calling
  (reason, language, customer, verified or not); answer, mute, hold, keypad, transfer and hang up are buttons there.
  Voice is encrypted (DTLS-SRTP) and goes directly between the browser and this server.
* **Desk phone / app**: a SIP desk phone or softphone app (TLS + SRTP). "Phone sign-in" on Staff & access shows the
  settings to type in. The pages still show who is calling.
* **None**.

Staff phones are kept in step with the platform automatically: `--config` installs a job that runs
`install-asterisk.sh --sync` every minute, which fetches the generated phone system configuration from the platform. Phone passwords are never sent: both sides derive them from `PHONE_SECRET` (= `CC_PHONE_SECRET`
on the platform). Disabled staff lose their phone at the next sync.

Supervisors and managers have the **Live now** board on the supervisor page: calls in progress, callers waiting by
queue, every agent's state and whether their phone is signed in, today's service level, and **Listen / Coach / Join**
buttons that work through their own browser phone (each use goes in the audit log). They can pause or resume an
agent's queue calls. Agents' status changes to "On call" by itself when they pick up.

## Phone system page: configure the PBX from the platform

**Phone system** (admin, manager, supervisor) is where Fast Blue CC is set up. Every change is checked, written to the
audit log, and applied on the PBX within a minute (`install-asterisk.sh --sync`, run every minute by cron): the
platform generates the Asterisk files, the PBX fills in passwords and voicemail PINs itself, reloads, and checks
that the new version is live, or puts the previous one back.

| Tab | What you set | Who |
|---|---|---|
| Extensions | Each person's do not disturb, forwarding (always / busy / no answer), ring time, follow-me to a mobile, voicemail and voicemail email. Do not disturb and forwarding apply at once | Admin, manager; supervisor for their team |
| Numbers | Each FastPay phone number: where calls go when open and when closed (IVR, queue, ring group, person, voicemail, outside number, message) | Admin, manager |
| Queues (ACD) | Strategy (round robin, longest idle, fewest calls, ring all…), ring time, wrap-up, longest wait and where calls go after it, announcements, the number staff dial; people and **skill levels** (0 = offered calls first) | Admin, manager; supervisor sets skill levels for their team |
| Ring & hunt groups | A number that rings people at once or one after another, mobiles allowed, people on do not disturb skipped, overflow destination | Admin, manager; supervisor changes members of their team's group |
| Hours & holidays | Open days and hours, time zone, holidays (also used for case deadlines) | Admin, manager |
| Features | Pickup, directed pickup, intercom, paging groups, call park, voicemail codes; staff self-service; voicemail by email | Admin |
| Blocklist & speed dials | Refused callers; company speed dials *000-*099 | Admin, manager |

Everyone with a phone has an extension, including the new **Office** role (finance, HR, …): office staff sign in
to a **My phone** page with the browser phone, their extension, voicemail PIN, codes and recent calls.

## The call flow

**Customers calling in** (`[from-trunk]`):
1. Recording starts (both sides, only while connected to a person); the caller is told by the IVR greeting.
2. The platform's IVR answers: language, menus, transfer status, verification.
3. The IVR decides: ring a free agent, wait in the language queue, or the AI voice agent.
4. If no person answers in time: the AI voice agent; if it hands over (fraud, "agent", complaint): the queue again, fraud first.
5. Nobody free for too long: the caller leaves a call-back message (mailbox 9000).
6. At hang-up, the platform gets the call record: agent, wait, talk time, AI used, queue, language, intent.

**Staff phones** (`[from-agents]`):

| Dial | Does |
|---|---|
| `1001`-`1999` | Call a colleague (voicemail if no answer) |
| `2001` / `2002` / `2003` / `2004` | Supervisors / Fraud team / Compliance / Operations |
| `3000`-`3099` | Conference rooms (three-way calls) |
| `+1` + 10 digits, or 10 digits | Customer in the US or Canada (Caribbean and 900/976 numbers refused) |
| `*45` / `*46` | Pause / resume my queue calls (the agent desktop's status switch does this for you) |
| `*97` | My voicemail |
| `*221` + ext | **Supervisors**: listen to an agent's call |
| `*222` + ext | **Supervisors**: coach (only the agent hears you) |
| `*223` + ext | **Supervisors**: join the call |
| `*98` | **Supervisors**: customers' call-back messages |
| `600` | Echo test for a new phone |
| `##` / `*2` during a call | Blind transfer / attended transfer |

## What was tested

Built from this source and run here, with simulated carriers and phones (SIP test tool), against the real platform:

* Asterisk 24.0.0 compiled with all 309 modules; the configuration loads with no errors.
* Customer call: IVR (key presses), English queue, agent phone rings and answers, talk, customer hangs up.
  Recording saved; the platform logged it as handled by the agent with the right wait (1 s) and talk time (16 s).
* No agent answers: the AI voice agent is tried (AudioSocket connects); without speech accounts it hands the
  caller back to the queue, as designed.
* Click-to-call from the agent desktop: the agent's phone rings, then the customer is dialled through the primary
  carrier showing FastPay's number; recorded; logged as an outbound call with talk time.
* A Jamaican (+1 876) number is refused.
* Agent desktop status "On break" pauses the phone in every queue; "Available" resumes it.
* Supervisor listens to a live call; an agent dialling the same code is refused.
* TLS SIP on 5061 answers (TLS 1.2); plain SIP 5060 is not offered.

18 Dec 2026, browser phones: two real Chromium browsers (agent and supervisor, simulated microphones) signed in
through nginx to Asterisk 24, with a simulated carrier placing calls. 13 of 13 checks passed:
* Both browser phones sign in; Fast Blue CC lists them.
* A customer call goes through the IVR and rings in the agent's page, showing reason, language, queue and the masked
  number; the agent answers; voice flows both ways (408 packets sent, none lost; encrypted, ICE connected).
* The live board shows the call with the agent; the supervisor clicks Listen and hears the call from their browser.
* Click-to-call from the agent page: the browser answers by itself and the customer is dialled through the carrier.
* The agent transfers a customer to the supervisors' line (2001); it rings in the supervisor's page; they talk;
  the agent's phone is free again.
* The platform recorded every call; the live board empties when calls end.

Bugs this found and fixed: ICE was switched off (`rtp.conf`), so browser calls connected with no sound; the SIP
contact check would have refused every call from the real carriers; the platform's security header blocked the
microphone; page styles broke the phone's layout (it now lives in its own shadow DOM); after a transfer the agent's
phone stayed on the call.

18 Dec 2026, PBX features: settings changed through the platform's API, synced to Asterisk 24, then real SIP calls
(12 of 12): a number routed to a hunt group (first member unavailable, the next one answers); ring all skipping a
person on do not disturb (applied at once, no sync); forward all calls; follow-me to a mobile through the carrier
with FastPay's number; closed hours playing the number's closed message; a blocked caller refused; queue strategy
and skill levels live; intercom asking the phone to answer by itself; park in 701 and pick up from 701; speed dial.
An office user signed in, landed on My phone, and the headset test carried sound both ways. Found and fixed: the
sync's check ran before Asterisk finished reloading (it now waits for the exact version).

**Not tested yet**: real carriers (Twilio, Telnyx), encrypted voice (SRTP) with real phones, real desk phones or
softphones, a public-CA certificate, call quality over the internet, more than a few calls at once, and the installer
on a fresh server (`--build` was run here on Ubuntu 24.04 over an earlier build, and passed).

Bugs that this testing found and fixed:
* A missing IVR recording made the IVR drop the call; it now skips the missing prompt and logs it.
* Without `send_connected_line = no`, Asterisk would send the agent's name and extension to the customer.
* The queue "resume" command never matched (in Asterisk patterns the letter `n` means any digit 2-9).
* A load limit (`maxload`) made Asterisk refuse calls (503) whenever the server was busy; removed.

## Known limits

* **IVR recordings don't exist yet**: callers hear silence where FastPay's prompts should be (key presses still
  work). Record each prompt listed on the IVR page > Prompts & recordings and copy them to
  `/var/lib/asterisk/sounds/fastpay/<en|am|om|ti|ar|fr>/`. Asterisk's own prompts (queue position, voicemail) are English only.
* **Recordings and call-back messages stay on the PBX**: they are not shown in the platform yet.
* **One server**: no failover. The 99.999% two-site design is phase two.
* Voicemail by email needs an email server on the PBX (not set up by the installer yet); recordings and voicemails
  stay on the PBX and aren't shown in the platform yet.
* Browser phones need the page open and the PC awake; an agent idle for longer than the sign-out time (15 minutes by
  default, Staff & access) is signed out like everyone else. Taking or making a call counts as activity.
* Voice quality on real networks and headsets, and agents working from outside the office or VPN (needs a STUN/TURN
  server: `CC_PHONE_STUN`), have not been tested.
