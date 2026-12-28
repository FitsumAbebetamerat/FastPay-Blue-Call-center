#!/usr/bin/env bash
# =====================================================================================================================
#  Fast Blue CC contact center: install and run everything on one Ubuntu machine (22.04 or 24.04).
#  Installs whatever is missing (Python packages, nginx, PostgreSQL on servers, Asterisk 24 from the bundled source),
#  writes all settings with fresh secrets, and runs every service with automatic restart.
#
#  Laptop / WSL (demo data, phones in the browser, http://localhost:8080):
#     sudo ./fastpay-blue.sh install
#     sudo ./fastpay-blue.sh run              start everything; Ctrl+C or closing the window stops it
#
#  Server for UAT or production (PostgreSQL, HTTPS, no demo data):
#     sudo ./fastpay-blue.sh install --server --domain cc.fastpay.example [--cert fullchain.pem --key privkey.pem]
#     sudo ./fastpay-blue.sh start            (systemd starts it again after a reboot)
#     sudo ./fastpay-blue.sh admin <username> "<Full name>"     first administrator (asks for the password)
#
#  Any time:  status | stop | restart | logs [service] | update | uninstall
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
SERVICES_LAPTOP="mock adapter web ivr voice jobs asterisk pbxsync"
SERVICES_SERVER="adapter web ivr voice jobs asterisk pbxsync"

c_ok=$'\e[32m'; c_warn=$'\e[33m'; c_bad=$'\e[31m'; c_off=$'\e[0m'
say()  { echo "${c_ok}==>${c_off} $*"; }
warn() { echo "${c_warn}!!${c_off} $*"; }
die()  { echo "${c_bad}ERROR:${c_off} $*" >&2; exit 1; }
need_root() { [ "$(id -u)" = 0 ] || die "run with sudo"; }
has_systemd() { [ -d /run/systemd/system ]; }
mode() { cat "$CONF/mode" 2>/dev/null || echo none; }
services() { [ "$(mode)" = server ] && echo "$SERVICES_SERVER" || echo "$SERVICES_LAPTOP"; }
rand() { openssl rand -hex "${1:-24}"; }

# ------------------------------------------------------------------------------------------------- install
cmd_install() {
  need_root
  local server="" domain="" cert="" key=""
  while [ $# -gt 0 ]; do
    case "$1" in
      --server) server=1 ;;
      --domain) domain="${2:-}"; shift ;;
      --cert) cert="${2:-}"; shift ;;
      --key) key="${2:-}"; shift ;;
      *) die "unknown option $1" ;;
    esac; shift
  done
  if [ -n "$server" ]; then [[ "$domain" =~ ^[A-Za-z0-9.-]+\.[A-Za-z]{2,}$ ]] || die "a server needs --domain, e.g. --domain cc.fastpay.example"; fi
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

  say "6/8  Fast Blue CC phone server: Asterisk 24 LTS"
  if /usr/sbin/asterisk -V 2>/dev/null | grep -q "Asterisk 24.0.0"; then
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
  web "$server" "$domain" "$cert" "$key"

  say "8/8  Services"
  if [ -n "$server" ] && has_systemd; then systemd_units; fi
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
  # Fast Blue CC on this machine reaches the platform through nginx's internal port (loopback only)
  if [ -n "$server" ]; then url="http://127.0.0.1:8090"; else url="http://127.0.0.1:8080"; fi
  umask 077
  cat > "$env" <<EOF
# Fast Blue CC platform settings (written by fastpay-blue.sh; secrets kept on re-install). Edit, then: sudo fastpay-blue restart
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
CC_PHONE_SERVER=${domain:-$ip}
CC_PHONE_STUN=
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
# Fast Blue CC (Asterisk) settings for this machine (written by fastpay-blue.sh)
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

web() {
  local server="$1" domain="$2" cert="$3" key="$4" conf=/etc/nginx/fastpay-blue.conf
  if [ -n "$server" ]; then
    mkdir -p "$CONF/tls"
    if [ -n "$cert" ] && [ -n "$key" ]; then install -m 600 "$cert" "$CONF/tls/fullchain.pem"; install -m 600 "$key" "$CONF/tls/privkey.pem"
    elif [ ! -f "$CONF/tls/fullchain.pem" ]; then
      warn "no certificate given: making a temporary self-signed one (browsers will warn; replace it with --cert/--key)"
      openssl req -x509 -newkey rsa:2048 -nodes -days 90 -subj "/CN=$domain" -addext "subjectAltName=DNS:$domain" \
        -keyout "$CONF/tls/privkey.pem" -out "$CONF/tls/fullchain.pem" 2>/dev/null
      chmod 600 "$CONF/tls/"*
    fi
  fi
  {
    echo "# Fast Blue CC (written by fastpay-blue.sh)"
    echo "worker_processes auto; pid $RUN/nginx.pid; error_log $LOGS/nginx-error.log;"
    echo "events { worker_connections 1024; }"
    echo "http {"
    echo "  include /etc/nginx/mime.types; access_log $LOGS/nginx-access.log; server_tokens off; client_max_body_size 20m;"
    echo "  upstream platform { server 127.0.0.1:8000; keepalive 16; }"
    echo "  upstream fastpay_blue { server 127.0.0.1:8088; }"
    echo "  limit_req_zone \$binary_remote_addr zone=login:10m rate=10r/m;"
    if [ -n "$server" ]; then
      echo "  server { listen 80; server_name $domain; return 301 https://\$host\$request_uri; }"
      echo "  server {"
      echo "    listen 443 ssl http2; server_name $domain;   # this form works on Ubuntu 22.04 and 24.04 nginx"
      echo "    ssl_certificate $CONF/tls/fullchain.pem; ssl_certificate_key $CONF/tls/privkey.pem; ssl_protocols TLSv1.2 TLSv1.3;"
      echo "    add_header Strict-Transport-Security \"max-age=31536000\" always;"
    else
      echo "  server {"
      echo "    listen 8080;   # http://localhost:8080 (the browser allows the microphone on localhost)"
    fi
    locations
    echo "  }"
    if [ -n "$server" ]; then
      echo "  server {"
      echo "    listen 127.0.0.1:8090;   # internal: Fast Blue CC on this machine fetches its settings here"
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
    # only Fast Blue CC (on this machine) may use the phone-system paths
    location ~ ^/api/(telephony/(route|calls|phones|pbx-config|pbx-status)|ivr/(start|[^/]+/(input|hangup)))$ { allow 127.0.0.1; deny all; proxy_pass http://platform; }
    location ~ ^/(login|forgot|reset)$ { limit_req zone=login burst=5 nodelay; proxy_pass http://platform; }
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
  for s in $SERVICES_SERVER nginx; do
    cat > "/etc/systemd/system/fastpay-blue-$s.service" <<EOF
[Unit]
Description=Fast Blue CC: $s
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

# ------------------------------------------------------------------------------------------------- services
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
}

run() {   # foreground: start, watch and restart anything that stops (self-healing), stop everything on exit
  need_root; [ "$(mode)" != none ] || die "not installed yet: sudo $0 install"
  trap 'echo; say "Stopping Fast Blue CC..."; stop; exit 0' INT TERM HUP
  start || true
  echo
  echo "   Fast Blue CC is running: open http://localhost:8080"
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
  local dom=""; [ "$m" = server ] && dom="$(sed -n 's/^[[:space:]]*server_name[[:space:]]\+\([^; ]*\).*/\1/p' /etc/nginx/fastpay-blue.conf 2>/dev/null | grep -v '^_$' | head -1)"
  if [ "$m" = server ]; then web server "$dom" "" ""; else web "" "" "" ""; fi
  say "Updated. Start again: sudo fastpay-blue ${m/laptop/run}"
  [ "$m" = server ] && echo "        (sudo fastpay-blue start)"
}

uninstall() {
  need_root
  read -r -p "Remove Fast Blue CC, its settings and its data from this machine? Type YES: " a
  [ "$a" = YES ] || { echo "Nothing removed."; return; }
  stop || true
  rm -f /etc/systemd/system/fastpay-blue-*.service /usr/local/bin/fastpay-blue /etc/nginx/fastpay-blue.conf
  has_systemd && systemctl daemon-reload || true
  rm -rf "$OPT" "$CONF" "$DATA" "$LOGS" "$RUN"
  say "Removed. (Asterisk itself, PostgreSQL and nginx stay installed.)"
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
  uninstall) uninstall ;;
  _exec) shift; _exec "$1" ;;
  *) sed -n '2,19p' "$0" | sed 's/^# \{0,1\}//' ; exit 1 ;;
esac
