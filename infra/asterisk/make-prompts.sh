#!/bin/bash
# FastPay Blue: makes every sound file the phone system plays, from FastPay Blue's own text, so no third-party recordings
# (and no CC BY-SA Asterisk prompts or hold music) are installed. Run by install-asterisk.sh (--build, --sync, --prompts).
#   system prompts  prompts/system_en.json   -> /var/lib/asterisk/sounds/en/<name>.wav       (espeak-ng, 8 kHz mono)
#   IVR prompts     platform /api/ivr/telephony/ivr-prompts -> /var/lib/asterisk/sounds/fastpay/<lang>/<key>.wav
#                   (languages with an espeak-ng voice: English, French, Arabic, Amharic, Afaan Oromo, Swahili)
#   hold music      generated here (original, sox synthesis) -> /var/lib/asterisk/moh/fastpay-*.wav
#   beep            generated tone
# A file this script didn't make (a studio recording you put there) is never overwritten. Everything it makes is listed
# with its SHA-256 in /var/lib/asterisk/sounds/FASTPAY-SOUNDS-MANIFEST.txt (checked by license-check.sh).
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
SND=/var/lib/asterisk/sounds; MOH=/var/lib/asterisk/moh; MAN="$SND/FASTPAY-SOUNDS-MANIFEST.txt"
command -v espeak-ng >/dev/null || { echo "espeak-ng is missing (apt-get install espeak-ng)"; exit 1; }
command -v sox >/dev/null || { echo "sox is missing (apt-get install sox)"; exit 1; }
mkdir -p "$SND/en/digits" "$SND/fastpay" "$MOH"
tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
IVR_JSON="$tmp/ivr.json"; echo '{"languages":{}}' > "$IVR_JSON"
if [ -n "${CC_PLATFORM_URL:-}" ] && [ -n "${CC_TELEPHONY_TOKEN:-}" ]; then
  curl -fsS --max-time 20 -H "X-Telephony-Token: $CC_TELEPHONY_TOKEN" "$CC_PLATFORM_URL/api/ivr/telephony/ivr-prompts" -o "$IVR_JSON" 2>/dev/null \
    || echo '{"languages":{}}' > "$IVR_JSON"
fi
python3 - "$HERE/prompts/system_en.json" "$IVR_JSON" "$SND" "$MAN" <<'PY'
import hashlib, json, os, subprocess, sys
sysj, ivrj, snd, man = sys.argv[1:5]
VOICE = {"en": "en-us", "fr": "fr-fr", "ar": "ar", "am": "am", "om": "om", "sw": "sw"}
jobs = [("en", f"{snd}/en/{k}.wav", v) for k, v in json.load(open(sysj))["prompts"].items() if v]
for code, prompts in (json.load(open(ivrj)).get("languages") or {}).items():
    if code in VOICE:
        jobs += [(code, f"{snd}/fastpay/{code}/{k}.wav", t) for k, t in prompts.items()]
old = {}
if os.path.exists(man):
    for line in open(man):
        p = line.rstrip("\n").split("  ")
        if len(p) == 3:
            old[p[2]] = (p[0], p[1])
made = dict(old)
for code, path, text in jobs:
    th = hashlib.sha256(f"{code}|{text}".encode()).hexdigest()[:16]
    if os.path.exists(path) and (path not in old or old[path][1] == th):
        continue                                    # unchanged, or a recording someone put there: keep it
    os.makedirs(os.path.dirname(path), exist_ok=True)
    raw = path + ".raw.wav"
    subprocess.run(["espeak-ng", "-v", VOICE[code], "-s", "150", "-w", raw, text], check=True)
    subprocess.run(["sox", raw, "-r", "8000", "-c", "1", "-b", "16", path, "norm", "-3"], check=True)
    os.remove(raw)
    made[path] = (hashlib.sha256(open(path, "rb").read()).hexdigest(), th)
with open(man, "w") as f:
    f.write("# FastPay Blue generated sounds: sha256  text-hash  file. Licence: FastPay Blue's own text; audio generated with espeak-ng.\n")
    for p, (h, th) in sorted(made.items()):
        if os.path.exists(p):
            f.write(f"{h}  {th}  {p}\n")
print(f"{len(jobs)} prompts checked, {sum(1 for p in made if p not in old or made[p] != old.get(p))} made")
PY
# beep and hold music (original, generated: no samples)
[ -f "$SND/en/beep.wav" ] || sox -n -r 8000 -c 1 -b 16 "$SND/en/beep.wav" synth 0.25 sine 1000 vol 0.5
if [ ! -f "$MOH/fastpay-calm.wav" ]; then
  # a slow I-vi-IV-V progression of soft sine chords with a light fade: 64 seconds, looped by Asterisk
  parts=""
  for chord in "261.63 329.63 392.00" "220.00 261.63 329.63" "174.61 220.00 261.63" "196.00 246.94 293.66"; do
    set -- $chord
    for i in 1 2 3 4; do
      f="$tmp/c$(date +%s%N).wav"
      sox -n -r 8000 -c 1 -b 16 "$f" synth 4 sine "$1" sine "$2" sine "$3" remix - fade q 0.6 4 0.6 vol 0.25
      parts="$parts $f"
    done
  done
  sox $parts "$MOH/fastpay-calm.wav"
fi
for f in "$SND/en/beep.wav" "$MOH/fastpay-calm.wav"; do
  grep -q "  $f\$" "$MAN" 2>/dev/null || echo "$(sha256sum "$f" | cut -d' ' -f1)  generated  $f" >> "$MAN"
done
chown -R asterisk:asterisk "$SND" "$MOH" 2>/dev/null || true
echo "Sounds ready: $(grep -c '^[0-9a-f]' "$MAN") files listed in $MAN"
