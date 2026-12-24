#!/bin/sh
# FastPay Blue: Asterisk's voicemail "mailcmd". Reads the message Asterisk built (with the recording) on stdin and hands
# it to the platform, which sends the branded email (System settings > Email). Installed as /usr/local/sbin/fastpay-vm-mail.
# Settings: /etc/asterisk/fastpay-vm-mail.env (written by install-asterisk.sh --sync, readable by Asterisk only).
set -u
. /etc/asterisk/fastpay-vm-mail.env 2>/dev/null || { logger -t fastpay-vm-mail "no settings"; exit 0; }
tmp="$(mktemp)" || exit 0
cat > "$tmp"
host="$(printf '%s' "$CC_PLATFORM_URL" | sed -E 's#^https?://([^/:]+).*#\1#')"
set --
case "$CC_PLATFORM_URL" in https://*) [ -n "${CC_PLATFORM_HOST:-}" ] && set -- --resolve "$host:443:$CC_PLATFORM_HOST" ;; esac
i=0
while [ $i -lt 3 ]; do
  if curl -fsS --max-time 60 "$@" -H "X-Telephony-Token: $CC_TELEPHONY_TOKEN" -H "Content-Type: message/rfc822" \
       --data-binary @"$tmp" "$CC_PLATFORM_URL/api/telephony/voicemail-mail" >/dev/null 2>&1; then rm -f "$tmp"; exit 0; fi
  i=$((i + 1)); sleep 5
done
logger -t fastpay-vm-mail "platform unreachable; message kept in $tmp"
exit 0
