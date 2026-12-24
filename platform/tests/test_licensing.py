"""8.4.7 commercial licensing: no third-party prompts, hold music or licensed/closed codecs are shipped or installed."""
import json
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
AST = ROOT / "infra" / "asterisk"


def _files():
    out = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True)
    if out.returncode == 0 and out.stdout.strip():
        return [ROOT / f for f in out.stdout.splitlines()]
    return [p for p in ROOT.rglob("*") if p.is_file() and ".git" not in p.parts]


def test_no_third_party_audio_or_codec_binaries_in_the_repository():
    bad = [str(p.relative_to(ROOT)) for p in _files()
           if p.suffix.lower() in (".gsm", ".ulaw", ".alaw", ".sln", ".g729", ".mp3", ".wav")
           or re.search(r"(codec_g729|codec_opus|codec_silk|codec_siren)[^/]*\.so$", p.name) or "en_US_f_Allison" in str(p)]
    assert bad == [], bad


def test_installer_makes_its_own_sounds_and_checks_licences():
    inst = (AST / "install-asterisk.sh").read_text()
    sounds = inst[inst.index("sounds() {"):inst.index("\n}\n", inst.index("sounds() {"))]
    assert "downloads.asterisk.org" not in inst and "apt-get install -y -qq asterisk-core-sounds" not in inst
    assert "apt-get remove" in sounds and "make-prompts.sh" in sounds
    assert "--disable-category MENUSELECT_CORE_SOUNDS" in inst and "--disable-category MENUSELECT_MOH" in inst
    assert 'license-check.sh" || die' in inst
    lc = (AST / "license-check.sh").read_text()
    for m in ("codec_g729", "codec_opus", "codec_silk", "asterisk-core-sounds", "opsound", "FASTPAY-SOUNDS-MANIFEST"):
        assert m in lc


def test_every_prompt_the_dialplan_plays_is_ours():
    text = json.loads((AST / "prompts" / "system_en.json").read_text())
    ours = set(text["prompts"])
    played = set()
    for f in list(AST.glob("*.conf")) + list((ROOT / "platform" / "app").glob("*.py")):
        for m in re.finditer(r"(?:Playback|Background)\(([a-z0-9_/&-]+)", f.read_text(errors="ignore")):
            played |= set(m.group(1).split("&"))
    played |= {"cc-one-minute-left", "queue-periodic-announce", "queue-youarenext", "vm-intro", "conf-onlyperson"}
    assert played <= ours, played - ours
    assert "Original wording" in text["license"]


def test_codecs_negotiated_without_transcoding_licences():
    pj = (AST / "pjsip.conf").read_text()
    allows = re.findall(r"^allow = (.+?)\s*(?:;|$)", pj, re.M)
    assert allows and all(a.split(",")[:3] == ["g722", "ulaw", "alaw"] and "opus" in a and "g729" not in a for a in allows[:2])
    from app import trunks
    assert "g729" not in trunks.DEFAULT.get("codecs", [])


def test_prompts_use_piper_with_licence_list_and_make_silence():
    import json
    root = Path(__file__).resolve().parents[2] / "infra" / "asterisk"
    mp = (root / "make-prompts.sh").read_text()
    assert "piper.download_voices" in mp and "commercial_ok" in mp and "silence/$n.wav" in mp
    v = json.loads((root / "prompts" / "voices.json").read_text())
    assert all("licence" in x for x in v["voices"].values()) and v["voices"]["en"]["commercial_ok"]
    assert "Piper voice" in (root / "license-check.sh").read_text()


def test_phone_hold_asks_jssip_instead_of_toggling():
    js = (Path(__file__).resolve().parents[1] / "web" / "phone.js").read_text()
    assert "held = !held" not in js and "isOnHold().local" in js
