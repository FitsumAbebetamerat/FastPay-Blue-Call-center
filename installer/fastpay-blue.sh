#!/usr/bin/env bash
# =====================================================================================================================
#  FastCC contact center: install and run everything on one Ubuntu machine (22.04 or 24.04).
#  Installs whatever is missing (Python packages, nginx, PostgreSQL on servers, Asterisk 24 from the bundled source),
#  writes all settings with fresh secrets, and runs every service with automatic restart.
#
#  Laptop / WSL (demo data, phones in the browser, http://localhost:8080):
#     sudo ./fastpay-blue.sh install
#     sudo ./fastpay-blue.sh run              start everything; Ctrl+C or closing the window stops it
#
#  Server for UAT or production (PostgreSQL, HTTPS, no demo data):
#     sudo ./fastpay-blue.sh install --server --domain cc.fastpay.example --letsencrypt [--pbx-domain pbx.fastpay.example]
#        --letsencrypt: a free certificate from Let's Encrypt, renewed by itself (the domain must point to this server
#        and port 80 must be open); or bring your own: --cert fullchain.pem --key privkey.pem
#        Without --domain: placeholder address fastcc.local and a temporary certificate (works on the local network).
#        Every HTTPS setting: /etc/fastpay-blue/https.env (change it later, then: sudo fastpay-blue https)
#     sudo ./fastpay-blue.sh start            (systemd starts it again after a reboot)
#     sudo ./fastpay-blue.sh admin <username> "<Full name>"     first administrator (asks for the password)
#
#  Any time:  status | stop | restart | logs [service] | update | uninstall
#             backup | backups | restore <file> [--key <file>]   nightly encrypted backups (settings: /etc/fastpay-blue/backup.env)
#             protect [--status]   block addresses after failed sign-ins (settings: /etc/fastpay-blue/security.env)
#             https [--show] [--domain …] [--letsencrypt] [--pbx-domain …]   change HTTPS (settings: /etc/fastpay-blue/https.env)
#             media [--show]   video meetings and the relay for restrictive networks (settings: /etc/fastpay-blue/media.env)
# =====================================================================================================================
set -euo pipefail

PKG="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"      # the folder this package was unpacked into
OPT=/opt/fastpay-blue
APP="$OPT/app"
VENV="$OPT/venv"
CONF=/etc/fastpay-blue
DATA=/var/lib/fastpay-blue
LOGS=/var/log/fastpay-blue
RUN=/run/fastpay-blue
ACME="$DATA/acme"                       # Let's Encrypt's check files, served on port 80
LE_NAME=fastcc
LE_LIVE="/etc/letsencrypt/live/$LE_NAME"
CERTBOT="$OPT/certbot/bin/certbot"     # its own Python environment: Ubuntu's certbot breaks when system libraries change
SERVICES_LAPTOP="mock adapter web ivr voice jobs asterisk pbxsync"
SERVICES_SERVER="adapter web ivr voice jobs asterisk pbxsync"

c_ok=$'\e[32m'; c_warn=$'\e[33m'; c_bad=$'\e[31m'; c_off=$'\e[0m'
say()  { echo "${c_ok}==>${c_off} $*"; }
warn() { echo "${c_warn}!!${c_off} $*"; }
die()  { echo "${c_bad}ERROR:${c_off} $*" >&2; exit 1; }
need_root() { [ "$(id -u)" = 0 ] || die "run with sudo"; }
has_systemd() { [ -d /run/systemd/system ]; }
mode() { cat "$CONF/mode" 2>/dev/null || echo none; }
services() {   # 9.0: the video server and the relay run when they are switched on (media.env) and installed
  local s; if [ "$(mode)" = server ]; then s="$SERVICES_SERVER"; else s="$SERVICES_LAPTOP"; fi
  if [ "$(mget MEET)" = yes ] && [ -x "$LIVEKIT" ] && [ -f "$CONF/livekit.yaml" ]; then s="$s meet"; fi
  if [ "$(mode)" = server ] && [ "$(mget TURN)" = yes ] && command -v turnserver >/dev/null && [ -f "$CONF/turnserver.conf" ]; then s="$s turn"; fi
  echo "$s"
}
rand() { openssl rand -hex "${1:-24}"; }

# ------------------------------------------------------------------------------------------------- install
cmd_install() {
  need_root
  local server="" domain="" cert="" key="" le="" email="" pbxdom="" acme=""
  while [ $# -gt 0 ]; do
    case "$1" in
      --server) server=1 ;;
      --domain) domain="${2:-}"; shift ;;
      --cert) cert="${2:-}"; shift ;;
      --key) key="${2:-}"; shift ;;
      --letsencrypt) le=1 ;;
      --email) email="${2:-}"; shift ;;
      --pbx-domain) pbxdom="${2:-}"; shift ;;
      --staging) acme=staging ;;
      *) die "unknown option $1" ;;
    esac; shift
  done
  if [ -z "$server" ] && [ -n "$domain$cert$key$le$pbxdom$acme" ]; then
    die "--domain, --letsencrypt, --cert/--key and --pbx-domain are for the server install (add --server); a laptop uses http://localhost:8080"
  fi
  [ -z "$le" ] || [ -z "$cert$key" ] || die "use either --letsencrypt or --cert/--key, not both"
  if [ -n "$server" ]; then   # HTTPS settings: the file's values (kept on a re-install), changed by any option given
    https_file
    [ -n "$domain" ] && hset DOMAIN "$domain"
    [ -n "$pbxdom" ] && hset PBX_DOMAIN "$pbxdom"
    [ -n "$email" ] && hset EMAIL "$email"
    [ -n "$acme" ] && hset ACME_SERVER "$acme"
    [ -n "$le" ] && hset CERT_SOURCE letsencrypt
    if [ -n "$cert$key" ]; then
      [ -f "$cert" ] && [ -f "$key" ] || die "--cert and --key: both files are needed"
      hset OWN_CERT "$(readlink -f "$cert")"; hset OWN_KEY "$(readlink -f "$key")"; hset CERT_SOURCE own
    fi
    ( https_check ) || exit 1
    domain="$(hget DOMAIN)"
  fi
  checks

  say "1/8  Installing what's missing from Ubuntu"
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq
  local pkgs="python3 python3-venv python3-pip nginx openssl curl rsync ca-certificates sox ffmpeg espeak-ng iproute2 procps"   # ffmpeg: voice messages; espeak-ng: prompts
  [ -n "$server" ] && pkgs="$pkgs postgresql"
  # shellcheck disable=SC2086
  apt-get install -y -qq $pkgs > /dev/null
  python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)' || die "Python 3.12 or newer is needed (Ubuntu 24.04 has it)"
  has_systemd && systemctl disable --now nginx >/dev/null 2>&1 || true   # we run nginx with our own settings

  say "2/8  Copying the application to $APP"
  mkdir -p "$OPT" "$CONF" "$DATA/storage" "$LOGS" "$RUN"
  chmod 700 "$CONF"
  rsync -a --delete --exclude .git --exclude '__pycache__' --exclude '*.db' --exclude '.pytest_cache' --exclude 'platform/storage' "$PKG/" "$APP/"
  if [ -n "$server" ]; then echo server > "$CONF/mode"; else echo laptop > "$CONF/mode"; fi

  say "3/8  Python packages (first time: a few minutes)"
  [ -x "$VENV/bin/python" ] || python3 -m venv "$VENV"
  "$VENV/bin/pip" install -q --upgrade pip > /dev/null
  "$VENV/bin/pip" install -q -r "$APP/platform/requirements.txt" -r "$APP/fastpay-connect-adapter/requirements.txt"

  say "4/8  Settings and secrets ($CONF, readable by root only)"
  write_settings "$server" "$domain"

  if [ -n "$server" ]; then
    say "5/8  PostgreSQL database"
    database
  else
    say "5/8  Database: a local file ($DATA/cc.db) with demo data"
  fi

  say "6/8  FastCC phone server: Asterisk 24 LTS"
  if [[ "$(/usr/sbin/asterisk -V 2>/dev/null)" == *"Asterisk 24.0.0"* ]]; then
    echo "     already installed: $(/usr/sbin/asterisk -V)"
  else
    echo "     building from the bundled source: 20-40 minutes the first time, please wait..."
    "$APP/infra/asterisk/install-asterisk.sh" --build > "$LOGS/asterisk-build.log" 2>&1 || { tail -20 "$LOGS/asterisk-build.log"; die "Asterisk build failed (full log: $LOGS/asterisk-build.log)"; }
    echo "     $(/usr/sbin/asterisk -V)"
  fi
  mkdir -p /etc/fastpay-blue && cp "$CONF/pbx.env" /etc/fastpay-blue/pbx.env 2>/dev/null || true
  local r; r="$(PBX_ENV="$CONF/pbx.env" "$APP/infra/asterisk/install-asterisk.sh" --render | tail -1)" || die "pbx.env is incomplete"
  rm -rf "$r"    # the check above made sure every value is filled in
  if [ -z "$server" ]; then
    cp "$APP/installer/fastpay_test_lines.conf" /etc/asterisk/fastpay_test_lines.conf 2>/dev/null || true
  else
    rm -f /etc/asterisk/fastpay_test_lines.conf
  fi

  say "7/8  Web server (nginx)"
  web "$server" "$domain"
  if [ -n "$server" ] && ! https_apply; then
    [ "$(hget CERT_SOURCE)" = letsencrypt ] && hset CERT_SOURCE self-signed
    self_signed; web server "$domain"
    warn "continuing with a temporary certificate; when the cause above is fixed: sudo fastpay-blue https --letsencrypt"
  fi

  say "8/8  Services, video meetings, backups and attack protection"
  media_setup || warn "video meetings not set up; fix $MEDIA_ENV, then: sudo fastpay-blue media"
  if [ -n "$server" ] && has_systemd; then systemd_units; fi
  backup_setup
  if [ -n "$server" ]; then cmd_protect || warn "attack protection not set up; later: sudo fastpay-blue protect"; fi
  cat > /usr/local/bin/fastpay-blue <<EOF
#!/bin/sh
exec "$APP/installer/fastpay-blue.sh" "\$@"
EOF
  chmod 755 /usr/local/bin/fastpay-blue

  echo
  say "Installed."
  if [ -n "$server" ]; then
    echo "   Start:  sudo fastpay-blue start          Then create the first administrator:"
    echo "           sudo fastpay-blue admin <username> \"<Full name>\""
    echo "   Open:   https://$domain"
    if [ "$domain" = "$PLACEHOLDER_DOMAIN" ]; then
      echo "           ($domain is a placeholder: open https://$(local_ip) for now. Set your own domain any time:"
      echo "            sudo fastpay-blue https --domain cc.yourdomain.com --letsencrypt)"
    fi
    echo "   HTTPS settings: $HTTPS_ENV   (sudo fastpay-blue https --show)"
    echo "   Backups: every night at $(bget BACKUP_HOUR):$(printf %02d "$((10#$(bget BACKUP_MINUTE)))") to $(bget BACKUP_DIR) (settings: $BACKUP_ENV)."
    echo "            Keep a copy of $BACKUP_KEY somewhere safe, away from this server: without it backups can't be opened."
    media_ports
  else
    echo "   Start:  sudo fastpay-blue run            (keep the window open; Ctrl+C stops)"
    echo "   Open:   http://localhost:8080"
    echo "   Sign in as agent, supervisor, manager, compliance or admin. Password: $(grep ^CC_DEMO_PASSWORD= "$CONF/app.env" | cut -d= -f2)"
  fi
}

checks() {
  grep -qE '^ID=ubuntu' /etc/os-release || die "this installer is for Ubuntu (22.04 or 24.04)"
  local v; v="$(. /etc/os-release; echo "$VERSION_ID")"
  case "$v" in 22.04|24.04) ;; *) warn "tested on Ubuntu 24.04; you have $v" ;; esac
  local free; free="$(df -Pm / | awk 'NR==2{print $4}')"
  [ "$free" -gt 4000 ] || die "needs at least 4 GB free disk space (have ${free} MB)"
  local mem; mem="$(awk '/MemTotal/{print int($2/1024)}' /proc/meminfo)"
  [ "$mem" -gt 1800 ] || warn "only ${mem} MB of memory: 4 GB or more is recommended"
  [ -f "$PKG/infra/asterisk/source/asterisk-24.0.0.tar.gz" ] || die "the package is incomplete (infra/asterisk/source is missing)"
}

local_ip() { ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src") {print $(i+1); exit}}'; }
local_net() { ip -4 -o addr show 2>/dev/null | awk -v ip="$(local_ip)" '{split($4,a,"/"); if (a[1]==ip) {print $4; exit}}'; }

write_settings() {
  local server="$1" domain="$2"
  local env="$CONF/app.env" pbx="$CONF/pbx.env"
  # keep existing secrets on a re-install or update
  get() { [ -f "$env" ] && sed -n "s/^$1=//p" "$env" | head -1 || true; }
  local secret phone ari tel demo dbpw
  secret="$(get CC_SECRET_KEY)"; secret="${secret:-$(rand 32)}"
  phone="$(get CC_PHONE_SECRET)"; phone="${phone:-$(rand 32)}"
  ari="$(get CC_ARI_PASSWORD)"; ari="${ari:-$(rand 18)}"
  local ami; ami="$(get CC_AMI_PASSWORD)"; ami="${ami:-$(rand 18)}"
  tel="$(get CC_TELEPHONY_TOKEN)"; tel="${tel:-$(rand 24)}"
  demo="$(get CC_DEMO_PASSWORD)"; demo="${demo:-Demo-$(rand 5)}"
  dbpw="$(get CC_DB_PASSWORD)"; dbpw="${dbpw:-$(rand 20)}"
  local fp_url fp_id fp_secret
  fp_url="$(get FASTPAY_BASE_URL)"; fp_id="$(get FASTPAY_CLIENT_ID)"; fp_secret="$(get FASTPAY_CLIENT_SECRET)"
  if [ -z "$fp_id" ]; then fp_url=http://127.0.0.1:9001/b2b-test; fp_id=demo; fp_secret=demo-secret; fi
  local ip net; ip="$(local_ip)"; net="$(local_net)"; [ -n "$ip" ] || die "no network address found"
  local url
  # FastCC on this machine reaches the platform through nginx's internal port (loopback only)
  if [ -n "$server" ]; then url="http://127.0.0.1:8090"; else url="http://127.0.0.1:8080"; fi
  umask 077
  cat > "$env" <<EOF
# FastCC platform settings (written by fastpay-blue.sh; secrets kept on re-install). Edit, then: sudo fastpay-blue restart
CC_ENVIRONMENT=$( [ -n "$server" ] && echo uat || echo development)
CC_SECRET_KEY=$secret
CC_DATABASE_URL=$( [ -n "$server" ] && echo "postgresql+psycopg://cc_app:$dbpw@127.0.0.1:5432/cc" || echo "sqlite:///$DATA/cc.db")
CC_DB_PASSWORD=$dbpw
CC_COOKIE_SECURE=$( [ -n "$server" ] && echo true || echo false)
CC_SEED_DEMO_DATA=$( [ -n "$server" ] && echo false || echo true)
CC_DEMO_PASSWORD=$demo
CC_ADAPTER_URL=http://127.0.0.1:8081
CC_STORAGE_DIR=$DATA/storage
CC_ARI_URL=http://127.0.0.1:8088
CC_ARI_USER=cc
CC_ARI_PASSWORD=$ari
CC_AMI_HOST=127.0.0.1
CC_AMI_PASSWORD=$ami
CC_TELEPHONY_TOKEN=$tel
CC_PHONE_SECRET=$phone
CC_PHONE_SERVER=$( [ -n "$domain" ] && [ "$domain" != "$PLACEHOLDER_DOMAIN" ] && echo "$domain" || echo "$ip")
CC_PHONE_STUN=
# 9.1: the address in links sent to customers (satisfaction surveys); follows the HTTPS domain
CC_PUBLIC_URL=$( [ -n "$domain" ] && [ "$domain" != "$PLACEHOLDER_DOMAIN" ] && echo "https://$domain" || true)
CC_AGI_PORT=4573
CC_VOICE_AGENT_PORT=9093
# FastPay Connect: demo values use the built-in FastPay simulator. Put the real test or live credentials here.
FASTPAY_BASE_URL=$fp_url
FASTPAY_CLIENT_ID=$fp_id
FASTPAY_CLIENT_SECRET=$fp_secret
# Optional services (empty = off): Claude API, speech, identity verification, adverse media
CC_ANTHROPIC_API_KEY=$(get CC_ANTHROPIC_API_KEY)
CC_AZURE_SPEECH_KEY=$(get CC_AZURE_SPEECH_KEY)
CC_IDV_API_KEY=$(get CC_IDV_API_KEY)
CC_ADVERSE_MEDIA_API_KEY=$(get CC_ADVERSE_MEDIA_API_KEY)
CC_SPEECH_HTTP_TOKEN=$(get CC_SPEECH_HTTP_TOKEN)
# 8.5: System settings > Integrations (FastPay API, customer & KYC, SMS, AI, speech) keeps its keys sealed in the database.
# The adapter reads Fastpay Connect's address and keys from this folder (only this machine's services can read it).
CC_INTEGRATIONS_DIR=$DATA/integrations
FASTPAY_CONFIG_FILE=$DATA/integrations/fastpay-connect.json
EOF
  cat > "$pbx" <<EOF
# FastCC (Asterisk) settings for this machine (written by fastpay-blue.sh)
PBX_PUBLIC_IP=$ip
PBX_PRIVATE_IP=127.0.0.1
AGENT_CIDR=${net:-$ip/32}
APP_PRIVATE_IP=127.0.0.1
CC_PLATFORM_HOST=127.0.0.1
CC_ARI_USER=cc
CC_ARI_PASSWORD=$ari
CC_AMI_PASSWORD=$ami
CC_OUTBOUND_CALLER_ID=$(sed -n 's/^CC_OUTBOUND_CALLER_ID=//p' "$pbx" 2>/dev/null | head -1 | grep . || echo +18005550100)
CC_RECORD_CALLS=yes
CALLBACK_MAILBOX_PIN=$(sed -n 's/^CALLBACK_MAILBOX_PIN=//p' "$pbx" 2>/dev/null | head -1 | grep . || echo $((RANDOM % 9000 + 1000)))
PHONE_SECRET=$phone
CC_PLATFORM_URL=$url
CC_TELEPHONY_TOKEN=$tel
# SIP carriers (trunks): set them up in the browser, Phone system > SIP trunks (administrators).
EOF
  umask 022
  chmod 600 "$env" "$pbx"
  install -d -m 700 "$DATA/integrations"
}

database() {
  local dbpw; dbpw="$(sed -n 's/^CC_DB_PASSWORD=//p' "$CONF/app.env")"
  if has_systemd; then systemctl enable --now postgresql >/dev/null 2>&1 || true
  else pg_ctlcluster "$(ls /etc/postgresql | sort -V | tail -1)" main start 2>/dev/null || true; fi
  for _ in $(seq 1 20); do su postgres -c "psql -qtAc 'select 1'" >/dev/null 2>&1 && break; sleep 1; done
  su postgres -c "psql -qtAc \"select 1 from pg_roles where rolname='cc_app'\"" | grep -q 1 \
    || su postgres -c "psql -qc \"create role cc_app login password '$dbpw'\""
  su postgres -c "psql -qc \"alter role cc_app password '$dbpw'\"" >/dev/null
  su postgres -c "psql -qtAc \"select 1 from pg_database where datname='cc'\"" | grep -q 1 \
    || su postgres -c "psql -qc 'create database cc owner cc_app'"
  (cd "$APP/platform" && set -a && . "$CONF/app.env" && set +a && "$VENV/bin/alembic" upgrade head) > "$LOGS/migrate.log" 2>&1 \
    || { tail -20 "$LOGS/migrate.log"; die "database migration failed"; }
  echo "     database ready (schema $(cd "$APP/platform" && set -a && . "$CONF/app.env" && set +a && "$VENV/bin/alembic" current 2>/dev/null | tail -1))"
}

web() {   # nginx settings; a server always has a certificate to start with (the HTTPS settings replace it)
  local server="$1" domain="$2" conf=/etc/nginx/fastpay-blue.conf
  if [ -n "$server" ] && [ ! -f "$CONF/tls/fullchain.pem" ]; then
    install -d -m 700 "$CONF/tls"
    openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 30 -subj "/CN=$domain" -addext "subjectAltName=DNS:$domain" \
      -keyout "$CONF/tls/privkey.pem" -out "$CONF/tls/fullchain.pem" 2>/dev/null
    chmod 600 "$CONF/tls/"*
  fi
  {
    echo "# FastCC (written by fastpay-blue.sh)"
    echo "worker_processes auto; pid $RUN/nginx.pid; error_log $LOGS/nginx-error.log;"
    echo "events { worker_connections 1024; }"
    echo "http {"
    echo "  include /etc/nginx/mime.types; access_log $LOGS/nginx-access.log; server_tokens off; client_max_body_size 20m;"
    echo "  upstream platform { server 127.0.0.1:8000; keepalive 16; }"
    echo "  upstream fastpay_blue { server 127.0.0.1:8088; }"
    echo "  limit_req_zone \$binary_remote_addr zone=login:10m rate=10r/m;"
    echo "  limit_req_zone \$binary_remote_addr zone=public:10m rate=60r/m;"
    if [ -n "$server" ]; then
      echo "  server { listen 80; server_name $domain;"
      echo "    location /.well-known/acme-challenge/ { root $ACME; default_type text/plain; }   # Let's Encrypt's checks"
      echo "    location / { return 301 https://\$host\$request_uri; } }"
      echo "  server {"
      echo "    listen 443 ssl http2; server_name $domain;   # this form works on Ubuntu 22.04 and 24.04 nginx"
      echo "    ssl_certificate $CONF/tls/fullchain.pem; ssl_certificate_key $CONF/tls/privkey.pem; ssl_protocols TLSv1.2 TLSv1.3;"
      [ "$(hget HSTS)" = yes ] && echo "    add_header Strict-Transport-Security \"max-age=31536000\" always;"
    else
      echo "  server {"
      echo "    listen 8080;   # http://localhost:8080 (the browser allows the microphone on localhost)"
    fi
    locations
    echo "  }"
    if [ -n "$server" ]; then
      echo "  server {"
      echo "    listen 127.0.0.1:8090;   # internal: FastCC on this machine fetches its settings here"
      locations
      echo "  }"
    fi
    echo "}"
  } > "$conf"
  nginx -t -c "$conf" > /dev/null 2>&1 || { nginx -t -c "$conf"; die "nginx settings are invalid"; }
}

locations() {
    cat <<'EOF'
    proxy_http_version 1.1; proxy_set_header Connection ""; proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $remote_addr; proxy_set_header X-Forwarded-Proto $scheme;
    # only FastCC (on this machine) may use the phone-system paths
    location ~ ^/api/(telephony/(route|calls|phones|pbx-config|pbx-status)|ivr/(start|[^/]+/(input|hangup))|meetings/events)$ { allow 127.0.0.1; deny all; proxy_pass http://platform; }
    location /rtc {   # 9.0: video meetings (the video server on this machine)
      proxy_pass http://127.0.0.1:7880; proxy_set_header Upgrade $http_upgrade; proxy_set_header Connection "upgrade";
      proxy_read_timeout 1h; proxy_send_timeout 1h;
    }
    location ~ ^/(login|forgot|reset)$ { limit_req zone=login burst=5 nodelay; proxy_pass http://platform; }
    location ~ ^/(s/[A-Za-z0-9_-]+|api/public/surveys/app|api/public/chat/[a-z]+|api/public/app/chat/messages|chat/widget\.js)$ { limit_req zone=public burst=30 nodelay; proxy_pass http://platform; }   # 9.1-9.2: surveys, website and app chat
    location = /phone/ws {
      auth_request /_phone_auth;
      proxy_pass http://fastpay_blue/ws; proxy_set_header Upgrade $http_upgrade; proxy_set_header Connection "upgrade";
      proxy_read_timeout 1h; proxy_send_timeout 1h;
    }
    location = /_phone_auth { internal; proxy_pass http://platform/api/phone/auth; proxy_pass_request_body off;
      proxy_set_header Content-Length ""; proxy_set_header X-CC-Background "1"; }
    location / { proxy_pass http://platform; }
EOF
}

systemd_units() {
  local s
  for s in $SERVICES_SERVER meet turn nginx; do
    cat > "/etc/systemd/system/fastpay-blue-$s.service" <<EOF
[Unit]
Description=FastCC: $s
After=network-online.target postgresql.service
Wants=network-online.target

[Service]
ExecStart=$APP/installer/fastpay-blue.sh _exec $s
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF
  done
  systemctl daemon-reload
  systemctl disable asterisk >/dev/null 2>&1 || true      # started by fastpay-blue-asterisk instead
}

# ------------------------------------------------------------------------------------------------- HTTPS
#  Every HTTPS setting lives in /etc/fastpay-blue/https.env, written with working defaults at install. Change a value
#  there (or use the options of "fastpay-blue https"), then run: sudo fastpay-blue https
#  Let's Encrypt: certbot renews when due; its deploy hook runs "fastpay-blue certs", which puts the new certificate in
#  place for nginx (reloaded at once, without interruption) and for the phone server (restarted only when no call is
#  up, inside the restart window, or once it has waited too long; a cron entry checks every 10 minutes).
HTTPS_ENV="$CONF/https.env"
PLACEHOLDER_DOMAIN=fastcc.local
DOMAIN_RE='^([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}$'
HTTPS_KEYS="DOMAIN PBX_DOMAIN CERT_SOURCE EMAIL ACME_SERVER KEY_TYPE OWN_CERT OWN_KEY RENEW_HOURS RENEW_MINUTE PBX_RESTART_FROM PBX_RESTART_TO PBX_RESTART_MAX_WAIT_DAYS HSTS"

web_domain() { { grep -o 'server_name [^; ]*' /etc/nginx/fastpay-blue.conf 2>/dev/null || true; } | awk '$2 != "_" {print $2; exit}'; }

https_template() {   # the settings file with its defaults and what each one means
  cat <<'T'
# FastCC HTTPS settings (written by fastpay-blue.sh). Readable by root only.
# Change a value, then run:  sudo fastpay-blue https      Show what is in use:  sudo fastpay-blue https --show

# Web address staff open in the browser. "fastcc.local" is a placeholder that works on the local network with a
# temporary certificate; put your own domain here (its DNS must point to this server) to use Let's Encrypt.
DOMAIN=fastcc.local

# Phone server's public name, for WhatsApp calls (Meta connects to it on TCP 5061). Empty: not needed.
# With Let's Encrypt, one certificate covers both names.
PBX_DOMAIN=

# Where the certificate comes from: self-signed (temporary; browsers warn, WhatsApp refuses it),
# letsencrypt (free, trusted, renews by itself), or own (your certificate: OWN_CERT and OWN_KEY below).
CERT_SOURCE=self-signed

# Let's Encrypt: e-mail for account notices (optional).
EMAIL=

# Let's Encrypt service: production, staging (for trials: not trusted, but no rate limits) or the https:// address of
# another ACME directory.
ACME_SERVER=production

# Kind of key: ecdsa (smaller, faster) or rsa (for very old devices).
KEY_TYPE=ecdsa

# Your own certificate (CERT_SOURCE=own): full paths to the full-chain certificate and its private key, PEM files.
OWN_CERT=
OWN_KEY=

# When to check for renewal (hours of the day, comma-separated; minute of the hour). certbot renews when about a third
# of the certificate's life is left (30 days of 90).
RENEW_HOURS=4,16
RENEW_MINUTE=23

# The phone server reads its certificate only when it starts. After a renewal it restarts only when no call is up,
# between these hours (0-23; FROM later than TO means overnight, e.g. 22 and 5) ...
PBX_RESTART_FROM=1
PBX_RESTART_TO=5
# ... or at any hour once it has waited this many days.
PBX_RESTART_MAX_WAIT_DAYS=7

# Tell browsers to use HTTPS only for this domain (HSTS): yes or no. Leave yes once a trusted certificate is in place.
HSTS=yes
T
}

https_default() { https_template | sed -n "s/^$1=//p" | head -1; }

hget() {   # a setting: the file's value, else the default
  local v=""
  if [ -f "$HTTPS_ENV" ] && grep -q "^$1=" "$HTTPS_ENV"; then v="$(sed -n "s/^$1=//p" "$HTTPS_ENV" | head -1)"; else v="$(https_default "$1")"; fi
  printf '%s' "$v"
}

hset() {   # change one setting in the file, keeping everything else (values were checked by the caller)
  https_file
  if grep -q "^$1=" "$HTTPS_ENV"; then
    local tmp; tmp="$(mktemp)"
    awk -v k="$1" -v v="$2" 'BEGIN{FS=OFS="="} $1==k {print k "=" v; next} {print}' "$HTTPS_ENV" > "$tmp" && cat "$tmp" > "$HTTPS_ENV" && rm -f "$tmp"
  else
    printf '%s=%s\n' "$1" "$2" >> "$HTTPS_ENV"
  fi
}

https_file() {   # create the settings file with its defaults (and what an earlier version set up)
  [ -f "$HTTPS_ENV" ] && return 0
  install -d -m 700 "$CONF"
  ( umask 077; https_template > "$HTTPS_ENV" )
  local dom="" pbxdom=""
  if [ -f "$CONF/https" ]; then   # 8.7.1 first build
    dom="$(sed -n 's/^DOMAIN=//p' "$CONF/https")"; pbxdom="$(sed -n 's/^PBX_DOMAIN=//p' "$CONF/https")"
    rm -f "$CONF/https"
  fi
  [ -n "$dom" ] || dom="$(web_domain)"
  [ -n "$dom" ] && hset DOMAIN "$dom"
  [ -n "$pbxdom" ] && hset PBX_DOMAIN "$pbxdom"
  [ -d "$LE_LIVE" ] && hset CERT_SOURCE letsencrypt
  return 0
}

https_check() {   # every setting, with a plain message for the first one that's wrong
  local v h
  v="$(hget DOMAIN)"; [[ "$v" =~ $DOMAIN_RE ]] || die "DOMAIN=$v: a name like cc.fastpay.example (not an IP address)"
  v="$(hget PBX_DOMAIN)"; [ -z "$v" ] || [[ "$v" =~ $DOMAIN_RE ]] || die "PBX_DOMAIN=$v: the phone server's name, e.g. pbx.fastpay.example, or empty"
  v="$(hget CERT_SOURCE)"; case "$v" in letsencrypt|own|self-signed) ;; *) die "CERT_SOURCE=$v: letsencrypt, own or self-signed" ;; esac
  v="$(hget EMAIL)"; [ -z "$v" ] || [[ "$v" =~ ^[^@[:space:]]+@[^@[:space:]]+\.[A-Za-z]{2,}$ ]] || die "EMAIL=$v: an address like it@fastpay.example, or empty"
  v="$(hget ACME_SERVER)"; case "$v" in production|staging|https://*) ;; *) die "ACME_SERVER=$v: production, staging or an https:// address" ;; esac
  v="$(hget KEY_TYPE)"; case "$v" in ecdsa|rsa) ;; *) die "KEY_TYPE=$v: ecdsa or rsa" ;; esac
  v="$(hget RENEW_HOURS)"; [[ "$v" =~ ^[0-9]{1,2}(,[0-9]{1,2})*$ ]] || die "RENEW_HOURS=$v: hours 0-23, comma-separated, e.g. 4,16"
  for h in ${v//,/ }; do [ "$((10#$h))" -le 23 ] || die "RENEW_HOURS=$v: hours 0-23"; done
  v="$(hget RENEW_MINUTE)"; [[ "$v" =~ ^[0-9]{1,2}$ ]] && [ "$((10#$v))" -le 59 ] || die "RENEW_MINUTE=$v: 0-59"
  for h in PBX_RESTART_FROM PBX_RESTART_TO; do
    v="$(hget $h)"; [[ "$v" =~ ^[0-9]{1,2}$ ]] && [ "$((10#$v))" -le 23 ] || die "$h=$v: an hour, 0-23"
  done
  v="$(hget PBX_RESTART_MAX_WAIT_DAYS)"; [[ "$v" =~ ^[0-9]{1,2}$ ]] && [ "$((10#$v))" -ge 1 ] && [ "$((10#$v))" -le 60 ] || die "PBX_RESTART_MAX_WAIT_DAYS=$v: 1-60"
  v="$(hget HSTS)"; case "$v" in yes|no) ;; *) die "HSTS=$v: yes or no" ;; esac
  if [ "$(hget CERT_SOURCE)" = own ]; then
    [ -f "$(hget OWN_CERT)" ] || die "OWN_CERT: file not found ($(hget OWN_CERT)). Give the full path to the full-chain certificate"
    [ -f "$(hget OWN_KEY)" ] || die "OWN_KEY: file not found ($(hget OWN_KEY)). Give the full path to the private key"
  fi
  if [ "$(hget CERT_SOURCE)" = letsencrypt ]; then
    local n reserved=""
    for n in "$(hget DOMAIN)" $(hget PBX_DOMAIN); do
      case "$n" in *.local|*.localhost|*.test|*.example|*.invalid|*.internal|*.lan|*.home.arpa) reserved="$n" ;; esac
    done
    if [ -n "$reserved" ] && [[ "$(hget ACME_SERVER)" != https://* ]]; then
      die "Let's Encrypt only issues certificates for public domains; $reserved is a placeholder or private name. Set DOMAIN (and PBX_DOMAIN) to your own names first: sudo fastpay-blue https --domain cc.yourdomain.com --letsencrypt"
    fi
  fi
}

https_cmd() {   # sudo fastpay-blue https [options]: change settings, then apply them
  need_root
  [ "$(mode)" = server ] || die "HTTPS settings are for the server install; a laptop uses http://localhost:8080"
  https_file
  local show="" own_c="" own_k="" given="$#" before; before="$(mktemp)"; cp "$HTTPS_ENV" "$before"
  while [ $# -gt 0 ]; do
    case "$1" in
      --show) show=1 ;;
      --domain) hset DOMAIN "${2:-}"; shift ;;
      --pbx-domain) [ "${2:-}" = none ] && hset PBX_DOMAIN "" || hset PBX_DOMAIN "${2:-}"; shift ;;
      --email) hset EMAIL "${2:-}"; shift ;;
      --letsencrypt) hset CERT_SOURCE letsencrypt ;;
      --self-signed) hset CERT_SOURCE self-signed ;;
      --cert) own_c="${2:-}"; shift ;;
      --key) own_k="${2:-}"; shift ;;
      --staging) hset ACME_SERVER staging ;;
      --production) hset ACME_SERVER production ;;
      --acme-server) hset ACME_SERVER "${2:-}"; shift ;;
      --key-type) hset KEY_TYPE "${2:-}"; shift ;;
      --hsts) hset HSTS "${2:-}"; shift ;;
      *) die "unknown option $1. Options: --show --domain NAME --pbx-domain NAME|none --letsencrypt --self-signed --cert FILE --key FILE --email ADDRESS --staging --production --key-type ecdsa|rsa --hsts yes|no (more in $HTTPS_ENV)" ;;
    esac; shift
  done
  if [ -n "$own_c$own_k" ]; then
    [ -n "$own_c" ] && [ -n "$own_k" ] || die "give both --cert and --key"
    hset OWN_CERT "$(readlink -f "$own_c")"; hset OWN_KEY "$(readlink -f "$own_k")"; hset CERT_SOURCE own
  fi
  if ! ( https_check ); then
    if [ "$given" = 0 ]; then echo "Correct it in $HTTPS_ENV and run again."; else cat "$before" > "$HTTPS_ENV"; echo "Nothing changed."; fi
    rm -f "$before"; exit 1
  fi
  if [ -n "$show" ]; then rm -f "$before"; https_show; return 0; fi
  if ! https_apply now; then   # put the settings (and the web address nginx answers to) back as they were
    cat "$before" > "$HTTPS_ENV"; rm -f "$before"
    web server "$(hget DOMAIN)"; if nginx_up; then nginx -c /etc/nginx/fastpay-blue.conf -s reload 2>/dev/null || true; fi
    echo "Settings unchanged; the certificate in use stays as it was."; exit 1
  fi
  rm -f "$before"
  https_show
}

https_show() {
  local k
  echo "Settings ($HTTPS_ENV):"
  for k in $HTTPS_KEYS; do printf '  %-26s %s\n' "$k" "$(hget "$k")"; done
  echo "In use:"
  printf '  web (port 443)      '; cert_line "$CONF/tls/fullchain.pem"
  printf '  phone (port 5061)   '; cert_line /etc/asterisk/keys/pbx.crt
  [ -f "$CONF/pbx-cert-pending" ] && echo "  The phone server restarts with the new certificate at the next quiet moment (no call up, $(hget PBX_RESTART_FROM):00-$(hget PBX_RESTART_TO):00)"
  [ "$(hget DOMAIN)" = "$PLACEHOLDER_DOMAIN" ] && echo "  DOMAIN is still the placeholder: sudo fastpay-blue https --domain cc.yourdomain.com --letsencrypt"
  return 0
}

https_apply() {   # put the settings into effect; "now": the phone server may restart at once if no call is up
  local dom src old
  dom="$(hget DOMAIN)"; src="$(hget CERT_SOURCE)"
  old="$(sed -n 's/^DOMAIN=//p' "$CONF/https.applied" 2>/dev/null)"; [ -n "$old" ] || old="$(web_domain)"
  install -d -m 700 "$CONF/tls"
  case "$src" in
    letsencrypt) web server "$dom"; letsencrypt || return 1 ;;
    own)         own_cert || return 1; le_hooks_off; web server "$dom" ;;
    self-signed) self_signed; le_hooks_off; web server "$dom" ;;
  esac
  nginx_up && { nginx -c /etc/nginx/fastpay-blue.conf -s reload 2>/dev/null || true; }
  if [ -n "$old" ] && [ "$old" != "$dom" ]; then domain_moved "$old" "$dom"; fi
  { echo "DOMAIN=$dom"; echo "SOURCE=$src"; echo "NAMES=$(https_names)"; echo "KEY_TYPE=$(hget KEY_TYPE)"; echo "ACME_SERVER=$(hget ACME_SERVER)"; } > "$CONF/https.applied"
  chmod 600 "$CONF/https.applied"
  [ "${1:-}" = now ] && pbx_restart_when_idle now
  return 0
}

https_names() { local p; p="$(hget PBX_DOMAIN)"; if [ -n "$p" ] && [ "$p" != "$(hget DOMAIN)" ]; then echo "$(hget DOMAIN) $p"; else hget DOMAIN; fi; }

domain_moved() {   # the web address changed: tell the platform (phone settings shown to staff use it)
  local old="$1" new="$2" cur
  cur="$(sed -n 's/^CC_PHONE_SERVER=//p' "$CONF/app.env" 2>/dev/null | head -1)"
  if [ -z "$cur" ] || [ "$cur" = "$old" ] || [ "$cur" = "$PLACEHOLDER_DOMAIN" ] || [[ "$cur" =~ ^[0-9.]+$ ]]; then
    sed -i "s|^CC_PHONE_SERVER=.*|CC_PHONE_SERVER=$new|" "$CONF/app.env"
  fi
  media_setup >/dev/null 2>&1 || true      # 9.0: the relay's name and realm follow the web address
  if [ "$new" != "$PLACEHOLDER_DOMAIN" ]; then envset CC_PUBLIC_URL "https://$new"; else envset CC_PUBLIC_URL ""; fi   # 9.1: survey links
  local s
  for s in web meet turn; do
    if [ "$(mode)" = server ] && has_systemd && systemctl is-active -q "fastpay-blue-$s"; then systemctl restart "fastpay-blue-$s"
    elif alive "$s"; then stop_one "$s"; start_one "$s"; fi
  done
  say "Web address changed from $old to $new"
}

install_pair() {   # full-chain certificate, key: into place for nginx and the phone server
  install -m 600 "$1" "$CONF/tls/fullchain.pem"; install -m 600 "$2" "$CONF/tls/privkey.pem"
  if [ -d /etc/asterisk ] && ! cmp -s "$1" /etc/asterisk/keys/pbx.crt; then
    install -d -m 750 /etc/asterisk/keys
    install -m 600 "$1" /etc/asterisk/keys/pbx.crt; install -m 600 "$2" /etc/asterisk/keys/pbx.key
    chown asterisk:asterisk /etc/asterisk/keys/pbx.crt /etc/asterisk/keys/pbx.key 2>/dev/null || true
    if /usr/sbin/asterisk -rx "core show uptime" >/dev/null 2>&1; then date +%s > "$CONF/pbx-cert-pending"; fi
  fi
  turn_cert_reload
}

own_cert() {
  local c k; c="$(hget OWN_CERT)"; k="$(hget OWN_KEY)"
  openssl x509 -in "$c" -noout 2>/dev/null || { warn "OWN_CERT ($c) isn't a PEM certificate"; return 1; }
  [ "$(openssl x509 -in "$c" -noout -pubkey 2>/dev/null)" = "$(openssl pkey -in "$k" -pubout 2>/dev/null)" ] \
    || { warn "OWN_KEY ($k) isn't the private key of OWN_CERT"; return 1; }
  openssl x509 -in "$c" -noout -checkend 0 >/dev/null || { warn "OWN_CERT has expired ($(openssl x509 -in "$c" -noout -enddate | cut -d= -f2))"; return 1; }
  [[ "$(openssl x509 -in "$c" -noout -checkhost "$(hget DOMAIN)" 2>/dev/null)" == *"does match"* ]] \
    || warn "OWN_CERT isn't for $(hget DOMAIN): browsers will warn"
  install_pair "$c" "$k"
  say "Your own certificate is in place"
}

self_signed() {   # a temporary certificate for the current names (made again only when the names change)
  local names n san="" f="$CONF/tls/fullchain.pem"
  names="$(https_names)"
  for n in $names; do san="${san:+$san,}DNS:$n"; done
  if [ -f "$f" ] && [ "$(openssl x509 -in "$f" -noout -issuer 2>/dev/null | cut -d= -f2-)" = "$(openssl x509 -in "$f" -noout -subject 2>/dev/null | cut -d= -f2-)" ] \
     && [ "$(sed -n 's/^NAMES=//p' "$CONF/https.applied" 2>/dev/null)" = "$names" ] && openssl x509 -in "$f" -noout -checkend 864000 >/dev/null 2>&1; then
    return 0
  fi
  local d; d="$(mktemp -d)"
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 365 -subj "/CN=${names%% *}" -addext "subjectAltName=$san" \
    -keyout "$d/k.pem" -out "$d/c.pem" 2>/dev/null
  install_pair "$d/c.pem" "$d/k.pem"; rm -rf "$d"
  warn "temporary self-signed certificate for $names: browsers will warn and WhatsApp won't accept it"
  if [ "$(hget DOMAIN)" = "$PLACEHOLDER_DOMAIN" ]; then warn "for a trusted one: sudo fastpay-blue https --domain cc.yourdomain.com --letsencrypt"
  else warn "for a trusted one: sudo fastpay-blue https --letsencrypt"; fi
}

letsencrypt() {   # get or update the Let's Encrypt certificate for the names in the settings
  local conf=/etc/nginx/fastpay-blue.conf tmp="" rc=0 n force=()
  local names; names="$(https_names)"
  say "Free HTTPS certificate from Let's Encrypt for ${names// / and }"
  if [ ! -x "$CERTBOT" ]; then
    { python3 -m venv "$OPT/certbot" && "$OPT/certbot/bin/pip" install -q --upgrade pip && "$OPT/certbot/bin/pip" install -q certbot; } \
      > "$LOGS/certbot-install.log" 2>&1 || { warn "couldn't install certbot (log: $LOGS/certbot-install.log)"; return 1; }
  fi
  install -d -m 755 "$ACME/.well-known/acme-challenge"
  # Let's Encrypt fetches http://<name>/.well-known/acme-challenge/... from our nginx on port 80
  if nginx_up; then
    nginx -c "$conf" -s reload 2>/dev/null || true; sleep 1
  else
    if [ -n "$(ss -ltnH 'sport = :80' 2>/dev/null)" ]; then
      warn "port 80 is used by another program ($(ss -ltnpH 'sport = :80' 2>/dev/null | grep -o 'users:(("[^"]*' | cut -d'"' -f2 | head -1)): stop it and try again"
      return 1
    fi
    mkdir -p "$RUN" "$LOGS"; nginx -c "$conf" || { warn "couldn't start nginx for Let's Encrypt's check"; return 1; }; tmp=1
  fi
  local args=(); for n in $names; do args+=(-d "$n"); done
  if [ -n "$(hget EMAIL)" ]; then args+=(--email "$(hget EMAIL)" --no-eff-email); else args+=(--register-unsafely-without-email); fi
  case "$(hget ACME_SERVER)" in
    production) ;;
    staging) args+=(--test-cert) ;;
    *) args+=(--server "$(hget ACME_SERVER)") ;;
  esac
  # a different set of names, kind of key or service: a new certificate now, not at the next renewal
  if [ -d "$LE_LIVE" ] && [ "$(sed -n 's/^NAMES=//p;s/^KEY_TYPE=//p;s/^ACME_SERVER=//p' "$CONF/https.applied" 2>/dev/null | tr '\n' '|')" != "$names|$(hget KEY_TYPE)|$(hget ACME_SERVER)|" ]; then
    force=(--force-renewal)
  fi
  "$CERTBOT" certonly --non-interactive --agree-tos --cert-name "$LE_NAME" --key-type "$(hget KEY_TYPE)" \
      --webroot -w "$ACME" "${args[@]}" "${force[@]}" --keep-until-expiring > "$LOGS/letsencrypt.log" 2>&1 || rc=$?
  if [ -n "$tmp" ]; then
    nginx -c "$conf" -s quit 2>/dev/null || true
    for _ in 1 2 3 4 5 6 7 8 9 10; do nginx_up || break; sleep 0.5; done
  fi
  if [ "$rc" != 0 ]; then
    grep -E "Detail:|Domain:|Type:|rror" "$LOGS/letsencrypt.log" | tail -4 | sed 's/^/     /'
    warn "Let's Encrypt didn't issue the certificate. Check that ${names// / and } point to this server's public"
    warn "address and that port 80 is open to the internet (full log: $LOGS/letsencrypt.log)"
    return 1
  fi
  le_hooks
  certs
}

le_hooks() {   # renewals put the new certificate in place by themselves
  install -d -m 755 /etc/letsencrypt/renewal-hooks/deploy
  cat > /etc/letsencrypt/renewal-hooks/deploy/fastcc <<HOOK
#!/bin/sh
# FastCC: put a renewed certificate in place (written by fastpay-blue.sh)
case "\$RENEWED_LINEAGE" in */live/$LE_NAME) exec /usr/local/bin/fastpay-blue certs ;; esac
HOOK
  chmod 755 /etc/letsencrypt/renewal-hooks/deploy/fastcc
  cat > /etc/cron.d/fastcc-certs <<CRON
# FastCC (written by fastpay-blue.sh; times from $HTTPS_ENV): renew the Let's Encrypt certificate when it is due
# (about a third of its life left), and restart the phone server on a renewed certificate once no call is up
$((10#$(hget RENEW_MINUTE))) $(hget RENEW_HOURS) * * * root [ -x $CERTBOT ] && $CERTBOT renew -q >> $LOGS/letsencrypt.log 2>&1
*/10 * * * * root [ -x /usr/local/bin/fastpay-blue ] && /usr/local/bin/fastpay-blue certs --pending >/dev/null 2>&1
CRON
  chmod 644 /etc/cron.d/fastcc-certs
  command -v cron >/dev/null || DEBIAN_FRONTEND=noninteractive apt-get install -y -qq cron > /dev/null 2>&1 || true
  if has_systemd; then systemctl enable --now cron >/dev/null 2>&1 || true; fi
}

le_hooks_off() {   # another certificate source: renewals must not overwrite it (the phone restart check stays)
  rm -f /etc/letsencrypt/renewal-hooks/deploy/fastcc
  if [ -f /etc/cron.d/fastcc-certs ]; then
    cat > /etc/cron.d/fastcc-certs <<CRON
# FastCC (written by fastpay-blue.sh): restart the phone server on a new certificate once no call is up
*/10 * * * * root [ -x /usr/local/bin/fastpay-blue ] && /usr/local/bin/fastpay-blue certs --pending >/dev/null 2>&1
CRON
  fi
}

nginx_up() { local p; p="$(cat "$RUN/nginx.pid" 2>/dev/null)" && [ -n "$p" ] && kill -0 "$p" 2>/dev/null; }

certs() {   # put the Let's Encrypt certificate in place for nginx and the phone server; --pending: only the restart
  need_root
  if [ "${1:-}" = --pending ]; then pbx_restart_when_idle; return 0; fi
  [ -f "$LE_LIVE/fullchain.pem" ] || die "no Let's Encrypt certificate yet: sudo fastpay-blue https --letsencrypt"
  install -d -m 700 "$CONF/tls"
  install_pair "$LE_LIVE/fullchain.pem" "$LE_LIVE/privkey.pem"
  if nginx_up; then nginx -c /etc/nginx/fastpay-blue.conf -s reload 2>/dev/null || true; fi
  echo "$(date '+%F %T') certificate in place: $(cert_line "$CONF/tls/fullchain.pem")" >> "$LOGS/letsencrypt.log"
  say "$(cert_line "$CONF/tls/fullchain.pem")"
}

turn_cert_reload() {   # the relay (coturn) re-reads its certificate on SIGUSR2; restarted if that isn't possible
  local p; p="$(cat "$RUN/turnserver.pid" 2>/dev/null || true)"
  if [ -n "$p" ] && kill -0 "$p" 2>/dev/null; then kill -USR2 "$p" 2>/dev/null || true; fi
}

in_window() {   # is this hour inside FROM-TO (overnight when FROM > TO)?
  local h="$1" f t; f="$((10#$(hget PBX_RESTART_FROM)))"; t="$((10#$(hget PBX_RESTART_TO)))"
  if [ "$f" -le "$t" ]; then [ "$h" -ge "$f" ] && [ "$h" -lt "$t" ]; else [ "$h" -ge "$f" ] || [ "$h" -lt "$t" ]; fi
}

pbx_restart_when_idle() {   # the phone server reads its certificate when it starts: restart it, never during a call
  [ -f "$CONF/pbx-cert-pending" ] || return 0
  if ! /usr/sbin/asterisk -rx "core show uptime" >/dev/null 2>&1; then rm -f "$CONF/pbx-cert-pending"; return 0; fi
  local calls hour waited maxwait
  calls="$(/usr/sbin/asterisk -rx 'core show channels count' 2>/dev/null | awk '/active call/{print $1; exit}')"
  [ "${calls:-1}" = 0 ] || return 0
  hour="$(date +%-H)"; waited=$(( $(date +%s) - $(cat "$CONF/pbx-cert-pending") ))
  maxwait=$(( 10#$(hget PBX_RESTART_MAX_WAIT_DAYS) * 86400 ))
  # at once when asked from the command line; otherwise inside the window, or at any hour once it has waited too long
  if [ "${1:-}" = now ] || in_window "$hour" || [ "$waited" -gt "$maxwait" ]; then
    if [ "$(mode)" = server ] && has_systemd; then systemctl restart fastpay-blue-asterisk
    else stop_one asterisk; /usr/sbin/asterisk -rx "core stop now" >/dev/null 2>&1 || true; sleep 2; envload; pbx_config; start_one asterisk; fi
    rm -f "$CONF/pbx-cert-pending"
    echo "$(date '+%F %T') phone server restarted with the new certificate" >> "$LOGS/letsencrypt.log"
  fi
  return 0
}

cert_line() {   # who issued a certificate file and until when
  local f="${1:-$CONF/tls/fullchain.pem}"; [ -f "$f" ] || { echo "none"; return 0; }
  local who end
  if [ "$(openssl x509 -in "$f" -noout -issuer 2>/dev/null | cut -d= -f2-)" = "$(openssl x509 -in "$f" -noout -subject 2>/dev/null | cut -d= -f2-)" ]; then who=""
  else who="$(openssl x509 -in "$f" -noout -issuer -nameopt multiline 2>/dev/null | sed -n 's/^ *organizationName *= *//p; s/^ *commonName *= *//p' | head -1)"; fi
  end="$(openssl x509 -in "$f" -noout -enddate 2>/dev/null | cut -d= -f2)"
  if openssl x509 -in "$f" -noout -checkend 0 >/dev/null 2>&1; then
    printf '%s, valid until %s%s\n' "${who:-self-signed}" "$end" "$( [ "$(hget CERT_SOURCE)" = letsencrypt ] && [ -n "$who" ] && echo ' (renews by itself)')"
  else printf '%sEXPIRED%s on %s\n' "$c_bad" "$c_off" "$end"; fi
}

# ------------------------------------------------------------------------------------------------- backups (8.8)
#  Every night: the database, all settings and secrets, recordings and voicemail, in one encrypted file (AES-256, key in
#  /etc/fastpay-blue/backup.key: keep a copy of the key somewhere else, or the backups can't be opened). Kept for
#  BACKUP_KEEP_DAYS, copied to BACKUP_COPY_TO when set. Settings: /etc/fastpay-blue/backup.env.
#     sudo fastpay-blue backup                 make one now
#     sudo fastpay-blue backups                list them (and check each one's fingerprint)
#     sudo fastpay-blue restore <file> [--key <file>] [--yes]    put one back (this server or a new one)
BACKUP_ENV="$CONF/backup.env"
BACKUP_KEY="$CONF/backup.key"
BACKUP_STATUS="$DATA/backup-status.json"

backup_template() {
  cat <<'T'
# FastCC backups (written by fastpay-blue.sh). Readable by root only.
# Change a value, then run:  sudo fastpay-blue backup --apply     (makes no backup, only applies the schedule)

# yes: a backup every night; no: only when you run "sudo fastpay-blue backup"
BACKUP_ENABLED=yes
# Where backups are kept on this server
BACKUP_DIR=/var/backups/fastcc
# When (server time)
BACKUP_HOUR=2
BACKUP_MINUTE=17
# How many days of backups to keep here
BACKUP_KEEP_DAYS=14
# yes: include call recordings and voicemail (much bigger); no: database and settings only
BACKUP_RECORDINGS=yes
# A copy somewhere else after each backup (strongly advised): a mounted folder such as /mnt/backup/fastcc, or
# user@host:/path over ssh (root's ssh key must be allowed there). Empty: no copy.
BACKUP_COPY_TO=
T
}

bget() {
  local v=""
  if [ -f "$BACKUP_ENV" ] && grep -q "^$1=" "$BACKUP_ENV"; then v="$(sed -n "s/^$1=//p" "$BACKUP_ENV" | head -1)"
  else v="$(backup_template | sed -n "s/^$1=//p" | head -1)"; fi
  printf '%s' "$v"
}

backup_setup() {   # settings file, key and schedule (install and update)
  install -d -m 700 "$CONF"
  [ -f "$BACKUP_ENV" ] || ( umask 077; backup_template > "$BACKUP_ENV" )
  [ -f "$BACKUP_KEY" ] || ( umask 077; openssl rand -hex 32 > "$BACKUP_KEY" )
  backup_check
  install -d -m 700 "$(bget BACKUP_DIR)"
  if [ "$(bget BACKUP_ENABLED)" = yes ]; then
    cat > /etc/cron.d/fastcc-backup <<CRON
# FastCC nightly backup (written by fastpay-blue.sh; settings in $BACKUP_ENV)
$((10#$(bget BACKUP_MINUTE))) $((10#$(bget BACKUP_HOUR))) * * * root [ -x /usr/local/bin/fastpay-blue ] && /usr/local/bin/fastpay-blue backup --quiet >> $LOGS/backup.log 2>&1
CRON
    chmod 644 /etc/cron.d/fastcc-backup
    command -v cron >/dev/null || DEBIAN_FRONTEND=noninteractive apt-get install -y -qq cron > /dev/null 2>&1 || true
    if has_systemd; then systemctl enable --now cron >/dev/null 2>&1 || true; fi
  else
    rm -f /etc/cron.d/fastcc-backup
  fi
}

backup_check() {
  local v
  v="$(bget BACKUP_ENABLED)"; case "$v" in yes|no) ;; *) die "BACKUP_ENABLED=$v: yes or no" ;; esac
  v="$(bget BACKUP_DIR)"; [[ "$v" =~ ^/[A-Za-z0-9._/-]+$ ]] && [ "$v" != / ] || die "BACKUP_DIR=$v: a full folder path, e.g. /var/backups/fastcc"
  v="$(bget BACKUP_HOUR)"; [[ "$v" =~ ^[0-9]{1,2}$ ]] && [ "$((10#$v))" -le 23 ] || die "BACKUP_HOUR=$v: 0-23"
  v="$(bget BACKUP_MINUTE)"; [[ "$v" =~ ^[0-9]{1,2}$ ]] && [ "$((10#$v))" -le 59 ] || die "BACKUP_MINUTE=$v: 0-59"
  v="$(bget BACKUP_KEEP_DAYS)"; [[ "$v" =~ ^[0-9]{1,3}$ ]] && [ "$((10#$v))" -ge 1 ] && [ "$((10#$v))" -le 365 ] || die "BACKUP_KEEP_DAYS=$v: 1-365"
  v="$(bget BACKUP_RECORDINGS)"; case "$v" in yes|no) ;; *) die "BACKUP_RECORDINGS=$v: yes or no" ;; esac
  v="$(bget BACKUP_COPY_TO)"; [ -z "$v" ] || [[ "$v" =~ ^(/[A-Za-z0-9._/-]+|[A-Za-z0-9._-]+@[A-Za-z0-9.-]+:[A-Za-z0-9._/~-]+)$ ]] \
    || die "BACKUP_COPY_TO=$v: a folder (/mnt/backup/fastcc) or user@host:/path"
}

backup_status() {   # ok|failed, file, bytes, copy result, message → JSON the platform shows (System issues, Security page)
  local now; now="$(date -u +%FT%TZ)"
  python3 - "$BACKUP_STATUS" "$now" "$@" <<'PY'
import json, sys, os
f, now, state, file, size, copied, msg = sys.argv[1:8]
try:
    old = json.load(open(f))
except Exception:
    old = {}
d = {"at": now, "state": state, "file": os.path.basename(file), "bytes": int(size or 0), "copied": copied, "message": msg,
     "last_ok_at": now if state == "ok" else old.get("last_ok_at"), "last_ok_file": os.path.basename(file) if state == "ok" else old.get("last_ok_file")}
tmp = f + ".tmp"; json.dump(d, open(tmp, "w")); os.replace(tmp, f)
PY
}

cmd_backup() {
  need_root; [ "$(mode)" != none ] || die "not installed yet"
  local quiet="" apply=""
  for a in "$@"; do case "$a" in --quiet) quiet=1 ;; --apply) apply=1 ;; *) die "unknown option $a (backup [--apply])" ;; esac; done
  backup_setup
  if [ -n "$apply" ]; then say "Backup settings applied: $( [ "$(bget BACKUP_ENABLED)" = yes ] && echo "every night at $(bget BACKUP_HOUR):$(printf %02d "$((10#$(bget BACKUP_MINUTE)))")" || echo "no nightly backup")"; return 0; fi
  local dir ts work out rc=0 msg=""
  dir="$(bget BACKUP_DIR)"; ts="$(date +%Y%m%d-%H%M%S)"; work="$dir/.work-$ts"; out="$dir/fastcc-$(hostname -s)-$ts.tar.gz.enc"
  install -d -m 700 "$dir"
  exec 9> "$dir/.lock"
  flock -n 9 || die "another backup is running"
  rm -rf "$dir"/.work-* "$dir"/*.part      # what an interrupted backup left (it may hold unencrypted data)
  install -d -m 700 "$work"
  trap "rm -rf '$work'" EXIT
  [ -n "$quiet" ] || say "Backing up FastCC to $out"
  # 1. database: a consistent copy while FastCC keeps running
  if [ "$(mode)" = server ]; then
    su postgres -c "pg_dump -Fc cc" > "$work/database.dump" 2> "$work/err" || { rc=1; msg="database: $(tail -1 "$work/err")"; }
  else
    "$VENV/bin/python" -c "import sqlite3,sys; s=sqlite3.connect(sys.argv[1]); d=sqlite3.connect(sys.argv[2]); s.backup(d); d.close()" \
      "$DATA/cc.db" "$work/cc.db" 2> "$work/err" || { rc=1; msg="database: $(tail -1 "$work/err")"; }
  fi
  # 2. settings, secrets, keys, integrations; recordings and voicemail when asked
  local paths=("$CONF" "$DATA/integrations" "$DATA/storage" /etc/asterisk/keys)
  if [ "$(bget BACKUP_RECORDINGS)" = yes ]; then paths+=(/var/spool/asterisk/monitor /var/spool/asterisk/voicemail); fi
  local have=(); for p in "${paths[@]}"; do [ -e "$p" ] && have+=("${p#/}"); done
  if [ "$rc" = 0 ]; then
    tar -C / --exclude="${BACKUP_KEY#/}" --exclude='etc/fastpay-blue/*.tmp' -czf "$work/files.tar.gz" "${have[@]}" 2> "$work/err" \
      || { rc=1; msg="files: $(tail -1 "$work/err")"; }
  fi
  if [ "$rc" = 0 ]; then
    { echo "{\"product\":\"FastCC\",\"version\":\"$(cat "$APP/VERSION" 2>/dev/null)\",\"mode\":\"$(mode)\",\"host\":\"$(hostname)\",\"at\":\"$(date -u +%FT%TZ)\","
      echo "\"schema\":\"$(cd "$APP/platform" && set -a && . "$CONF/app.env" && set +a && "$VENV/bin/alembic" current 2>/dev/null | awk '{print $1}' | tail -1)\","
      echo "\"files\":{"; local first=1
      for f in "$work"/*; do case "$(basename "$f")" in err|manifest.json) continue ;; esac; [ -n "$first" ] || echo ","; first=""
        printf '"%s":"%s"' "$(basename "$f")" "$(sha256sum "$f" | cut -d' ' -f1)"; done
      echo "}}"; } > "$work/manifest.json"
    rm -f "$work/err"
    tar -C "$work" -cf - . | openssl enc -aes-256-cbc -pbkdf2 -iter 200000 -salt -pass "file:$BACKUP_KEY" -out "$out.part" 2> "$dir/.err" \
      && mv "$out.part" "$out" && chmod 600 "$out" && (cd "$dir" && sha256sum "$(basename "$out")" > "$(basename "$out").sha256") \
      || { rc=1; msg="encrypting: $(tail -1 "$dir/.err")"; rm -f "$out.part"; }
    rm -f "$dir/.err"
  fi
  if [ "$rc" != 0 ]; then
    backup_status failed "" 0 "" "$msg"; echo "$(date '+%F %T') backup FAILED: $msg" >> "$LOGS/backup.log"
    warn "backup failed: $msg"; return 1
  fi
  # 3. keep BACKUP_KEEP_DAYS days here
  find "$dir" -maxdepth 1 -name 'fastcc-*.tar.gz.enc*' -mtime "+$(( 10#$(bget BACKUP_KEEP_DAYS) - 1 ))" -delete 2>/dev/null || true
  # 4. a copy somewhere else
  local copied="no" to; to="$(bget BACKUP_COPY_TO)"
  if [ -n "$to" ]; then
    if [[ "$to" == /* ]]; then
      { install -d -m 700 "$to" && cp -p "$out" "$out.sha256" "$to/"; } 2> "$dir/.err" && copied="yes" || copied="failed: $(tail -1 "$dir/.err")"
    else
      rsync -a -e "ssh -o BatchMode=yes -o ConnectTimeout=15" "$out" "$out.sha256" "$to/" 2> "$dir/.err" && copied="yes" || copied="failed: $(tail -1 "$dir/.err")"
    fi
    rm -f "$dir/.err"
  fi
  local size; size="$(stat -c %s "$out")"
  backup_status ok "$out" "$size" "$copied" ""
  echo "$(date '+%F %T') backup ok: $(basename "$out") ($((size / 1024)) KB), copy: $copied" >> "$LOGS/backup.log"
  [ -n "$quiet" ] || say "Backup ready: $out ($((size / 1024)) KB). Copy elsewhere: $copied"
  [ -n "$quiet" ] || [ -n "$to" ] || warn "No copy kept off this server: set BACKUP_COPY_TO in $BACKUP_ENV"
  return 0
}

cmd_backups() {
  need_root
  local dir; dir="$(bget BACKUP_DIR)"
  printf "%-48s %10s  %s\n" "Backup" "Size" "Fingerprint"
  local f n=0
  for f in $(ls -1t "$dir"/fastcc-*.tar.gz.enc 2>/dev/null); do
    n=$((n + 1))
    printf "%-48s %8s KB  %s\n" "$(basename "$f")" "$(( $(stat -c %s "$f") / 1024 ))" \
      "$( (cd "$dir" && sha256sum -c --status "$(basename "$f").sha256" 2>/dev/null) && echo "${c_ok}matches${c_off}" || echo "${c_bad}CHANGED or missing${c_off}")"
  done
  [ "$n" -gt 0 ] || echo "(none yet in $dir: sudo fastpay-blue backup)"
  echo "Settings: $BACKUP_ENV    Key: $BACKUP_KEY (keep a copy somewhere else)"
}

cmd_restore() {   # restore <file> [--key <keyfile>] [--yes]
  need_root; [ "$(mode)" != none ] || die "install FastCC first (same mode as the backup: --server for a server backup), then restore"
  local file="" key="$BACKUP_KEY" yes=""
  while [ $# -gt 0 ]; do
    case "$1" in --key) key="${2:-}"; shift ;; --yes) yes=1 ;; -*) die "unknown option $1" ;; *) file="$1" ;; esac; shift
  done
  [ -f "$file" ] || die "usage: sudo fastpay-blue restore <backup file> [--key <key file>] [--yes]"
  [ -f "$key" ] || die "the key file $key isn't here: copy the backup.key kept with your backups and give it with --key"
  if [ -f "$file.sha256" ]; then (cd "$(dirname "$file")" && sha256sum -c --status "$(basename "$file").sha256") || die "the backup's fingerprint doesn't match: the file changed or is damaged"; fi
  local work; work="$(mktemp -d /var/tmp/fastcc-restore.XXXXXX)"; chmod 700 "$work"
  trap "rm -rf '$work'" EXIT
  openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -pass "file:$key" -in "$file" 2>/dev/null | tar -C "$work" -xf - 2>/dev/null \
    || die "can't open the backup: wrong key, or not a FastCC backup"
  [ -f "$work/manifest.json" ] || die "not a FastCC backup (no manifest)"
  local bmode; bmode="$(python3 -c "import json,sys;print(json.load(open(sys.argv[1]))['mode'])" "$work/manifest.json")"
  [ "$bmode" = "$(mode)" ] || die "this is a $bmode backup; this machine is installed as $(mode)"
  ( cd "$work" && python3 - <<'PY'
import json, hashlib
m = json.load(open("manifest.json"))
for name, h in m["files"].items():
    if hashlib.sha256(open(name, "rb").read()).hexdigest() != h:
        raise SystemExit(f"{name} is damaged")
PY
  ) || die "the backup is damaged inside"
  echo "Backup from $(python3 -c "import json,sys;d=json.load(open(sys.argv[1]));print(d['at'], 'host', d['host'], 'FastCC', d['version'], 'schema', d['schema'])" "$work/manifest.json")"
  if [ -z "$yes" ]; then
    read -r -p "This REPLACES FastCC's data and settings on this machine with the backup. Type RESTORE: " a
    [ "$a" = RESTORE ] || { echo "Nothing changed."; return 1; }
  fi
  say "Stopping FastCC"; stop >/dev/null 2>&1 || true
  # safety copy of what is here now, in case this was the wrong file
  tar -C / -czf "$DATA/before-restore-$(date +%Y%m%d-%H%M%S).tar.gz" "${CONF#/}" 2>/dev/null || true
  say "Settings, keys and recordings"
  tar -C / -xzf "$work/files.tar.gz"
  chown -R asterisk:asterisk /etc/asterisk/keys /var/spool/asterisk 2>/dev/null || true
  say "Database"
  if [ "$bmode" = server ]; then
    database_up
    su postgres -c "psql -qc 'drop database if exists cc with (force)'" >/dev/null
    su postgres -c "psql -qc 'create database cc owner cc_app'" >/dev/null
    su postgres -c "pg_restore -d cc --exit-on-error" < "$work/database.dump" || die "database restore failed"
    database          # password from the restored settings, then any newer migrations
  else
    install -m 600 "$work/cc.db" "$DATA/cc.db"
  fi
  say "Restored. Start FastCC: sudo fastpay-blue $( [ "$bmode" = server ] && echo start || echo run )"
}

database_up() {
  if has_systemd; then systemctl enable --now postgresql >/dev/null 2>&1 || true
  else pg_ctlcluster "$(ls /etc/postgresql | sort -V | tail -1)" main start 2>/dev/null || true; fi
  for _ in $(seq 1 20); do su postgres -c "psql -qtAc 'select 1'" >/dev/null 2>&1 && break; sleep 1; done
}

# ------------------------------------------------------------------------------------------------- attack protection (8.8)
#  fail2ban blocks an address for a while after repeated failed SIP sign-ins (Asterisk's security log) or failed FastCC
#  sign-ins (auth.log). Settings: /etc/fastpay-blue/security.env, then: sudo fastpay-blue protect
SECURITY_ENV="$CONF/security.env"

security_template() {
  cat <<'T'
# FastCC attack protection (written by fastpay-blue.sh). Change a value, then run: sudo fastpay-blue protect

# yes: block addresses that keep failing to sign in (SIP phones and carriers, and the FastCC sign-in page)
PROTECT_ENABLED=yes
# Failed attempts allowed within PROTECT_FINDTIME before the address is blocked
PROTECT_MAXRETRY=6
PROTECT_FINDTIME=10m
# How long the block lasts (s, m, h, d), e.g. 1h or 1d
PROTECT_BANTIME=1h
# Never block these (space-separated addresses or ranges: the office network, the carriers' addresses)
PROTECT_IGNOREIP=127.0.0.1/8 ::1
T
}

sget() {
  local v=""
  if [ -f "$SECURITY_ENV" ] && grep -q "^$1=" "$SECURITY_ENV"; then v="$(sed -n "s/^$1=//p" "$SECURITY_ENV" | head -1)"
  else v="$(security_template | sed -n "s/^$1=//p" | head -1)"; fi
  printf '%s' "$v"
}

cmd_protect() {   # write fail2ban's settings from security.env (server installs)
  need_root
  [ "$(mode)" = server ] || { echo "Attack protection is for the server install (a laptop isn't reachable from outside)."; return 0; }
  [ -f "$SECURITY_ENV" ] || ( umask 077; security_template > "$SECURITY_ENV" )
  local v
  v="$(sget PROTECT_ENABLED)"; case "$v" in yes|no) ;; *) die "PROTECT_ENABLED=$v: yes or no" ;; esac
  v="$(sget PROTECT_MAXRETRY)"; [[ "$v" =~ ^[0-9]{1,3}$ ]] && [ "$v" -ge 2 ] || die "PROTECT_MAXRETRY=$v: 2 or more"
  for k in PROTECT_FINDTIME PROTECT_BANTIME; do v="$(sget $k)"; [[ "$v" =~ ^[0-9]{1,6}[smhdw]?$ ]] || die "$k=$v: a time such as 600, 10m, 1h, 1d"; done
  v="$(sget PROTECT_IGNOREIP)"; [[ "$v" =~ ^[0-9A-Fa-f.:/\ ]*$ ]] || die "PROTECT_IGNOREIP=$v: addresses or ranges separated by spaces"
  if [ "$(sget PROTECT_ENABLED)" = no ]; then
    rm -f /etc/fail2ban/jail.d/fastcc.conf
    if command -v fail2ban-client >/dev/null; then fail2ban-client reload >/dev/null 2>&1 || true; fi
    say "Attack protection is off"; return 0
  fi
  command -v fail2ban-client >/dev/null || DEBIAN_FRONTEND=noninteractive apt-get install -y -qq fail2ban > /dev/null 2>&1 \
    || { warn "couldn't install fail2ban (sudo apt install fail2ban)"; return 1; }
  install -d /etc/fail2ban/filter.d /etc/fail2ban/jail.d
  touch "$LOGS/auth.log" /var/log/asterisk/security.log 2>/dev/null || true
  cat > /etc/fail2ban/filter.d/fastcc-signin.conf <<'F'
# FastCC: failed sign-ins on the web page (written by fastpay-blue.sh)
[Definition]
failregex = ^\s*FastCC sign-in failed for \S+ from <HOST>\s*$
ignoreregex =
F
  local common
  common="$(printf 'backend = polling\nignoreip = %s\nmaxretry = %s\nfindtime = %s\nbantime = %s\nbanaction = nftables-multiport' \
    "$(sget PROTECT_IGNOREIP)" "$(sget PROTECT_MAXRETRY)" "$(sget PROTECT_FINDTIME)" "$(sget PROTECT_BANTIME)")"
  # every setting per jail: nothing here changes how other jails on this server (sshd...) behave
  cat > /etc/fail2ban/jail.d/fastcc.conf <<J
# FastCC attack protection (written by fastpay-blue.sh from $SECURITY_ENV)
[fastcc-sip]
enabled = true
filter = asterisk
port = 5060,5061
protocol = all
logpath = /var/log/asterisk/security.log
          /var/log/asterisk/messages.log
$common

[fastcc-signin]
enabled = true
filter = fastcc-signin
port = 80,443
logpath = $LOGS/auth.log
$common
J
  fail2ban-client -t >/dev/null 2>&1 || { fail2ban-client -t; die "fail2ban settings are invalid"; }
  if has_systemd; then systemctl enable fail2ban >/dev/null 2>&1 || true; systemctl restart fail2ban >/dev/null 2>&1 || true
  else fail2ban-client ping >/dev/null 2>&1 && fail2ban-client reload >/dev/null 2>&1 || fail2ban-client start >/dev/null 2>&1 || true; fi
  say "Attack protection on: $(sget PROTECT_MAXRETRY) failures in $(sget PROTECT_FINDTIME) block an address for $(sget PROTECT_BANTIME) (sudo fastpay-blue protect --status)"
}

cmd_protect_status() {
  command -v fail2ban-client >/dev/null || { echo "fail2ban isn't installed (sudo fastpay-blue protect)"; return 0; }
  local j; for j in fastcc-sip fastcc-signin; do echo "== $j"; fail2ban-client status "$j" 2>/dev/null | sed -n 's/^.*\(Currently failed\|Total failed\|Currently banned\|Banned IP list\):/\1:/p' || echo "not running"; done
}

# ------------------------------------------------------------------------------------------------- services
# ------------------------------------------------------------------------------------------------- video and relay (9.0)
#  Video calls and meetings: the LiveKit video server (open source, Apache 2.0) on this machine; browsers reach it through
#  nginx (/rtc) and send media straight to its ports. Relay for networks that block direct media (TURN): coturn, with
#  short-lived credentials FastCC makes from a shared secret (servers only). Settings: /etc/fastpay-blue/media.env
#  (change a value, then: sudo fastpay-blue media). Secrets stay in app.env.
MEDIA_ENV="$CONF/media.env"
LIVEKIT_VERSION=1.9.4
LIVEKIT="$OPT/livekit/livekit-server"
LIVEKIT_SHA_amd64=b52f868fafab7ac7f42ad488ed8d7d5b218a2f90da1442096eff234a0d9ec145
LIVEKIT_SHA_arm64=91ac711830789c0f3f2cbb177695dcae6d5a710a8d6db59c0f4f5cb967f7df17
MEDIA_KEYS="MEET MEET_TCP_PORT MEET_UDP_PORT PUBLIC_IP TURN TURN_PORT TURN_TLS_PORT TURN_RELAY_MIN TURN_RELAY_MAX TURN_CREDENTIAL_HOURS TURN_ALLOW_PRIVATE"

media_template() {
  cat <<'EOF'
# FastCC video calls, meetings and relay (TURN). Change a value, then: sudo fastpay-blue media
# Video server (LiveKit) on this machine: yes | no
MEET=yes
# media ports to open on the firewall (TCP is the fallback when UDP is blocked)
MEET_TCP_PORT=7881
MEET_UDP_PORT=7882
# the address browsers send media to; empty: this machine's address. Behind NAT (most cloud servers): the public address
PUBLIC_IP=
# Relay for networks that block direct audio and video (servers only): yes | no
TURN=yes
TURN_PORT=3478
TURN_TLS_PORT=5349
# relay ports (UDP) to open on the firewall
TURN_RELAY_MIN=49160
TURN_RELAY_MAX=49999
# how long a relay credential stays valid (hours, 1-48)
TURN_CREDENTIAL_HOURS=12
# may the relay reach private addresses (10.x, 172.16-31.x, 192.168.x)? yes for an on-premises network, no on the internet
TURN_ALLOW_PRIVATE=no
EOF
}

mget() { local v; v="$( { [ -f "$MEDIA_ENV" ] && sed -n "s/^$1=//p" "$MEDIA_ENV" | tail -1; } || true)"; [ -n "$v" ] || [ "$1" = PUBLIC_IP ] || v="$(media_template | sed -n "s/^$1=//p")"; echo "$v"; }
envget() { sed -n "s/^$1=//p" "$CONF/app.env" 2>/dev/null | tail -1; }
envset() {   # one value in app.env (kept private), replacing the old one
  local k="$1" v="$2" f="$CONF/app.env"
  if grep -q "^$k=" "$f"; then
    awk -v k="$k" -v v="$v" 'BEGIN{FS=OFS="="} $1==k {print k "=" v; next} {print}' "$f" > "$f.new" && cat "$f.new" > "$f" && rm -f "$f.new"
  else printf '%s=%s\n' "$k" "$v" >> "$f"; fi
}

media_file() {   # the settings file with its defaults; a key added by a later release is appended with its default
  if [ ! -f "$MEDIA_ENV" ]; then media_template > "$MEDIA_ENV"; chmod 600 "$MEDIA_ENV"; return; fi
  local k; for k in $MEDIA_KEYS; do grep -q "^$k=" "$MEDIA_ENV" || media_template | grep -B1 "^$k=" >> "$MEDIA_ENV"; done
}

media_check() {
  local k v
  for k in MEET TURN TURN_ALLOW_PRIVATE; do v="$(mget $k)"; [ "$v" = yes ] || [ "$v" = no ] || { echo "$k must be yes or no (now: $v)"; return 1; }; done
  for k in MEET_TCP_PORT MEET_UDP_PORT TURN_PORT TURN_TLS_PORT TURN_RELAY_MIN TURN_RELAY_MAX; do
    v="$(mget $k)"; [[ "$v" =~ ^[0-9]+$ ]] && [ "$v" -ge 1024 ] && [ "$v" -le 65535 ] || { echo "$k must be a port number 1024-65535 (now: $v)"; return 1; }
    case "$v" in 5060|5061|7880|8000|8080|8081|8088|8090|9001|4573|9093) echo "$k: port $v is used by FastCC itself"; return 1 ;; esac
  done
  [ "$(mget TURN_RELAY_MIN)" -lt "$(mget TURN_RELAY_MAX)" ] || { echo "TURN_RELAY_MIN must be below TURN_RELAY_MAX"; return 1; }
  if [ "$(mget TURN_RELAY_MIN)" -le 20000 ] && [ "$(mget TURN_RELAY_MAX)" -ge 10000 ]; then echo "relay ports overlap the phone system's 10000-20000"; return 1; fi
  v="$(mget TURN_CREDENTIAL_HOURS)"; [[ "$v" =~ ^[0-9]+$ ]] && [ "$v" -ge 1 ] && [ "$v" -le 48 ] || { echo "TURN_CREDENTIAL_HOURS: 1-48"; return 1; }
  v="$(mget PUBLIC_IP)"; [ -z "$v" ] || [[ "$v" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] || { echo "PUBLIC_IP must be an IPv4 address (or empty)"; return 1; }
  return 0
}

lk_install() {   # the video server, from LiveKit's release (checksum pinned); a copy in the package's vendor folder works offline
  if [ -x "$LIVEKIT" ] && "$LIVEKIT" --version 2>/dev/null | grep -q " $LIVEKIT_VERSION$"; then return 0; fi
  local arch sum t f
  case "$(uname -m)" in x86_64) arch=amd64; sum="$LIVEKIT_SHA_amd64" ;; aarch64|arm64) arch=arm64; sum="$LIVEKIT_SHA_arm64" ;;
    *) warn "video server: no build for $(uname -m)"; return 1 ;; esac
  t="$(mktemp -d)"; f="livekit_${LIVEKIT_VERSION}_linux_$arch.tar.gz"
  if [ -f "$PKG/vendor/$f" ]; then cp "$PKG/vendor/$f" "$t/lk.tgz"
  elif ! curl -fsSL --retry 3 -o "$t/lk.tgz" "https://github.com/livekit/livekit/releases/download/v$LIVEKIT_VERSION/$f"; then
    rm -rf "$t"; warn "video server not downloaded (no internet?). Put $f in $PKG/vendor/ and run: sudo fastpay-blue media"; return 1
  fi
  if ! echo "$sum  $t/lk.tgz" | sha256sum -c --quiet - >/dev/null 2>&1; then rm -rf "$t"; warn "video server download didn't match its checksum: not installed"; return 1; fi
  tar -xzf "$t/lk.tgz" -C "$t" livekit-server LICENSE
  install -d "$OPT/livekit"; install -m 755 "$t/livekit-server" "$LIVEKIT"; install -m 644 "$t/LICENSE" "$OPT/livekit/LICENSE"
  rm -rf "$t"
}

media_host() {   # the name browsers use for the relay: the web address (its certificate covers TLS), else this machine's address
  local d; d="$( [ "$(mode)" = server ] && hget DOMAIN || true)"
  if [ -n "$d" ] && [ "$d" != "$PLACEHOLDER_DOMAIN" ]; then echo "$d"; else mget PUBLIC_IP | grep . || local_ip; fi
}

media_setup() {   # write the video server's and the relay's settings from media.env (install, update, "fastpay-blue media")
  media_file
  local err; err="$(media_check)" || { warn "$MEDIA_ENV: $err"; return 1; }
  local key sec tsec ip lip host server=""
  [ "$(mode)" = server ] && server=1
  key="$(envget CC_MEET_API_KEY)"; [ -n "$key" ] || key="FCC$(rand 8)"
  sec="$(envget CC_MEET_API_SECRET)"; [ -n "$sec" ] || sec="$(rand 32)"
  tsec="$(envget CC_TURN_SECRET)"; [ -n "$tsec" ] || tsec="$(rand 32)"
  lip="$(local_ip)"; ip="$(mget PUBLIC_IP)"; ip="${ip:-$lip}"; host="$(media_host)"
  envset CC_MEET_API_KEY "$key"; envset CC_MEET_API_SECRET "$sec"; envset CC_MEET_INTERNAL "http://127.0.0.1:7880"
  grep -q '^CC_MEET_URL=' "$CONF/app.env" || envset CC_MEET_URL ""
  envset CC_TURN_SECRET "$tsec"; envset CC_TURN_HOURS "$(mget TURN_CREDENTIAL_HOURS)"
  local urls="" turn_yaml=""
  if [ -n "$server" ] && [ "$(mget TURN)" = yes ]; then
    urls="turn:$host:$(mget TURN_PORT)?transport=udp,turn:$host:$(mget TURN_PORT)?transport=tcp"
    [ "$host" != "$lip" ] && [ "$host" != "$ip" ] && urls="$urls,turns:$host:$(mget TURN_TLS_PORT)?transport=tcp"
    # the video server hands its own relay credential to browsers (made from the same secret, valid for 10 years)
    local u c; u="$(( $(date +%s) + 315360000 )):livekit"; c="$(printf %s "$u" | openssl dgst -sha1 -hmac "$tsec" -binary | base64)"
    turn_yaml="  turn_servers:
    - host: $host
      port: $(mget TURN_PORT)
      protocol: udp
      username: \"$u\"
      credential: \"$c\""
  fi
  envset CC_TURN_URLS "$urls"
  umask 077
  cat > "$CONF/livekit.yaml" <<EOF
# FastCC video server (written by fastpay-blue.sh from media.env; keys from app.env)
port: 7880
bind_addresses: ["127.0.0.1"]
rtc:
  tcp_port: $(mget MEET_TCP_PORT)
  udp_port: $(mget MEET_UDP_PORT)
  use_external_ip: false
  node_ip: $ip
$turn_yaml
keys:
  $key: $sec
webhook:
  api_key: $key
  urls: ["http://127.0.0.1:8000/api/meetings/events"]
room:
  empty_timeout: 300
  departure_timeout: 60
logging:
  level: info
EOF
  if [ -n "$server" ] && [ "$(mget TURN)" = yes ]; then
    {
      echo "# FastCC relay (coturn), written by fastpay-blue.sh from media.env"
      echo "listening-port=$(mget TURN_PORT)"
      echo "tls-listening-port=$(mget TURN_TLS_PORT)"
      echo "min-port=$(mget TURN_RELAY_MIN)"
      echo "max-port=$(mget TURN_RELAY_MAX)"
      [ "$ip" != "$lip" ] && echo "external-ip=$ip/$lip"
      echo "use-auth-secret"
      echo "static-auth-secret=$tsec"
      echo "realm=$host"
      echo "cert=$CONF/tls/fullchain.pem"
      echo "pkey=$CONF/tls/privkey.pem"
      echo "no-tlsv1"; echo "no-tlsv1_1"; echo "fingerprint"; echo "no-cli"; echo "no-multicast-peers"; echo "no-software-attribute"
      echo "stale-nonce=600"; echo "user-quota=12"; echo "total-quota=1200"
      echo "denied-peer-ip=0.0.0.0-0.255.255.255"; echo "denied-peer-ip=127.0.0.0-127.255.255.255"; echo "denied-peer-ip=169.254.0.0-169.254.255.255"
      echo "denied-peer-ip=100.64.0.0-100.127.255.255"; echo "denied-peer-ip=224.0.0.0-255.255.255.255"; echo "no-loopback-peers"
      if [ "$(mget TURN_ALLOW_PRIVATE)" != yes ]; then
        echo "denied-peer-ip=10.0.0.0-10.255.255.255"; echo "denied-peer-ip=172.16.0.0-172.31.255.255"; echo "denied-peer-ip=192.168.0.0-192.168.255.255"
      fi
      echo "allowed-peer-ip=$lip"     # this machine (phone system and video server) is always reachable through the relay
      [ "$ip" != "$lip" ] && echo "allowed-peer-ip=$ip"
      echo "pidfile=$RUN/turnserver.pid"
      echo "log-file=$LOGS/turn.log"; echo "simple-log"; echo "no-stdout-log"
    } > "$CONF/turnserver.conf"
  fi
  umask 022
  chmod 600 "$CONF/livekit.yaml" "$CONF/app.env"; [ -f "$CONF/turnserver.conf" ] && chmod 600 "$CONF/turnserver.conf"
  if [ "$(mget MEET)" = yes ]; then lk_install || true; fi
  if [ -n "$server" ] && [ "$(mget TURN)" = yes ] && ! command -v turnserver >/dev/null; then
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq coturn >/dev/null 2>&1 || warn "relay (coturn) not installed: sudo apt install coturn, then sudo fastpay-blue media"
  fi
  if has_systemd; then systemctl disable --now coturn >/dev/null 2>&1 || true; fi   # ours runs as fastpay-blue-turn
  return 0
}

media_ports() {
  echo "   Open on the firewall for video meetings: TCP $(mget MEET_TCP_PORT), UDP $(mget MEET_UDP_PORT)"
  if [ "$(mode)" = server ] && [ "$(mget TURN)" = yes ]; then
    echo "   and for the relay: UDP+TCP $(mget TURN_PORT), TCP $(mget TURN_TLS_PORT), UDP $(mget TURN_RELAY_MIN)-$(mget TURN_RELAY_MAX)"
  fi
}

cmd_media() {   # sudo fastpay-blue media [--show]
  need_root; [ "$(mode)" != none ] || die "not installed yet"
  if [ "${1:-}" = --show ]; then
    media_file; local k; for k in $MEDIA_KEYS; do printf "%-24s %s\n" "$k" "$(mget "$k")"; done
    echo "video server: $( [ -x "$LIVEKIT" ] && "$LIVEKIT" --version 2>/dev/null || echo 'not installed')"
    echo "relay: $(command -v turnserver >/dev/null && echo installed || echo 'not installed')"
    media_ports; return 0
  fi
  media_setup || die "settings not applied: fix $MEDIA_ENV"
  if [ "$(mode)" = server ] && has_systemd; then
    systemd_units
    local s
    for s in meet turn; do
      if services | tr ' ' '\n' | grep -qx "$s"; then systemctl enable "fastpay-blue-$s" >/dev/null 2>&1; systemctl restart "fastpay-blue-$s"
      else systemctl disable --now "fastpay-blue-$s" >/dev/null 2>&1 || true; fi
    done
    systemctl restart fastpay-blue-web fastpay-blue-jobs
  else
    local s; for s in meet turn web jobs; do stop_one "$s"; done
    for s in $(services); do start_one "$s"; done
  fi
  say "Video and relay settings applied."
  media_ports
}

envload() { set -a; . "$CONF/app.env"; set +a; }

cmd_of() {   # the command line of one service, run in the foreground
  case "$1" in
    mock)     echo "cd $APP/fastpay-connect-adapter && exec $VENV/bin/uvicorn tools.mock_fastpay:app --host 127.0.0.1 --port 9001" ;;
    adapter)  echo "cd $APP/fastpay-connect-adapter && exec $VENV/bin/uvicorn app.main:app --host 127.0.0.1 --port 8081" ;;
    web)      echo "cd $APP/platform && exec $VENV/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000 --proxy-headers --forwarded-allow-ips 127.0.0.1" ;;
    ivr)      echo "cd $APP/platform && exec $VENV/bin/python -m app.fastagi" ;;
    voice)    echo "cd $APP/platform && exec $VENV/bin/python -m app.voice_agent" ;;
    jobs)     echo "cd $APP/platform && exec $VENV/bin/python -m app.jobs" ;;
    asterisk) echo "mkdir -p /var/run/asterisk && chown asterisk:asterisk /var/run/asterisk && exec /usr/sbin/asterisk -U asterisk -G asterisk -f" ;;
    pbxsync)  echo "sleep 15; while true; do PBX_ENV=$CONF/pbx.env $APP/infra/asterisk/install-asterisk.sh --sync >/dev/null 2>&1 || true; sleep 60; done" ;;
    nginx)    echo "exec nginx -c /etc/nginx/fastpay-blue.conf -g 'daemon off;'" ;;
    meet)     echo "exec $LIVEKIT --config $CONF/livekit.yaml" ;;
    turn)     echo "exec turnserver -c $CONF/turnserver.conf" ;;
    *) die "unknown service $1" ;;
  esac
}

_exec() {   # systemd entry point
  envload
  [ "$1" = asterisk ] && pbx_config
  exec bash -c "$(cmd_of "$1")"
}

pbx_config() {   # write Asterisk's settings from pbx.env (fast; keeps the generated phone system files)
  install -d -m 700 /etc/fastpay-blue
  [ "$CONF/pbx.env" -ef /etc/fastpay-blue/pbx.env ] || cp "$CONF/pbx.env" /etc/fastpay-blue/pbx.env
  PBX_ENV="$CONF/pbx.env" "$APP/infra/asterisk/install-asterisk.sh" --render > "$RUN/render.out" 2>&1 || { cat "$RUN/render.out"; die "pbx.env is incomplete"; }
  local tmp; tmp="$(tail -1 "$RUN/render.out")"
  install -m 0640 -o asterisk -g asterisk "$tmp"/*.conf /etc/asterisk/ && rm -rf "$tmp"
  mkdir -p /etc/asterisk/keys
  if [ ! -f /etc/asterisk/keys/pbx.crt ]; then
    openssl req -x509 -newkey rsa:2048 -nodes -days 365 -subj "/CN=$(hostname)" -keyout /etc/asterisk/keys/pbx.key -out /etc/asterisk/keys/pbx.crt 2>/dev/null
  fi
  [ "$(mode)" = laptop ] && [ -f "$APP/installer/fastpay_test_lines.conf" ] && install -m 0640 -o asterisk -g asterisk "$APP/installer/fastpay_test_lines.conf" /etc/asterisk/
  chown -R asterisk:asterisk /etc/asterisk; chmod 600 /etc/asterisk/keys/*
  mkdir -p /var/run/asterisk /var/log/asterisk /var/spool/asterisk/monitor
  chown -R asterisk:asterisk /var/run/asterisk /var/log/asterisk /var/spool/asterisk /var/lib/asterisk 2>/dev/null || true
}

alive() { [ -f "$RUN/$1.pid" ] && kill -0 "$(cat "$RUN/$1.pid")" 2>/dev/null; }

start_one() {
  local s="$1"
  alive "$s" && return 0
  ( envload; setsid bash -c "$(cmd_of "$s")" >> "$LOGS/$s.log" 2>&1 < /dev/null & echo $! > "$RUN/$s.pid" )
}

stop_one() {
  local s="$1" pid
  [ -f "$RUN/$s.pid" ] || return 0
  pid="$(cat "$RUN/$s.pid")"
  if kill -0 "$pid" 2>/dev/null; then
    kill -TERM -- "-$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null || true
    for _ in 1 2 3 4 5 6 7 8 9 10; do kill -0 "$pid" 2>/dev/null || break; sleep 0.5; done
    kill -KILL -- "-$pid" 2>/dev/null || true
  fi
  rm -f "$RUN/$s.pid"
}

start() {
  need_root; [ "$(mode)" != none ] || die "not installed yet: sudo $0 install"
  mkdir -p "$RUN" "$LOGS"
  envload
  # an Asterisk started some other way (Ubuntu's own service, an earlier run) is replaced by ours
  if pidof asterisk >/dev/null && ! alive asterisk && ! { has_systemd && systemctl is-active -q fastpay-blue-asterisk; }; then
    has_systemd && systemctl stop asterisk >/dev/null 2>&1 || true
    /usr/sbin/asterisk -rx "core stop now" >/dev/null 2>&1 || true
    for _ in $(seq 1 10); do pidof asterisk >/dev/null || break; sleep 1; done
  fi
  if [ "$(mode)" = server ] && has_systemd; then
    pbx_config
    local s; for s in $(services) nginx; do systemctl enable --now "fastpay-blue-$s" >/dev/null 2>&1; done
  else
    if [ "$(mode)" = server ]; then pg_ctlcluster "$(ls /etc/postgresql | sort -V | tail -1)" main start 2>/dev/null || true; fi
    pbx_config
    local s; for s in $(services); do start_one "$s"; done
    if ! alive nginx; then start_one nginx; fi
  fi
  wait_ready
}

stop() {
  need_root
  if [ "$(mode)" = server ] && has_systemd; then
    local s; for s in $(services) nginx; do systemctl stop "fastpay-blue-$s" >/dev/null 2>&1 || true; done
  else
    local s; for s in nginx $(services); do stop_one "$s"; done
  fi
  # anything of ours still running (e.g. started before a crash or a container pause) would keep serving old code
  pkill -f "$VENV/bin/uvicorn" 2>/dev/null || true; pkill -f "$VENV/bin/python -m app\.(fastagi|voice_agent|jobs)" 2>/dev/null || true
  say "Stopped."
}

wait_ready() {
  local url; [ "$(mode)" = server ] && url="https://127.0.0.1/healthz" || url="http://127.0.0.1:8080/healthz"
  printf "     starting"
  for _ in $(seq 1 60); do
    if curl -ksf -o /dev/null "$url" -H "Host: localhost" && /usr/sbin/asterisk -rx "core show uptime" >/dev/null 2>&1; then
      echo; say "Ready."
      # apply the phone system now instead of waiting for the first minute
      PBX_ENV="$CONF/pbx.env" FORCE=1 "$APP/infra/asterisk/install-asterisk.sh" --sync > "$LOGS/pbxsync-first.log" 2>&1 \
        && echo "     phone system applied" || warn "phone system not applied yet (see $LOGS/pbxsync-first.log); it retries every minute"
      return 0
    fi
    printf "."; sleep 2
  done
  echo; warn "not ready after 2 minutes: sudo fastpay-blue status, sudo fastpay-blue logs"
  return 1
}

status() {
  local s state
  printf "%-10s %s\n" "Service" "State"
  for s in $(services) nginx; do
    if [ "$(mode)" = server ] && has_systemd; then state="$(systemctl is-active "fastpay-blue-$s" 2>/dev/null || true)"
    else alive "$s" && state=running || state=stopped; fi
    printf "%-10s %s\n" "$s" "$( [ "$state" = running ] || [ "$state" = active ] && echo "${c_ok}$state${c_off}" || echo "${c_bad}$state${c_off}")"
  done
  /usr/sbin/asterisk -rx "pjsip show contacts" 2>/dev/null | grep -c "Contact:" | xargs -I{} echo "phones signed in: {}" || true
  if [ "$(mode)" = server ]; then echo "HTTPS certificate: $(cert_line)"; if [ "$(hget DOMAIN)" = "$PLACEHOLDER_DOMAIN" ]; then echo "(placeholder web address: sudo fastpay-blue https --show)"; fi; fi
}

run() {   # foreground: start, watch and restart anything that stops (self-healing), stop everything on exit
  need_root; [ "$(mode)" != none ] || die "not installed yet: sudo $0 install"
  trap 'echo; say "Stopping FastCC..."; stop; exit 0' INT TERM HUP
  start || true
  echo
  echo "   FastCC is running: open http://localhost:8080"
  echo "   Demo sign-ins: agent, supervisor, manager, compliance, admin   Password: $(sed -n 's/^CC_DEMO_PASSWORD=//p' "$CONF/app.env")"
  echo "   Test a customer call: from any staff phone in the browser, dial 7000."
  echo "   Keep this window open. Ctrl+C (or closing the window) stops everything."
  echo
  while true; do
    sleep 10
    local s
    for s in $(services) nginx; do
      if ! alive "$s"; then warn "$(date +%T) $s stopped: restarting it"; start_one "$s"; fi
    done
  done
}

logs() {
  local s="${1:-}"
  if [ -n "$s" ]; then tail -n 80 -f "$LOGS/$s.log"; else tail -n 20 "$LOGS"/*.log; fi
}

admin() {
  need_root; [ $# -ge 2 ] || die 'usage: sudo fastpay-blue admin <username> "<Full name>"'
  envload
  cd "$APP/platform" && "$VENV/bin/python" -m app.manage create-user "$1" admin "${*:2}"
}

update() {
  need_root
  local m; m="$(mode)"; [ "$m" != none ] || die "not installed yet"
  stop || true
  rsync -a --delete --exclude .git --exclude '__pycache__' --exclude '*.db' --exclude '.pytest_cache' --exclude 'platform/storage' "$PKG/" "$APP/"
  "$VENV/bin/pip" install -q -r "$APP/platform/requirements.txt" -r "$APP/fastpay-connect-adapter/requirements.txt"
  if ! grep -q '^CC_INTEGRATIONS_DIR=' "$CONF/app.env" 2>/dev/null; then   # 8.5: System settings > Integrations
    printf '# 8.5: System settings > Integrations keeps its keys sealed in the database; the adapter reads Fastpay Connect from here\nCC_INTEGRATIONS_DIR=%s\nFASTPAY_CONFIG_FILE=%s\n' \
      "$DATA/integrations" "$DATA/integrations/fastpay-connect.json" >> "$CONF/app.env"
  fi
  install -d -m 700 "$DATA/integrations"
  if ! grep -q '^CC_AMI_PASSWORD=' "$CONF/app.env" 2>/dev/null; then   # 8.4.6: moving calls (Workspace) uses the AMI
    local ami; ami="$(rand 18)"
    printf 'CC_AMI_HOST=127.0.0.1\nCC_AMI_PASSWORD=%s\n' "$ami" >> "$CONF/app.env"
    grep -q '^CC_AMI_PASSWORD=' "$CONF/pbx.env" 2>/dev/null || printf 'CC_AMI_PASSWORD=%s\n' "$ami" >> "$CONF/pbx.env"
  fi
  command -v ffmpeg >/dev/null || DEBIAN_FRONTEND=noninteractive apt-get install -y -qq ffmpeg >/dev/null 2>&1 \
    || say "Couldn't install ffmpeg: voice messages in the Inbox need it (sudo apt install ffmpeg)"
  # 8.4.7: own prompts and hold music instead of Asterisk's CC BY-SA sounds; then the licensing check
  command -v espeak-ng >/dev/null || DEBIAN_FRONTEND=noninteractive apt-get install -y -qq espeak-ng >/dev/null 2>&1 || true
  if [ -x /usr/sbin/asterisk ] || [ -x /usr/local/sbin/asterisk ]; then
    PBX_ENV="$CONF/pbx.env" "$APP/infra/asterisk/install-asterisk.sh" --prompts > "$LOGS/prompts.log" 2>&1 || say "Prompts not made (log: $LOGS/prompts.log)"
    "$APP/infra/asterisk/license-check.sh" > "$LOGS/license-check.log" 2>&1 || say "Licensing check found something to fix: $LOGS/license-check.log"
  fi
  [ "$m" = server ] && database
  # web rules (nginx) can change between releases: write them again, keeping the domain and certificate
  backup_setup
  [ "$m" = server ] && { cmd_protect || true; }
  media_setup || warn "video meetings: fix $MEDIA_ENV, then: sudo fastpay-blue media"
  if [ "$m" = server ] && has_systemd; then systemd_units; fi
  if [ "$m" = server ]; then
    https_file
    if ! grep -q '^CC_PUBLIC_URL=' "$CONF/app.env"; then   # 9.1: survey links
      if [ "$(hget DOMAIN)" != "$PLACEHOLDER_DOMAIN" ]; then envset CC_PUBLIC_URL "https://$(hget DOMAIN)"; else envset CC_PUBLIC_URL ""; fi
    fi
    web server "$(hget DOMAIN)"
    if [ "$(hget CERT_SOURCE)" = letsencrypt ] && [ -d "$LE_LIVE" ]; then le_hooks; fi
  else web "" ""; fi
  if [ "$m" = server ]; then say "Updated. Start again: sudo fastpay-blue start"; else say "Updated. Start again: sudo fastpay-blue run"; fi
}

uninstall() {
  need_root
  read -r -p "Remove FastCC, its settings and its data from this machine? Type YES: " a
  [ "$a" = YES ] || { echo "Nothing removed."; return; }
  stop || true
  rm -f /etc/systemd/system/fastpay-blue-*.service /usr/local/bin/fastpay-blue /etc/nginx/fastpay-blue.conf \
        /etc/letsencrypt/renewal-hooks/deploy/fastcc /etc/cron.d/fastcc-certs /etc/cron.d/fastcc-backup /etc/fail2ban/jail.d/fastcc.conf \
        /etc/fail2ban/filter.d/fastcc-signin.conf
  has_systemd && systemctl daemon-reload || true
  rm -rf "$OPT" "$CONF" "$DATA" "$LOGS" "$RUN"
  say "Removed. (Asterisk itself, PostgreSQL and nginx stay installed.)"
  echo "   Backups stay in $(bget BACKUP_DIR 2>/dev/null || echo /var/backups/fastcc) (delete them yourself when no longer needed)."
  if [ -d "$LE_LIVE" ]; then echo "   The Let's Encrypt certificate stays in /etc/letsencrypt (delete that folder to remove it)"; fi
}

case "${1:-}" in
  install) shift; cmd_install "$@" ;;
  run) run ;;
  start) start ;;
  stop) stop ;;
  restart) stop; start ;;
  status) status ;;
  logs) shift; logs "${1:-}" ;;
  admin) shift; admin "$@" ;;
  update) update ;;
  backup) shift; cmd_backup "$@" ;;
  backups) cmd_backups ;;
  restore) shift; cmd_restore "$@" ;;
  protect) shift; if [ "${1:-}" = --status ]; then cmd_protect_status; else cmd_protect; fi ;;
  https) shift; https_cmd "$@" ;;
  certs) shift; certs "${1:-}" ;;
  media) shift; cmd_media "${1:-}" ;;
  uninstall) uninstall ;;
  _exec) shift; _exec "$1" ;;
  *) sed -n '2,25p' "$0" | sed 's/^# \{0,1\}//' ; exit 1 ;;
esac
