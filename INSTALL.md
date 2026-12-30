# Install the FastPay Contact Center

Two ways:

* **Option A: the FastCC installer** (recommended). One command on Ubuntu, or a double-click on Windows. Installs
  everything, including Asterisk 24 for the phones, and runs it with automatic restart.
* **Option B: Docker Compose** (below), for teams that run everything in containers. The phone server (Asterisk) is
  then installed separately with `infra/asterisk/install-asterisk.sh`.

## Option A: the FastCC installer

### Windows laptop (demo, training, development)

| Need | |
|---|---|
| Windows | 10 version 2004 or newer, or 11; 8 GB RAM; 15 GB free disk; virtualization switched on in the BIOS (usually is) |
| Rights | Administrator once, for installing WSL (Windows Subsystem for Linux) |
| Internet | Microsoft (WSL, Ubuntu), Ubuntu package mirrors, PyPI |

1. Unzip the package somewhere permanent, e.g. `C:\FastCC`.
2. Double-click **`Install FastCC.bat`** and allow administrator rights.
   It installs WSL and Ubuntu 24.04 if missing (Windows may ask to restart once; set-up then continues by itself after
   sign-in), copies FastCC into Ubuntu and runs the installer there. The first run builds the phone server from
   source, about 40-60 minutes. A log is kept in `%LOCALAPPDATA%\FastPayBlue\setup.log`.
3. Double-click **FastCC** on the desktop (or `Start FastCC.bat`). Keep that window open; the browser opens
   http://localhost:8080 when it is ready. Close the window to stop everything.
4. Sign in as `agent`, `supervisor`, `manager`, `compliance` or `admin` with the demo password shown at the end of set-up.
   Allow the microphone when asked. Dial **7000** from any staff phone to call in as a test customer (goes through the IVR to the queues).

Data is fictional and FastPay itself is a stand-in. To connect real phone lines, sign in as admin and follow **Phone system > Get calls working** (SIP trunk, numbers, extensions, test call).

### Ubuntu server (UAT, production)

Ubuntu 22.04 or 24.04, 4 vCPU, 16 GB RAM, a DNS name and a TLS certificate (a self-signed one is made if you give none).

```bash
unzip FastPay-Blue-Setup-v8.zip && cd fastpay-callcenter
sudo ./installer/fastpay-blue.sh install --server --domain cc.yourdomain.com --letsencrypt
sudo fastpay-blue start                       # systemd services; start again after a reboot by themselves
sudo fastpay-blue admin ccadmin "Contact Center Admin" # first administrator (asks for the password)
```

**HTTPS certificate.** `--letsencrypt` gets a free certificate from Let's Encrypt:

- Before installing, point the domain (a DNS "A" record) to the server's public address and open TCP 80 and 443.
- For WhatsApp calls, also give the phone server a name and add it: `--pbx-domain pbx.yourdomain.com` (one certificate
  covers both names; open TCP 5061 too).
- Renewal is automatic: checked twice a day, renewed when about a third of its life is left (30 days of 90). The web
  server switches to the new certificate at once; the phone server restarts with it only when no call is up, between
  01:00 and 05:00 (or after waiting 7 days).
- **No domain yet?** `install --server` on its own works: the placeholder address `fastcc.local` and a temporary
  certificate. Open `https://<server IP>` meanwhile (the browser warns). Later:
  `sudo fastpay-blue https --domain cc.yourdomain.com --letsencrypt`.
- To use your own certificate instead: `--cert /path/fullchain.pem --key /path/privkey.pem`.

**Backups.** Every night at 02:17 the server saves the database, settings, keys and recordings in one encrypted file in
`/var/backups/fastcc` (14 days kept). Settings: `/etc/fastpay-blue/backup.env`. Set `BACKUP_COPY_TO` to keep a copy off the
server, and **keep a copy of `/etc/fastpay-blue/backup.key` somewhere safe**: without it no backup can be opened.

```bash
sudo fastpay-blue backup                      # one now
sudo fastpay-blue backups                     # list, with fingerprint check
sudo fastpay-blue restore /var/backups/fastcc/fastcc-<host>-<time>.tar.gz.enc
# on a NEW server: install the same way first (--server), copy the backup and key over, then:
sudo fastpay-blue restore fastcc-<host>-<time>.tar.gz.enc --key backup.key
```

**Attack protection.** Addresses that keep failing SIP or web sign-ins are blocked for a while (fail2ban).
Settings: `/etc/fastpay-blue/security.env` (put your office network and carriers in `PROTECT_IGNOREIP`), then
`sudo fastpay-blue protect`; `sudo fastpay-blue protect --status` shows who is blocked.

**Video meetings and the relay (9.0).** The installer adds the LiveKit video server (open source, downloaded from its
release with a pinned checksum; for a server without internet put `livekit_1.9.4_linux_amd64.tar.gz` in the package's
`vendor/` folder) and, on servers, coturn as a relay (TURN) for staff whose network blocks direct audio and video. Browsers
reach the video server through the same HTTPS address (`/rtc`); media goes straight to its ports. Open on the firewall:

| Port | For |
|---|---|
| TCP 7881, UDP 7882 | Video meetings (from the staff networks) |
| UDP+TCP 3478, TCP 5349, UDP 49160-49999 | Relay (from anywhere; it only works with FastCC's short-lived credentials, and never relays to this machine's loopback or, by default, to private networks) |

Settings: `/etc/fastpay-blue/media.env` (`MEET`, ports, `PUBLIC_IP`, `TURN`, relay ports, credential lifetime,
`TURN_ALLOW_PRIVATE`). **Cloud servers behind NAT** (AWS, Azure, GCP): set `PUBLIC_IP` to the public address. Then
`sudo fastpay-blue media` (`--show` lists the settings and ports). The relay uses the web certificate and picks up renewals
by itself. Meeting rules (waiting room, screen sharing, size, ringing time) are in the browser: **Meetings › Meeting rules**.

**Changing HTTPS later.** Every setting is in `/etc/fastpay-blue/https.env`, with a note on each one:

| Setting | Default | Meaning |
|---|---|---|
| `DOMAIN` | `fastcc.local` (placeholder) | Web address staff open |
| `PBX_DOMAIN` | empty | Phone server's name for WhatsApp calls |
| `CERT_SOURCE` | `self-signed` | `letsencrypt`, `own` or `self-signed` |
| `EMAIL` | empty | Let's Encrypt account notices (optional) |
| `ACME_SERVER` | `production` | `production`, `staging` (trials) or another ACME directory URL |
| `KEY_TYPE` | `ecdsa` | `ecdsa` or `rsa` |
| `OWN_CERT`, `OWN_KEY` | empty | Your own certificate and key files |
| `RENEW_HOURS`, `RENEW_MINUTE` | `4,16` and `23` | When renewal is checked |
| `PBX_RESTART_FROM`, `PBX_RESTART_TO` | `1`, `5` | Hours when the phone server may restart for a new certificate (overnight if FROM > TO) |
| `PBX_RESTART_MAX_WAIT_DAYS` | `7` | After this, it restarts at any hour (still never during a call) |
| `HSTS` | `yes` | Tell browsers to use HTTPS only |

Edit the file and run `sudo fastpay-blue https`, or use its options:

```bash
sudo fastpay-blue https --show                                   # settings and the certificates in use
sudo fastpay-blue https --domain cc.yourdomain.com --letsencrypt # real domain, free certificate
sudo fastpay-blue https --pbx-domain pbx.yourdomain.com          # add the phone server's name (none: remove it)
sudo fastpay-blue https --cert /path/fullchain.pem --key /path/privkey.pem   # your own certificate
sudo fastpay-blue https --self-signed                            # back to a temporary certificate
sudo fastpay-blue https --staging | --production | --key-type rsa | --hsts no | --email it@yourdomain.com
```

Every value is checked first. If a check or the new certificate fails (say the domain doesn't point to the server
yet), nothing changes and the message says why. A new web address also updates the phone settings shown to staff.
FastCC raises **Admin › System issues** while the certificate is temporary, ending without renewal, or expired.
Log: `/var/log/fastpay-blue/letsencrypt.log`.

It installs PostgreSQL (database migrated with Alembic), nginx (HTTPS, HTTP/2, HSTS, http redirected), Asterisk 24 and
all Python packages, writes settings with fresh secrets to `/etc/fastpay-blue/` (readable by root only) and creates no
demo data. Then: enter FastPay credentials in `/etc/fastpay-blue/app.env` (`FASTPAY_*`), carriers on **Phone system > SIP trunks** and email on **System settings > Email**, and WhatsApp, Telegram and the email inbox on **System settings > Messaging channels** in the browser (WhatsApp needs the system on a public https address; WhatsApp voice calls also need a public host name with a CA certificate on the phone server, see System settings › Messaging channels › WhatsApp voice calls), and apply the firewall in `infra/firewall`.

### High availability (two servers, 9.3)

A second server takes over by itself when the first stops answering. Both servers run the same FastCC version, and
staff, phones and carriers use one **shared address** (VIP) that moves to whichever server is active. Point the web
address and the phone server's name at the shared address in DNS.

What you need: two Ubuntu servers on the same network (both installed with `install --server --domain <same domain>`),
a free address on that network for the shared address, and the two servers able to reach each other (SSH 22,
PostgreSQL 5432, VRRP: IP protocol 112) besides the ports above.

```bash
# on the first server (it keeps running and becomes the primary)
sudo fastpay-blue ha setup --primary --peer 10.0.0.12 --vip 10.0.0.100/24
sudo fastpay-blue ha key                       # prints this server's key
# on the second server
sudo fastpay-blue ha trust <the key line from the first server>
sudo fastpay-blue ha key                       # then on the first server: sudo fastpay-blue ha trust <this line>
sudo fastpay-blue ha setup --standby --peer 10.0.0.11 --vip 10.0.0.100/24
# either server
sudo fastpay-blue ha status
```

The standby copies the settings, secrets and certificates from the primary, and makes a copy of its database. It then
follows every database change as it happens and gets the files (recordings, documents, settings, certificates)
every minute. The application doesn't run on the standby until it takes over.

| | Unplanned (the active server fails) | Planned (`ha switchover`, `ha drill`) |
|---|---|---|
| **Recovery time (RTO)** | About 3-4 s for the address to move, plus 20-60 s for the services to start | The same, measured and written in the drill report |
| **Data loss (RPO)** | The last few seconds of database changes (none with `HA_SYNCHRONOUS=yes`); files added since the last copy (at most `HA_SYNC_SECONDS`, 60 s) | None (it waits until the standby has every change) |
| **Calls in progress** | Drop; callers dial again | Drop; do it in a quiet hour |

After a failover the repaired server never takes the address back by itself. It stays stopped until you run
`sudo fastpay-blue ha rejoin` on it: it then becomes the standby of the active server. A server that can't reach the
network gateway gives up the address, so two servers never take changes at once.

**Drill (every quarter, in a quiet hour):** on the active server, `sudo fastpay-blue ha drill`. It hands over to the
standby, times how long the service was away, makes this server the standby, and writes a report in
`/var/log/fastpay-blue/ha-drill-*.txt`. Run it again on the new active server to move back.

**Updates with two servers:** update the standby first (`installer/fastpay-blue.sh update`; its database is updated
through the active one), then the active server in a quiet hour. Or: update the standby, `ha switchover`, update the
old active server, then `ha rejoin`.

Settings: `/etc/fastpay-blue/ha.env` (`HA_SYNCHRONOUS`, `HA_SYNC_SECONDS`, `HA_MAX_LAG_SECONDS`, `HA_GATEWAY`; then
`sudo fastpay-blue ha apply`). **Admin › System issues** and the Security page show if the other server can't be reached,
if the standby is behind or not connected, if file copies fail, or if a server must rejoin.

### Every day

| Command | |
|---|---|
| `sudo fastpay-blue status` | what runs |
| `sudo fastpay-blue logs web` | last log lines of one service (`web ivr voice jobs adapter asterisk pbxsync meet turn`) |
| `sudo fastpay-blue restart` | restart everything |
| `sudo fastpay-blue update` | after unzipping a newer package, run its `installer/fastpay-blue.sh update` |
| `sudo fastpay-blue uninstall` | remove FastCC, its settings and data |

Every service is restarted automatically if it stops (tested: the web service killed, back within 10 seconds).

---

## Option B: Docker Compose

Result: staff open **https://cc.yourdomain.com** in a browser, sign in, and land on the page for their role.

> **Not yet done on a real server.** The code, tests and configuration have been checked, but the Docker images
> have not been built and run end to end (the build environment could not reach Docker Hub). Expect to fix small
> things on the first install, ideally on a test server first.

### 1. What you need

| Item | Minimum |
|---|---|
| Server | Ubuntu 22.04/24.04 LTS, 4 vCPU, 16 GB RAM, 200 GB SSD, public IP (for UAT/pilot) |
| Software | Docker Engine 24+ with the Compose plugin |
| Domain | A DNS record, e.g. `cc.yourdomain.com`, pointing to the server's IP |
| TLS certificate | For that name (Let's Encrypt or your company certificate) |
| Firewall | Use `infra/firewall` (step 2b): 80/443 to staff, 4573 and 9093 only to the phone server, SSH only from your admin network |
| Outbound internet | Docker Hub and PyPI (during install), `gateway.fastpayet.com` (Fastpay Connect), `api.anthropic.com` (only if AI is on) |

### 2. Install

```bash
# as a user who can run docker
sudo mkdir -p /opt/fastpay-cc && sudo chown $USER /opt/fastpay-cc
cd /opt/fastpay-cc
unzip ~/fastpay-callcenter-platform.zip          # creates fastpay-callcenter/
cd fastpay-callcenter/infra

cp .env.example .env && chmod 600 .env
nano .env
```

Fill in `.env` (each password: `openssl rand -hex 32`):

| Setting | Value |
|---|---|
| `CC_DOMAIN` | `cc.yourdomain.com` |
| `CC_ENVIRONMENT` | `uat` for testing, `production` for live |
| `CC_SECRET_KEY`, `POSTGRES_PASSWORD`, `CC_OWNER_DB_PASSWORD`, `CC_APP_DB_PASSWORD`, `GRAFANA_ADMIN_PASSWORD` | random values |
| `FASTPAY_CLIENT_ID`, `FASTPAY_CLIENT_SECRET` | from FastPay (Fastpay Connect UAT) |
| `CC_SEED_DEMO_DATA` | `true` only on a demo/UAT server you want filled with fictional data; then also set `CC_DEMO_PASSWORD`. Demo data switches the two-step sign-in requirement off (shared demo accounts); turn it on in **Staff & access › Security policy** |
| `CC_AGI_BIND` | The app server's **private** address (the phone server connects to the IVR on 4573 and the AI voice agent on 9093 there) |
| `CC_ARI_URL`, `CC_ARI_USER`, `CC_ARI_PASSWORD` | Asterisk ARI, for the dial pad's click-to-call. Empty = practice mode |
| `CC_AZURE_SPEECH_KEY`, `CC_SPEECH_HTTP_TOKEN` | Speech for the AI voice agent (choose the provider per language in **Platform settings › Speech**) |
| `CC_IDV_API_KEY`, `CC_IDV_WEBHOOK_SECRET` | Identity-verification vendor (face match, liveness, document forensics) |
| `CC_ADVERSE_MEDIA_API_KEY` | Optional news-screening provider |

Put the certificate in place:

```bash
cp /path/to/fullchain.pem nginx/certs/fullchain.pem
cp /path/to/privkey.pem   nginx/certs/privkey.pem && chmod 600 nginx/certs/privkey.pem
```

### 2b. Firewall (both servers)

Follow `infra/firewall/README.md`: copy `firewall.conf.example` to `firewall.conf`, fill in your addresses (SIP trunks' ranges are added automatically from Phone system > SIP trunks), run `--check`, then apply (it rolls back automatically unless you confirm from a new SSH session). Install the fail2ban jails from the same folder.

### 2c. FastCC phone server (separate server)

Asterisk 24 LTS is included as source in `infra/asterisk`. On the phone server: `sudo ./install-asterisk.sh --build`,
fill in `/etc/fastpay-blue/pbx.env`, then `--config` and `--agents agents.csv`. Full steps, phone codes and what
was tested: `infra/asterisk/README.md`. Then set `CC_ARI_URL`, `CC_ARI_USER`, `CC_ARI_PASSWORD`, `CC_AGI_BIND`,
`CC_PHONE_SECRET` (same as `PHONE_SECRET` on the PBX) and `CC_PBX_PRIVATE_IP` here. Staff phones then appear on
FastCC within 5 minutes; each person's phone type (in the page, desk phone/app, none) is on **Staff & access**.

From 8.4.6 the carriers live in the platform (**Phone system › SIP carriers & trunks** and **Outbound dialing**), not in
`pbx.env`: on the first sync the phone server copies any old `CC_TRUNK_*` carriers across once. Also set
`CC_AMI_HOST` (phone server private address) and the same `CC_AMI_PASSWORD` in both env files so supervisors can move
calls from the Workspace (the FastCC installer does this itself); the firewall opens 5038 to the app server only.

From 8.4.7: build Asterisk again (`--build`; it adds geolocation for emergency calls and checks licences), then run
`--prompts` once (makes every prompt and the hold music from FastCC's text; needs espeak-ng and sox) and
`--license-check`. Before live calls: Phone system › Emergency calling (office address, call-back number registered with the
carrier, emergency carriers) and Admin & API setup › Calling policy & spend (rates and a budget); the **Ready for live
carriers?** list on Emergency calling must be all green. PostgreSQL: run migration 0011 as the owner account; the app account
must not own the tables (row-level security). Licences: docs/LICENSING.md.

Start everything:

```bash
docker compose --env-file .env up -d --build
docker compose ps            # all services "running"; "migrate" exits with code 0
docker compose logs -f platform
```

### 3. Create the first administrator

The database starts with no users (unless you turned on demo data).

```bash
docker compose exec platform python -m app.manage create-user yourname admin "Your Full Name"
```

You'll be asked for a password (12+ characters, typed hidden). At first sign-in in the browser, administrators set up two-step sign-in with an authenticator app (Microsoft or Google Authenticator) before they can continue. Add everyone else in the browser: **Staff & access › Add staff** gives a one-time password that they change at first sign-in.
Server commands for emergencies: `list-users`, `reset-password <user>`, `disable-user <user>`, `unlock <user>`, `reset-mfa <user>`
(lost phone), `clear-admin-ip` (if the office-IP rule locked every administrator out).

### 4. Open it

| Address | Who |
|---|---|
| `https://cc.yourdomain.com/login` | Everyone signs in here |
| `/agent` | Agents |
| `/supervisor` | Supervisors |
| `/manager` | Managers (reports, analytics, settings) |
| `/compliance` | Compliance officers |
| `/knowledge` | Everyone |
| `/ivr` | Admins and managers (supervisors can view and test) |
| `/admin` | Administrators (configuration and Fastpay Connect API setup) |
| `/staff` | Administrators: staff, roles, two-step sign-in, security policy |
| `/account` | Everyone: own password, two-step sign-in, sessions |

First steps as admin: **Admin & API setup → API setup** (run the Fastpay Connect checks), then **IVR**,
then **Reports → Platform settings**. Compliance: **Compliance → Watchlists & jobs** (import the real UN list)
and **Rules & thresholds**.

### 5. Every day

* Backups: `crontab -e` and add `15 2 * * * cd /opt/fastpay-cc/fastpay-callcenter/infra && ./scripts/backup.sh >> backups/backup.log 2>&1`. Copy `infra/backups/` off the server.
* Updates: replace the files, then `docker compose --env-file .env up -d --build` (database migrations run first, automatically).
* Monitoring (optional): `docker compose --env-file .env --profile monitoring up -d`.

### 6. If something goes wrong

| Symptom | Check |
|---|---|
| Browser can't connect | DNS points to the server; ports 80/443 open; `docker compose ps proxy` |
| Certificate warning | `fullchain.pem` contains the full chain and matches `CC_DOMAIN` |
| "Bad Gateway" | `docker compose logs platform` (often a wrong database password in `.env`) |
| `migrate` failed | `docker compose logs migrate`; the database volume was created with different passwords: on a new install remove it with `docker compose down -v` (this deletes all data) |
| Can't sign in | Create a user (step 3). After 5 wrong passwords an account locks for 15 minutes: an admin can unlock it in Staff & access (or `python -m app.manage unlock <user>`). Lost phone: `reset-mfa <user>`. Admin refused "office network": `clear-admin-ip` |
| API setup checks fail | `FASTPAY_*` values in `.env`, then `docker compose up -d adapter`; the server must reach `gateway.fastpayet.com` |

Detailed design, security and operations: `docs/ARCHITECTURE.md`. What is finished: `docs/PHASE_STATUS.md`.
