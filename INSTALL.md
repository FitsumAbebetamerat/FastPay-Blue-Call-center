# Install the FastPay Contact Center on a server

Result: staff open **https://cc.yourdomain.com** in a browser, sign in, and land on the page for their role.

> **Not yet done on a real server.** The code, tests and configuration have been checked, but the Docker images
> have not been built and run end to end (the build environment could not reach Docker Hub). Expect to fix small
> things on the first install, ideally on a test server first.

## 1. What you need

| Item | Minimum |
|---|---|
| Server | Ubuntu 22.04/24.04 LTS, 4 vCPU, 16 GB RAM, 200 GB SSD, public IP (for UAT/pilot) |
| Software | Docker Engine 24+ with the Compose plugin |
| Domain | A DNS record, e.g. `cc.yourdomain.com`, pointing to the server's IP |
| TLS certificate | For that name (Let's Encrypt or your company certificate) |
| Firewall | Use `infra/firewall` (step 2b): 80/443 to staff, 4573 and 9093 only to the phone server, SSH only from your admin network |
| Outbound internet | Docker Hub and PyPI (during install), `gateway.fastpayet.com` (Fastpay Connect), `api.anthropic.com` (only if AI is on) |

## 2. Install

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

Follow `infra/firewall/README.md`: copy `firewall.conf.example` to `firewall.conf`, fill in your addresses and the SIP carriers' ranges, run `--check`, then apply (it rolls back automatically unless you confirm from a new SSH session). Install the fail2ban jails from the same folder.

### 2c. FastPay Blue phone server (separate server)

Asterisk 24 LTS is included as source in `infra/asterisk`. On the phone server: `sudo ./install-asterisk.sh --build`,
fill in `/etc/fastpay-blue/pbx.env`, then `--config` and `--agents agents.csv`. Full steps, phone codes and what
was tested: `infra/asterisk/README.md`. Then set `CC_ARI_URL`, `CC_ARI_USER`, `CC_ARI_PASSWORD`, `CC_AGI_BIND`,
`CC_PHONE_SECRET` (same as `PHONE_SECRET` on the PBX) and `CC_PBX_PRIVATE_IP` here. Staff phones then appear on
FastPay Blue within 5 minutes; each person's phone type (in the page, desk phone/app, none) is on **Staff & access**.

Start everything:

```bash
docker compose --env-file .env up -d --build
docker compose ps            # all services "running"; "migrate" exits with code 0
docker compose logs -f platform
```

## 3. Create the first administrator

The database starts with no users (unless you turned on demo data).

```bash
docker compose exec platform python -m app.manage create-user yourname admin "Your Full Name"
```

You'll be asked for a password (12+ characters, typed hidden). At first sign-in in the browser, administrators set up two-step sign-in with an authenticator app (Microsoft or Google Authenticator) before they can continue. Add everyone else in the browser: **Staff & access › Add staff** gives a one-time password that they change at first sign-in.
Server commands for emergencies: `list-users`, `reset-password <user>`, `disable-user <user>`, `unlock <user>`, `reset-mfa <user>`
(lost phone), `clear-admin-ip` (if the office-IP rule locked every administrator out).

## 4. Open it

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

## 5. Every day

* Backups: `crontab -e` and add `15 2 * * * cd /opt/fastpay-cc/fastpay-callcenter/infra && ./scripts/backup.sh >> backups/backup.log 2>&1`. Copy `infra/backups/` off the server.
* Updates: replace the files, then `docker compose --env-file .env up -d --build` (database migrations run first, automatically).
* Monitoring (optional): `docker compose --env-file .env --profile monitoring up -d`.

## 6. If something goes wrong

| Symptom | Check |
|---|---|
| Browser can't connect | DNS points to the server; ports 80/443 open; `docker compose ps proxy` |
| Certificate warning | `fullchain.pem` contains the full chain and matches `CC_DOMAIN` |
| "Bad Gateway" | `docker compose logs platform` (often a wrong database password in `.env`) |
| `migrate` failed | `docker compose logs migrate`; the database volume was created with different passwords: on a new install remove it with `docker compose down -v` (this deletes all data) |
| Can't sign in | Create a user (step 3). After 5 wrong passwords an account locks for 15 minutes: an admin can unlock it in Staff & access (or `python -m app.manage unlock <user>`). Lost phone: `reset-mfa <user>`. Admin refused "office network": `clear-admin-ip` |
| API setup checks fail | `FASTPAY_*` values in `.env`, then `docker compose up -d adapter`; the server must reach `gateway.fastpayet.com` |

Detailed design, security and operations: `docs/ARCHITECTURE.md`. What is finished: `docs/PHASE_STATUS.md`.
