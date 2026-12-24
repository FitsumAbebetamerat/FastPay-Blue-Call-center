#!/bin/sh
# Fast Blue CC: emergency call alert. Run in the background by the dialplan ([cc-emergency-call]) the moment an emergency
# number is dialled, so supervisors and administrators are told at once. It never delays or blocks the call itself.
# Arguments: tenant extension dialled-number location uniqueid. Settings: /etc/asterisk/fastpay-vm-mail.env.
set -u
t="${1:-}"; e="${2:-}"; n="${3:-}"; l="${4:-}"; u="${5:-}"          # a phone without a location sends an empty 4th value
. /etc/asterisk/fastpay-vm-mail.env 2>/dev/null || { logger -t fastpay-emergency "EMERGENCY call tenant=$t ext=$e number=$n (no platform settings)"; exit 0; }
logger -t fastpay-emergency "EMERGENCY call: tenant=$t ext=$e number=$n location=$l id=$u"
clean() { printf '%s' "$1" | tr -cd 'A-Za-z0-9._+-' | cut -c1-64; }
body="{\"tenant\":\"$(clean "$t")\",\"ext\":\"$(clean "$e")\",\"number\":\"$(clean "$n")\",\"location\":\"$(clean "$l")\",\"uniqueid\":\"$(clean "$u")\"}"
host="$(printf '%s' "$CC_PLATFORM_URL" | sed -E 's#^https?://([^/:]+).*#\1#')"
set --
case "$CC_PLATFORM_URL" in https://*) [ -n "${CC_PLATFORM_HOST:-}" ] && set -- --resolve "$host:443:$CC_PLATFORM_HOST" ;; esac
i=0
while [ $i -lt 5 ]; do
  curl -fsS --max-time 5 "$@" -H "X-Telephony-Token: $CC_TELEPHONY_TOKEN" -H "Content-Type: application/json" \
       --data "$body" "$CC_PLATFORM_URL/api/telephony/emergency-alert" >/dev/null 2>&1 && exit 0
  i=$((i + 1)); sleep 2
done
logger -t fastpay-emergency "platform unreachable for the emergency alert: $body"
exit 0
