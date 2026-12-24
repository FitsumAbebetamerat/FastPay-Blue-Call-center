#!/bin/bash
# Fast Blue CC: commercial licensing check (8.4.7). Exit 0 = clean, 1 = something to fix (listed).
#   - no Asterisk core prompts (CC BY-SA 3.0) or opsound hold music installed; every sound file listed in the generated manifest
#     or added by you (studio recordings: list them with their licence in /etc/fastpay-blue/sounds-licences.txt)
#   - no G.729 transcoding module (codec_g729*) and no closed-source binary codec (Digium/Sangoma codec_opus, codec_silk,
#     codec_siren*); G.729 is negotiated as pass-through only (format_g729 / res_format_attr_g729)
#   - the phone system offers Opus, G.722, G.711 a-law and u-law
# Run on the phone server: sudo ./install-asterisk.sh --license-check   (the build runs it too)
set -u
SND=/var/lib/asterisk/sounds; MOH=/var/lib/asterisk/moh; MOD=/usr/lib/asterisk/modules
MAN="$SND/FASTPAY-SOUNDS-MANIFEST.txt"; OWN=/etc/fastpay-blue/sounds-licences.txt
bad=0; say(){ printf '%s\n' "$*"; }; fail(){ say "FAIL  $*"; bad=1; }; ok(){ say "ok    $*"; }
dpkg -l 2>/dev/null | grep -qE '^ii\s+asterisk-(core-sounds|moh-opsound|extra-sounds)' && fail "Asterisk sound packages are installed (CC BY-SA): run --prompts" || ok "no Asterisk sound packages"
ls "$SND"/en/.asterisk-core-sounds-* "$SND"/en/LICENSE-asterisk-core-en-* >/dev/null 2>&1 && fail "Asterisk core prompts found in $SND/en" || ok "no Asterisk core prompts"
ls "$MOH"/macroform-* "$MOH"/manolo_camp-* "$MOH"/reno_project-* >/dev/null 2>&1 && fail "opsound hold music found in $MOH" || ok "no opsound hold music"
if [ -f "$MAN" ]; then
  unknown=0
  while IFS= read -r f; do
    grep -q "  $f\$" "$MAN" && continue
    [ -f "$OWN" ] && grep -qF "$f" "$OWN" && continue
    unknown=$((unknown + 1)); [ $unknown -le 10 ] && say "      not listed: $f"
  done < <(find "$SND" "$MOH" -type f \( -name '*.wav' -o -name '*.gsm' -o -name '*.ulaw' -o -name '*.alaw' -o -name '*.g722' -o -name '*.sln*' -o -name '*.mp3' \) 2>/dev/null)
  [ $unknown -eq 0 ] && ok "every sound file is Fast Blue CC's own or licensed (manifest)" || fail "$unknown sound files with no known licence (list them in $OWN or remove them)"
else
  fail "no sound manifest: run --prompts"
fi
VD=/var/lib/fastpay-blue/piper-voices
if [ -d "$VD" ]; then
  for m in "$VD"/*.onnx; do
    [ -e "$m" ] || continue
    v="$(basename "$m" .onnx)"
    python3 -c "import json,sys;d=json.load(open('$(dirname "$0")/prompts/voices.json'))['voices'];sys.exit(0 if any(x['voice']=='$v' and x.get('commercial_ok') for x in d.values()) else 1)" \
      && ok "Piper voice $v (licence checked: prompts/voices.json)" || fail "Piper voice $v has no checked commercial licence (prompts/voices.json)"
  done
fi
for m in codec_g729 codec_g729a codec_opus codec_silk codec_siren7 codec_siren14; do
  [ -e "$MOD/$m.so" ] && fail "$m.so is installed (licensed or closed-source codec)" || ok "no $m"
done
[ -e "$MOD/res_format_attr_opus.so" ] && ok "Opus negotiation module present" || fail "res_format_attr_opus.so missing"
[ -e "$MOD/codec_g722.so" ] && ok "G.722 codec present" || fail "codec_g722.so missing"
for c in "$MOD/codec_ulaw.so" "$MOD/codec_alaw.so"; do [ -e "$c" ] && ok "$(basename "$c")" || fail "$(basename "$c") missing"; done
exit $bad
