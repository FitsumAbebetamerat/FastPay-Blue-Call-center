#!/usr/bin/env bash
# FastCC: build, install and configure Asterisk 24 LTS for the FastPay contact center.
#
#   sudo ./install-asterisk.sh --build                 compile and install Asterisk 24.0.0 from the bundled source (about 20-40 min)
#   sudo ./install-asterisk.sh --config                write /etc/asterisk from this folder + /etc/fastpay-blue/pbx.env, then reload
#   sudo ./install-asterisk.sh --agents agents.csv     write staff phones, queue members and mailboxes from a CSV
#   sudo ./install-asterisk.sh --sync                  apply the platform's phone system settings (cron runs this every minute)
#   sudo ./install-asterisk.sh --check                 show what is running: version, carriers, phones, queues
#   sudo ./install-asterisk.sh --all agents.csv        all of the above, in order
#
# Tested on Ubuntu 24.04 (build, config, agents, check). Debian 12/13 should work the same way. Run as root.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VERSION="24.0.0"
SRC_TGZ="$HERE/source/asterisk-$VERSION.tar.gz"
EXTERNALS="$HERE/source/third-party"
ENV_FILE="${PBX_ENV:-/etc/fastpay-blue/pbx.env}"
ETC=/etc/asterisk

die() { echo "ERROR: $*" >&2; exit 1; }
say() { echo "==> $*"; }
need_root() { [ "$(id -u)" = 0 ] || die "run as root (sudo)"; }
running() { pidof asterisk >/dev/null 2>&1; }
start_asterisk() {
  if command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then systemctl start asterisk
  else /usr/sbin/asterisk -U asterisk -G asterisk; fi   # containers without systemd
}

verify_source() {
  [ -f "$SRC_TGZ" ] || die "missing $SRC_TGZ"
  (cd "$HERE/source" && sha256sum -c --quiet SHA256SUMS) || die "source checksum mismatch: the bundled files were changed"
}

build() {
  need_root; verify_source
  say "Installing build tools and libraries"
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq
  apt-get install -y -qq build-essential pkg-config autoconf libedit-dev uuid-dev libxml2-dev libsqlite3-dev libssl-dev \
    libcurl4-openssl-dev libsrtp2-dev libspeexdsp-dev libogg-dev libvorbis-dev libxslt1-dev bzip2 patch xmlstarlet sox espeak-ng
  local work; work="$(mktemp -d)"
  tar -xzf "$SRC_TGZ" -C "$work"
  cd "$work/asterisk-$VERSION"
  say "Configuring (bundled pjproject $(grep PJPROJECT_VERSION third-party/versions.mak | cut -d= -f2), jansson, libjwt; no downloads needed)"
  ./configure --with-pjproject-bundled --with-jansson-bundled --with-externals-cache="$EXTERNALS" \
      --prefix=/usr --sysconfdir=/etc --localstatedir=/var > "$work/configure.log" 2>&1 || { tail -30 "$work/configure.log"; die "configure failed"; }
  make menuselect.makeopts > /dev/null
  # Sounds come from the distribution or asterisk.org below, not from the build
  menuselect/menuselect --disable-category MENUSELECT_CORE_SOUNDS --disable-category MENUSELECT_MOH --disable-category MENUSELECT_EXTRA_SOUNDS \
      --disable CORE-SOUNDS-EN-GSM --disable MOH-OPSOUND-WAV --disable EXTRA-SOUNDS-EN-GSM \
      --enable app_queue --enable app_mixmonitor --enable app_chanspy --enable app_confbridge --enable app_voicemail \
      --enable app_audiosocket --enable res_audiosocket --enable chan_audiosocket --enable res_ari --enable res_agi \
      --enable res_pjsip --enable res_srtp --enable codec_g722 --enable res_geolocation --enable res_pjsip_geolocation menuselect.makeopts > /dev/null
  say "Compiling with $(nproc) cores"
  make -j"$(nproc)" > "$work/make.log" 2>&1 || { tail -40 "$work/make.log"; die "build failed (log: $work/make.log)"; }
  make install > "$work/install.log" 2>&1 || { tail -40 "$work/install.log"; die "install failed"; }
  ldconfig
  getent group asterisk >/dev/null || groupadd --system asterisk
  id asterisk >/dev/null 2>&1 || useradd --system --gid asterisk --home-dir /var/lib/asterisk --shell /usr/sbin/nologin asterisk
  install -m 0644 contrib/systemd/asterisk.service /etc/systemd/system/asterisk.service
  sounds
  mkdir -p /var/spool/asterisk/monitor /var/lib/asterisk/moh/fastpay /var/lib/asterisk/sounds/fastpay "$ETC/keys"
  mkdir -p /var/run/asterisk /var/log/asterisk /var/cache/asterisk
  chown -R asterisk:asterisk /var/lib/asterisk /var/spool/asterisk /var/log/asterisk /var/cache/asterisk /var/run/asterisk "$ETC" 2>/dev/null || true
  if [ -d /run/systemd/system ]; then systemctl daemon-reload; systemctl enable asterisk >/dev/null; fi
  bash "$HERE/license-check.sh" || die "licensing check failed (see above): a licensed or closed-source codec or third-party sound is installed"
  say "Built and installed: $(/usr/sbin/asterisk -V). Next: --config"
  rm -rf "$work"
}

sounds() {
  # 8.4.7: no third-party prompts or hold music. Asterisk's English prompts (CC BY-SA 3.0) and the opsound hold music are
  # removed if an older version installed them, and every sound is made from FastCC's own text (make-prompts.sh).
  apt-get remove -y -qq asterisk-core-sounds-en-wav asterisk-core-sounds-en asterisk-moh-opsound-wav >/dev/null 2>&1 || true
  [ -L /var/lib/asterisk/sounds/en ] && rm -f /var/lib/asterisk/sounds/en
  if ls /var/lib/asterisk/sounds/en/.asterisk-core-sounds-* /var/lib/asterisk/sounds/en/LICENSE-asterisk-core-en-* >/dev/null 2>&1; then
    rm -rf /var/lib/asterisk/sounds/en                       # the whole folder came from the Asterisk sound package
  fi
  rm -f /var/lib/asterisk/moh/macroform-*.wav /var/lib/asterisk/moh/manolo_camp-*.wav /var/lib/asterisk/moh/reno_project-*.wav \
        /var/lib/asterisk/sounds/en/CHANGES-asterisk-core-en-* /var/lib/asterisk/sounds/en/LICENSE-asterisk-core-en-* 2>/dev/null || true
  command -v espeak-ng >/dev/null || apt-get install -y -qq espeak-ng sox >/dev/null
  CC_PLATFORM_URL="$(env_get CC_PLATFORM_URL 2>/dev/null || true)" CC_TELEPHONY_TOKEN="$(env_get CC_TELEPHONY_TOKEN 2>/dev/null || true)" \
    bash "$HERE/make-prompts.sh"
  say "Prompts and hold music made from FastCC's own text (no third-party recordings)"
}

render() {
  # Copy every .conf from this folder to $ETC, filling @@KEY@@ from pbx.env. Refuses to leave any value unfilled.
  [ -f "$ENV_FILE" ] || die "missing $ENV_FILE (copy pbx.env.example there, chmod 600, fill it in)"
  [ "$(stat -c %a "$ENV_FILE")" = 600 ] || die "$ENV_FILE must be chmod 600 (it holds passwords)"
  local tmp; tmp="$(mktemp -d)"
  cp "$HERE"/*.conf "$tmp"/
  local key val
  while IFS='=' read -r key val; do
    [[ "$key" =~ ^[A-Z0-9_]+$ ]] || continue
    val="$(printf '%s' "$val" | sed -E 's/[[:space:]]+#.*$//; s/^[[:space:]]+//; s/[[:space:]]+$//')"   # drop "  # comment"
    val="${val%\"}"; val="${val#\"}"
    grep -q "@@${key}@@" "$tmp"/*.conf || continue                                        # not used by these files (e.g. old CARRIER* lines)
    [[ "$val" == *CHANGE-ME* ]] && die "$key in $ENV_FILE still says CHANGE-ME"
    [[ "$val" =~ [\|\&\\] ]] && die "$key contains | & or \\ which this script cannot write safely; choose another value"
    sed -i "s|@@${key}@@|${val}|g" "$tmp"/*.conf
  done < "$ENV_FILE"
  if grep -l '@@[A-Z0-9_]*@@' "$tmp"/*.conf >/dev/null 2>&1; then
    grep -o '@@[A-Z0-9_]*@@' "$tmp"/*.conf | sort -u
    die "the values above are missing from $ENV_FILE"
  fi
  echo "$tmp"
}

config() {
  need_root
  local tmp; tmp="$(render)"
  mkdir -p "$ETC/keys"
  if [ ! -f "$ETC/keys/pbx.crt" ]; then
    # Replace with a certificate from a public CA for your PBX host name: carriers check it.
    say "No TLS certificate yet: creating a temporary self-signed one in $ETC/keys"
    openssl req -x509 -newkey rsa:2048 -nodes -days 90 -subj "/CN=$(hostname -f)" \
      -keyout "$ETC/keys/pbx.key" -out "$ETC/keys/pbx.crt" 2>/dev/null
  fi
  [ -d "$ETC" ] && cp -a "$ETC" "/var/backups/asterisk-etc-$(date +%Y%m%d%H%M%S)" 2>/dev/null || true
  install -m 0640 -o asterisk -g asterisk "$tmp"/*.conf "$ETC"/
  chown -R asterisk:asterisk "$ETC"; chmod 0600 "$ETC/keys/"*
  rm -rf "$tmp"
  if [ -n "$(env_get CC_PLATFORM_URL)" ]; then install_cron; say "Phone system settings from the platform: applied every minute"; fi
  if running; then
    asterisk -rx "core reload" >/dev/null; say "Configuration loaded (core reload)"
  else
    start_asterisk; say "Asterisk started"
  fi
}

env_get() {  # value of KEY from pbx.env (without the "# comment")
  sed -n "s/^$1=//p" "$ENV_FILE" 2>/dev/null | head -1 | sed -E 's/[[:space:]]+#.*$//; s/^[[:space:]]+//; s/[[:space:]]+$//; s/^"//; s/"$//'
}

derived_password() {  # same formula as the platform (app/phone.py: sip_password)
  printf 'fastpay-phone:%s' "$1" | openssl dgst -sha256 -hmac "$2" -binary | base64 | tr -dc 'A-Za-z0-9' | head -c 24
}

agents() {
  # CSV columns: extension,name,role,queues,password,phone
  #   role: agent | supervisor   queues: separated by ; e.g. CS-English;CS-Amharic
  #   password: empty = derived from PHONE_SECRET (what the platform's phones use) or, without it, a new random one
  #   phone: browser (phone in the agent page) | desk (desk phone or softphone app); default desk
  need_root
  local csv="${1:-}" quiet="${2:-}"; [ -f "$csv" ] || die "give the staff list: --agents agents.csv"
  local secret; secret="$(env_get PHONE_SECRET)"
  local p="$ETC/pjsip_agents.conf" q="$ETC/queues_members.conf" v="$ETC/voicemail_agents.conf"
  : > "$p.new"; : > "$q.new"; : > "$v.new"
  declare -A members=()
  local ext name role queues pw ptype line=0 count=0
  [ -n "$quiet" ] || echo "Phone sign-ins (give each person theirs privately; they are not shown again):"
  while IFS=',' read -r ext name role queues pw ptype; do
    line=$((line+1)); ext="${ext//[[:space:]]/}"; ptype="${ptype//[[:space:]]/}"; ptype="${ptype:-desk}"
    [ "$line" = 1 ] && [[ "$ext" == extension* ]] && continue
    [ -z "$ext" ] && continue
    [[ "$ext" =~ ^1[0-9]{3}$ ]] || die "line $line: extension must be 1000-1999 (got '$ext')"
    [[ "$name" =~ ^[A-Za-z0-9\ .\'-]{1,40}$ ]] || die "line $line: name may only use letters, digits, spaces and . ' -"
    role="${role//[[:space:]]/}"; [[ "$role" =~ ^(agent|supervisor)$ ]] || die "line $line: role must be agent or supervisor"
    [[ "$ptype" =~ ^(browser|desk)$ ]] || die "line $line: phone must be browser or desk"
    if [ -z "${pw// /}" ]; then
      if [ -n "$secret" ] && [[ "$secret" != *CHANGE-ME* ]]; then pw="$(derived_password "$ext" "$secret")"
      else pw="$(openssl rand -base64 18 | tr -dc 'A-Za-z0-9' | head -c 20)"; fi
    fi
    [[ "$pw" =~ ^[A-Za-z0-9]{16,}$ ]] || die "line $line: password must be 16+ letters and digits"
    local tpl
    case "$ptype/$role" in
      browser/agent) tpl=browser-template ;;
      browser/supervisor) tpl=browser-supervisor-template ;;
      desk/supervisor) tpl=supervisor-template ;;
      *) tpl=agent-template ;;
    esac
    {
      echo "[$ext]($tpl)"; echo "auth = $ext"; echo "aors = $ext"; echo "callerid = \"$name\" <$ext>"; echo "mailboxes = $ext@fastpay"
      echo "[$ext](agent-auth-template)"; echo "username = $ext"; echo "password = $pw"
      echo "[$ext](agent-aor-template)"; echo
    } >> "$p.new"
    # keep an existing voicemail PIN; new mailboxes get a random one
    local pin=""; [ -f "$v" ] && pin="$(sed -n "s/^$ext => \([0-9]*\),.*/\1/p" "$v" | head -1)"
    echo "$ext => ${pin:-$(shuf -i 1000-9999 -n1)},$name" >> "$v.new"
    local qn
    for qn in ${queues//;/ }; do
      [[ "$qn" =~ ^[A-Za-z-]+$ ]] || die "line $line: bad queue name '$qn'"
      grep -q "^\[$qn\]" "$HERE/queues.conf" || die "line $line: no queue called $qn in queues.conf"
      members[$qn]+="member => PJSIP/$ext,0,$name,PJSIP/$ext"$'\n'
    done
    [ -n "$quiet" ] || printf '  %-6s %-28s %-8s %s\n' "$ext" "$name" "$ptype" "$pw"
    count=$((count+1))
  done < "$csv"
  for qn in "${!members[@]}"; do printf '[%s](+)\n%s\n' "$qn" "${members[$qn]}" >> "$q.new"; done
  for f in "$p" "$q" "$v"; do install -m 0640 -o asterisk -g asterisk "$f.new" "$f"; rm -f "$f.new"; done
  [ -n "$quiet" ] || echo "(voicemail PINs are in $v)"
  if running; then
    asterisk -rx "pjsip reload" >/dev/null; asterisk -rx "queue reload all" >/dev/null; asterisk -rx "voicemail reload" >/dev/null
    [ -n "$quiet" ] || say "$count phones, their queues and mailboxes reloaded"
  fi
}

derived_pin() {  # same formula as the platform (app/pbx.py: voicemail_pin)
  local h; h="$(printf 'fastpay-vm:%s' "$1" | openssl dgst -sha256 -hmac "$2" -hex | sed 's/^.*= //' | cut -c1-12)"
  python3 -c "print(int('$h', 16) % 900000 + 100000)"
}

GENERATED="fastpay_pjsip.conf fastpay_globals.conf fastpay_queues.conf fastpay_dialplan.conf fastpay_voicemail.conf res_parking.conf fastpay_voicemail_tenants.conf fastpay_geolocation.conf"

sync() {
  # Fetch the configuration the platform generated (Phone system page), fill in passwords and PINs here (they are never
  # sent), write it and reload. If Asterisk doesn't accept it, the previous files come back.
  need_root
  local url token secret plat host out
  url="$(env_get CC_PLATFORM_URL)"; token="$(env_get CC_TELEPHONY_TOKEN)"; secret="$(env_get PHONE_SECRET)"; plat="$(env_get CC_PLATFORM_HOST)"
  [ -n "$url" ] && [ -n "$token" ] && [ -n "$secret" ] || die "set CC_PLATFORM_URL, CC_TELEPHONY_TOKEN and PHONE_SECRET in $ENV_FILE"
  host="$(printf '%s' "$url" | sed -E 's#^https?://([^/:]+).*#\1#')"
  out="$(mktemp)"
  local resolve=()
  if [[ "$url" == https://* ]] && [ -n "$plat" ]; then resolve=(--resolve "$host:443:$plat"); fi   # reach nginx over the private network
  curl -fsS --max-time 20 "${resolve[@]}" -H "X-Telephony-Token: $token" "$url/api/telephony/pbx-config" -o "$out" \
    || { rm -f "$out"; die "could not fetch the phone system configuration from $url"; }
  mkdir -p /etc/fastpay-blue
  local version; version="$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["version"])' "$out")" || { rm -f "$out"; die "bad answer from the platform"; }
  if grep -q '"trunks": *0[,}]' "$out"; then import_old_carriers "$url" "$token" "$secret" "${resolve[@]}"; fi   # upgrade from CARRIER1/2 slots
  if grep -q '"whatsapp_calls": *true' "$out"; then meta_ranges; fi      # WhatsApp calls: Meta's address ranges (new list = apply again)
  if [ "$(cat /etc/fastpay-blue/pbx-version 2>/dev/null)" = "$version" ] && [ -z "${FORCE:-}" ]; then rm -f "$out"; [ -x /usr/local/sbin/fastpay-vm-mail ] && [ -x /usr/local/sbin/fastpay-emergency-alert ] || vm_mail_setup; report_status; return 0; fi
  local stage; stage="$(mktemp -d)"
  META_IPS="/etc/fastpay-blue/meta-ips.json" PHONE_SECRET_VALUE="$secret" ENV_PBX_PUBLIC_IP="$(env_get PBX_PUBLIC_IP)" ENV_AGENT_CIDR="$(env_get AGENT_CIDR)" \
  ENV_APP_PRIVATE_IP="$(env_get APP_PRIVATE_IP)" python3 - "$out" "$stage" <<'PY' || { rm -rf "$stage" "$out"; die "could not write the configuration"; }
import base64, hashlib, hmac, json, os, re, sys
bundle = json.load(open(sys.argv[1])); stage = sys.argv[2]; secret = os.environ["PHONE_SECRET_VALUE"].encode()
allowed = {"fastpay_pjsip.conf", "fastpay_globals.conf", "fastpay_queues.conf", "fastpay_dialplan.conf", "fastpay_voicemail.conf", "res_parking.conf",
           "fastpay_voicemail_tenants.conf", "fastpay_geolocation.conf"}
def pw(ext, version=None):   # 8.10: a replaced (revoked) password adds the extension's version
    mac = hmac.new(secret, (f"fastpay-phone:{ext}" if not version else f"fastpay-phone:{ext}:{version}").encode(), hashlib.sha256).digest()
    return "".join(c for c in base64.b64encode(mac).decode() if c.isalnum())[:24]
def unseal(blob):   # carrier passwords: same construction as the platform (app/trunks.py)
    ke = hmac.new(secret, b"fastpay-trunk-enc", hashlib.sha256).digest(); km = hmac.new(secret, b"fastpay-trunk-mac", hashlib.sha256).digest()
    raw = base64.urlsafe_b64decode(blob + "=" * (-len(blob) % 4)); nonce, ct, tag = raw[:16], raw[16:-16], raw[-16:]
    if not hmac.compare_digest(tag, hmac.new(km, nonce + ct, hashlib.sha256).digest()[:16]):
        sys.exit("a carrier password doesn't match this server's PHONE_SECRET")
    ks, i = b"", 0
    while len(ks) < len(ct):
        ks += hmac.new(ke, nonce + i.to_bytes(4, "big"), hashlib.sha256).digest(); i += 1
    pw = bytes(a ^ b for a, b in zip(ct, ks)).decode()
    if re.search(r"[\r\n]", pw):
        sys.exit("a carrier password contains a line break")
    return pw.replace(";", "\\;")   # ; starts a comment in Asterisk files
ENV_OK = {"PBX_PUBLIC_IP", "AGENT_CIDR", "APP_PRIVATE_IP"}
def env(name):
    v = os.environ.get("ENV_" + name, "")
    if name not in ENV_OK or not re.fullmatch(r"[0-9a-fA-F.:/]+", v):
        sys.exit(f"pbx.env: {name} is missing or not an address")
    return v
def pin(ext):
    return str(int(hmac.new(secret, f"fastpay-vm:{ext}".encode(), hashlib.sha256).hexdigest()[:12], 16) % 900000 + 100000)
for name, text in bundle["files"].items():
    if name not in allowed:
        sys.exit(f"unexpected file {name}")
    if re.search(r"^\s*#(exec|include|tryinclude)", text, re.M):
        sys.exit(f"{name}: includes are not allowed in generated files")
    text = re.sub(r"@@PW:(\d{4})(?::(\d{1,6}))?@@", lambda m: pw(m.group(1), m.group(2)), text)
    text = re.sub(r"@@PIN:(\d{4})@@", lambda m: pin(m.group(1)), text)
    text = re.sub(r"@@SECRET:([A-Za-z0-9_-]+)@@", lambda m: unseal(m.group(1)), text)
    text = re.sub(r"@@ENV:([A-Z_]+)@@", lambda m: env(m.group(1)), text)
    if "@@META_PERMITS@@" in text:   # WhatsApp calls: Meta's address ranges (meta_ranges() downloads them once a day)
        try:
            nets = [n for n in json.load(open(os.environ["META_IPS"])).get("ipv4", []) if re.fullmatch(r"[0-9.]+/[0-9]{1,2}", n)]
        except (OSError, ValueError):
            nets = []
        text = text.replace("@@META_PERMITS@@", "\n".join(f"permit = {n}   ; Meta (WhatsApp calls)" for n in nets)
                            or "; Meta's address ranges aren't downloaded yet: WhatsApp calls can't arrive until they are")
    if "@@" in text:
        sys.exit(f"{name}: unfilled placeholder")
    open(os.path.join(stage, name), "w").write(text)
json.dump(bundle.get("firewall") or {}, open(os.path.join(stage, ".firewall.json"), "w"))
PY
  local backup; backup="$(mktemp -d)"
  local f; for f in $GENERATED; do [ -f "$ETC/$f" ] && cp -a "$ETC/$f" "$backup/"; done
  install -m 0600 "$stage/.firewall.json" /etc/fastpay-blue/trunk-ips.json 2>/dev/null || true; rm -f "$stage/.firewall.json"
  local new_tp=""; for tp in udp tcp; do
    if grep -q "^\[transport-$tp\]" "$stage/fastpay_pjsip.conf" && ! asterisk -rx "pjsip show transports" 2>/dev/null | grep -q "transport-$tp"; then new_tp=1; fi
  done
  install -m 0640 -o asterisk -g asterisk "$stage"/* "$ETC"/
  rm -f "$ETC/pjsip_agents.conf" "$ETC/queues_members.conf" "$ETC/voicemail_agents.conf"   # the CSV method is replaced by the platform's files
  if running; then
    asterisk -rx "module reload res_pjsip.so" >/dev/null; asterisk -rx "dialplan reload" >/dev/null; asterisk -rx "queue reload all" >/dev/null
    asterisk -rx "module reload app_voicemail.so" >/dev/null; asterisk -rx "module reload res_parking.so" >/dev/null
    asterisk -rx "module reload res_geolocation.so" >/dev/null 2>&1 || true   # emergency locations (if the module is built)
    # check that Asterisk took it: this version's marker must appear (reloads finish in the background, so wait for it)
    local live="" i; for i in $(seq 1 15); do
      asterisk -rx "dialplan show cc-version" | grep -q "fastpay-config-$version" && { live=1; break; }; sleep 1
    done
    if [ -z "$live" ]; then
      say "Asterisk refused the new configuration: putting the previous one back"
      for f in $GENERATED; do rm -f "$ETC/$f"; done
      cp -a "$backup"/. "$ETC"/ 2>/dev/null || true
      asterisk -rx "module reload res_pjsip.so" >/dev/null; asterisk -rx "dialplan reload" >/dev/null; asterisk -rx "queue reload all" >/dev/null
      rm -rf "$stage" "$backup" "$out"; die "configuration $version rejected; previous version kept"
    fi
  fi
  if [ -n "$new_tp" ] && running; then say "A trunk uses a new SIP transport: restarting Asterisk when no calls are up"; asterisk -rx "core restart when convenient" >/dev/null; fi
  firewall_trunks
  vm_mail_setup
  echo "$version" > /etc/fastpay-blue/pbx-version
  # IVR prompt texts may have changed: remake changed voice files, at most once an hour (fast when nothing changed)
  if [ -z "$(find /etc/fastpay-blue/prompts-stamp -mmin -60 2>/dev/null)" ]; then
    CC_PLATFORM_URL="$(env_get CC_PLATFORM_URL)" CC_TELEPHONY_TOKEN="$(env_get CC_TELEPHONY_TOKEN)" bash "$HERE/make-prompts.sh" >/dev/null 2>&1 \
      && touch /etc/fastpay-blue/prompts-stamp || true
  fi
  report_status
  rm -rf "$stage" "$backup" "$out"
  logger -t fastpay-blue "phone system configuration $version applied" 2>/dev/null || true
  say "Phone system configuration $version applied"
}

import_old_carriers() {
  # Before 8.4.2 the carriers were two fixed slots in pbx.env (CARRIER1_*, CARRIER2_*). Hand them to the platform once, as SIP
  # trunks; the passwords are sealed here with PHONE_SECRET first, so they never travel in clear. Runs only while no trunk exists.
  local url="$1" token="$2" secret="$3"; shift 3
  [ -f /etc/fastpay-blue/carriers-imported ] && return 0
  local h1 h2; h1="$(env_get CARRIER1_HOST)"; h2="$(env_get CARRIER2_HOST)"
  case "$h1$h2" in ""|*CHANGE-ME*CHANGE-ME*) return 0 ;; esac
  C1H="$h1" C1U="$(env_get CARRIER1_USER)" C1P="$(env_get CARRIER1_PASSWORD)" C1S="$(env_get CARRIER1_SIGNALLING)" \
  C2H="$h2" C2U="$(env_get CARRIER2_USER)" C2P="$(env_get CARRIER2_PASSWORD)" C2S="$(env_get CARRIER2_SIGNALLING)" PHONE_SECRET_VALUE="$secret" \
  python3 - <<'PY' > /tmp/.fastpay-carriers.json || return 0
import base64, hashlib, hmac, json, os, secrets
s = os.environ["PHONE_SECRET_VALUE"].encode()
ke, km = hmac.new(s, b"fastpay-trunk-enc", hashlib.sha256).digest(), hmac.new(s, b"fastpay-trunk-mac", hashlib.sha256).digest()
def seal(p):
    nonce, data, ks, i = secrets.token_bytes(16), p.encode(), b"", 0
    while len(ks) < len(data):
        ks += hmac.new(ke, nonce + i.to_bytes(4, "big"), hashlib.sha256).digest(); i += 1
    ct = bytes(a ^ b for a, b in zip(data, ks))
    return base64.urlsafe_b64encode(nonce + ct + hmac.new(km, nonce + ct, hashlib.sha256).digest()[:16]).decode().rstrip("=")
out = []
for n in (1, 2):
    h = os.environ.get(f"C{n}H", "")
    if not h or "CHANGE-ME" in h or h.endswith(".invalid"):
        continue
    pw = os.environ.get(f"C{n}P", "")
    out.append({"slot": n, "host": h, "user": os.environ.get(f"C{n}U", ""), "signalling": os.environ.get(f"C{n}S", ""),
                "secret": seal(pw) if pw and "CHANGE-ME" not in pw and pw != "none" else ""})
print(json.dumps({"carriers": out}))
PY
  if curl -fsS --max-time 15 "$@" -H "X-Telephony-Token: $token" -H "Content-Type: application/json" --data-binary @/tmp/.fastpay-carriers.json \
       "$url/api/telephony/import-carriers" >/dev/null 2>&1; then
    touch /etc/fastpay-blue/carriers-imported; FORCE=1
    logger -t fastpay-blue "carriers from pbx.env handed to the platform (Phone system > SIP trunks)" 2>/dev/null || true
  fi
  rm -f /tmp/.fastpay-carriers.json
}

meta_ranges() {
  # WhatsApp calls come from Meta's servers (AS32934). Their IPv4 ranges, merged, refreshed once a day; the last good list is kept.
  local f=/etc/fastpay-blue/meta-ips.json
  [ -f "$f" ] && [ -z "$(find "$f" -mmin +1440 2>/dev/null)" ] && return 0
  local tmp; tmp="$(mktemp)"
  if curl -fsS --max-time 30 "https://stat.ripe.net/data/announced-prefixes/data.json?resource=AS32934" -o "$tmp" \
     && python3 - "$tmp" "$f.new" <<'PY'
import ipaddress, json, sys
d = json.load(open(sys.argv[1]))
nets = [ipaddress.ip_network(p["prefix"]) for p in d["data"]["prefixes"] if ":" not in p["prefix"]]
nets = [n for n in ipaddress.collapse_addresses(nets) if n.prefixlen >= 8]
if len(nets) < 5:
    sys.exit("too few ranges: not trusting this answer")
json.dump({"ipv4": [str(n) for n in nets], "source": "RIPEstat AS32934"}, open(sys.argv[2], "w"))
PY
  then cmp -s "$f.new" "$f" || FORCE=1; mv "$f.new" "$f"; chmod 644 "$f"
  else rm -f "$f.new"; logger -t fastpay-blue "could not download Meta's address ranges (WhatsApp calls); keeping the last list" 2>/dev/null || true
  fi
  rm -f "$tmp"
}

firewall_trunks() {
  # Let the trunks' addresses through the host firewall (infra/firewall, table inet fastpay), if it is in use.
  # Adds only; ranges of removed trunks go when apply-firewall.sh runs next (it reads the same file).
  command -v nft >/dev/null && nft list set inet fastpay carriers >/dev/null 2>&1 || return 0
  python3 - <<'PY' | while read -r set ip; do nft add element inet fastpay "$set" "{ $ip }" 2>/dev/null || true; done
import json
d = json.load(open("/etc/fastpay-blue/trunk-ips.json"))
for ip in d.get("signalling", []): print("carriers", ip)
for ip in d.get("media", []): print("media", ip)
if d.get("whatsapp_calls"):
    try:
        for ip in json.load(open("/etc/fastpay-blue/meta-ips.json")).get("ipv4", []):
            print("carriers", ip); print("media", ip)
    except (OSError, ValueError):
        pass
PY
}

vm_mail_setup() {
  # Voicemail by email: the hand-off script and its settings (Asterisk can read them; nothing else can).
  install -m 0755 "$HERE/fastpay-vm-mail.sh" /usr/local/sbin/fastpay-vm-mail
  install -m 0755 "$HERE/fastpay-emergency-alert.sh" /usr/local/sbin/fastpay-emergency-alert   # 8.4.7: emergency call alerts
  local f=/etc/asterisk/fastpay-vm-mail.env grp=asterisk
  getent group asterisk >/dev/null || grp=root
  umask 027
  printf 'CC_PLATFORM_URL=%s\nCC_TELEPHONY_TOKEN=%s\nCC_PLATFORM_HOST=%s\n' "$(env_get CC_PLATFORM_URL)" "$(env_get CC_TELEPHONY_TOKEN)" "$(env_get CC_PLATFORM_HOST)" > "$f.new"
  chown "root:$grp" "$f.new"; chmod 0640 "$f.new"; mv "$f.new" "$f"
  umask 022
}

report_status() {
  # Tell the platform how each trunk is doing (Phone system page > SIP trunks shows it). Best effort.
  running || return 0
  local url token plat host resolve=()
  url="$(env_get CC_PLATFORM_URL)"; token="$(env_get CC_TELEPHONY_TOKEN)"; plat="$(env_get CC_PLATFORM_HOST)"
  host="$(printf '%s' "$url" | sed -E 's#^https?://([^/:]+).*#\1#')"
  if [[ "$url" == https://* ]] && [ -n "$plat" ]; then resolve=(--resolve "$host:443:$plat"); fi
  REG="$(asterisk -rx 'pjsip show registrations' 2>/dev/null)" CON="$(asterisk -rx 'pjsip show contacts' 2>/dev/null)" VER="$(cat /etc/fastpay-blue/pbx-version 2>/dev/null)" \
    META="$(python3 -c 'import json;print(len(json.load(open("/etc/fastpay-blue/meta-ips.json"))["ipv4"]))' 2>/dev/null || echo 0)" \
    python3 -c 'import json,os;print(json.dumps({"registrations":os.environ["REG"],"contacts":os.environ["CON"],"version":os.environ["VER"],"meta_ranges":os.environ["META"]}))' \
    | curl -fsS --max-time 10 "${resolve[@]}" -H "X-Telephony-Token: $token" -H "Content-Type: application/json" --data-binary @- "$url/api/telephony/pbx-status" >/dev/null 2>&1 || true
}

install_cron() {
  cat > /etc/cron.d/fastpay-blue-sync <<CRON
# FastCC: apply the phone system settings from the platform (install-asterisk.sh --sync)
* * * * * root $HERE/install-asterisk.sh --sync >/dev/null 2>&1
CRON
  chmod 644 /etc/cron.d/fastpay-blue-sync
}

check() {
  asterisk -rx "core show version"
  echo; asterisk -rx "pjsip show endpoints" | grep -E "Endpoint:|Contact:" | head -60
  echo; asterisk -rx "queue show" | grep -E "has [0-9]+ calls|PJSIP/" | head -60
  echo; asterisk -rx "module show like audiosocket"; asterisk -rx "ari show users"
}

case "${1:-}" in
  --build) build ;;
  --config) config ;;
  --agents) agents "${2:-}" ;;
  --sync) sync ;;
  --check) check ;;
  --sounds|--prompts) need_root; sounds ;;
  --license-check) bash "$HERE/license-check.sh" ;;
  --render) render ;;    # for testing: prints the folder with the filled-in files
  --all) build; config; if [ -n "${2:-}" ]; then agents "$2"; else sync; fi; check ;;
  *) sed -n '2,12p' "$0"; exit 1 ;;
esac
