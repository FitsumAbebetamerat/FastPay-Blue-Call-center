#!/bin/bash
# Fast Blue CC: makes every sound file the phone system plays, from Fast Blue CC's own text, so no third-party recordings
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
# Piper neural voices (natural speech) where a voice with a commercial-use licence exists; espeak-ng for the rest.
VJ="$HERE/prompts/voices.json"
PIPER_DIR="$(python3 -c "import json;print(json.load(open('$VJ'))['engine']['dir'])")"
VOICE_DIR="$(python3 -c "import json;print(json.load(open('$VJ'))['engine']['voices'])")"
if [ -z "${NO_PIPER:-}" ]; then
  if [ ! -x "$PIPER_DIR/bin/piper" ]; then
    python3 -m venv "$PIPER_DIR" >/dev/null 2>&1 && "$PIPER_DIR/bin/pip" install -q "$(python3 -c "import json;print(json.load(open('$VJ'))['engine']['package'])")" >/dev/null 2>&1 \
      || echo "Piper couldn't be installed (no internet?): using espeak-ng for now"
  fi
  if [ -x "$PIPER_DIR/bin/piper" ]; then
    mkdir -p "$VOICE_DIR"
    for v in $(python3 -c "import json;print(' '.join(x['voice'] for x in json.load(open('$VJ'))['voices'].values() if x.get('commercial_ok')))"); do
      [ -f "$VOICE_DIR/$v.onnx" ] || "$PIPER_DIR/bin/python" -m piper.download_voices --download-dir "$VOICE_DIR" "$v" >/dev/null 2>&1 \
        || echo "Voice $v couldn't be downloaded (no internet?): espeak-ng is used for it"
    done
  fi
fi
python3 - "$HERE/prompts/system_en.json" "$IVR_JSON" "$SND" "$MAN" "$VJ" "$PIPER_DIR" "$VOICE_DIR" <<'PY'
import hashlib, json, os, subprocess, sys
sysj, ivrj, snd, man, vj, piper_dir, voice_dir = sys.argv[1:8]
VOICE = {"en": "en-us", "fr": "fr-fr", "ar": "ar", "am": "am", "om": "om", "sw": "sw"}
PIPER = {}
if os.path.exists(f"{piper_dir}/bin/piper"):
    for code, v in json.load(open(vj))["voices"].items():
        m = f"{voice_dir}/{v['voice']}.onnx"
        if v.get("commercial_ok") and os.path.exists(m) and os.path.exists(m + ".json"):
            PIPER[code] = m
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
    engine = "piper:" + os.path.basename(PIPER[code]) if code in PIPER else "espeak"
    th = hashlib.sha256(f"{code}|{engine}|{text}".encode()).hexdigest()[:16]
    if os.path.exists(path) and (path not in old or old[path][1] == th):
        continue                                    # unchanged, or a recording someone put there: keep it
    os.makedirs(os.path.dirname(path), exist_ok=True)
    raw = path + ".raw.wav"
    if code in PIPER:                               # natural neural voice, slightly slower for the phone
        subprocess.run([f"{piper_dir}/bin/piper", "-m", PIPER[code], "-f", raw, "--length-scale", "1.08", "--sentence-silence", "0.25"],
                       input=text.encode(), check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        subprocess.run(["espeak-ng", "-v", VOICE[code] + ("+f3" if code == "en" else ""), "-s", "140", "-p", "45", "-w", raw, text], check=True)
    # 8 kHz for G.711 calls, 16 kHz (.sln16) for wideband G.722 calls (browser phones): Asterisk picks the better one by itself
    fx = ["highpass", "120", "lowpass", "7000", "gain", "-4", "compand", "0.02,0.2", "6:-70,-60,-20", "-6", "-90", "0.1", "norm", "-2"]
    subprocess.run(["sox", raw, "-r", "8000", "-c", "1", "-b", "16", path] + fx, check=True)
    wide = path[:-4] + ".sln16"
    subprocess.run(["sox", raw, "-r", "16000", "-c", "1", "-b", "16", "-e", "signed-integer", "-t", "raw", wide] + fx, check=True)
    os.remove(raw)
    made[path] = (hashlib.sha256(open(path, "rb").read()).hexdigest(), th)
    made[wide] = (hashlib.sha256(open(wide, "rb").read()).hexdigest(), th)
with open(man, "w") as f:
    f.write("# Fast Blue CC generated sounds: sha256  text-hash  file. Licence: Fast Blue CC's own text; audio generated with espeak-ng.\n")
    for p, (h, th) in sorted(made.items()):
        if os.path.exists(p):
            f.write(f"{h}  {th}  {p}\n")
print(f"{len(jobs)} prompts checked, {sum(1 for p in made if p not in old or made[p] != old.get(p))} made")
PY
# silence files the IVR and voicemail use between prompts (silence/1 .. silence/10)
mkdir -p "$SND/en/silence"
for n in 1 2 3 4 5 6 7 8 9 10; do
  f="$SND/en/silence/$n.wav"; [ -f "$f" ] || sox -n -r 8000 -c 1 -b 16 "$f" trim 0 "$n"
  grep -q "  $f\$" "$MAN" 2>/dev/null || echo "$(sha256sum "$f" | cut -d' ' -f1)  generated  $f" >> "$MAN"
done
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
# second hold-music class "fastpay" (Phone system > Queues > hold music): the calm piece a little brighter
mkdir -p "$MOH/fastpay"
[ -f "$MOH/fastpay/fastpay-bright.wav" ] || sox "$MOH/fastpay-calm.wav" "$MOH/fastpay/fastpay-bright.wav" pitch 300 tempo 1.05
for f in "$SND/en/beep.wav" "$MOH/fastpay-calm.wav" "$MOH/fastpay/fastpay-bright.wav"; do
  grep -q "  $f\$" "$MAN" 2>/dev/null || echo "$(sha256sum "$f" | cut -d' ' -f1)  generated  $f" >> "$MAN"
done
chown -R asterisk:asterisk "$SND" "$MOH" 2>/dev/null || true
echo "Sounds ready: $(grep -c '^[0-9a-f]' "$MAN") files listed in $MAN"
