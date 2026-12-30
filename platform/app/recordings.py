"""Call recordings (8.6.3): find a call, play or download its recording, keep recordings only as long as the rule says.

Asterisk records with MixMonitor into <RECORDINGS_DIR>/YYYY/MM/DD/<call id>.wav and tells the platform the file name when the
call ends (app/telephony.py). The platform never takes a path from a person: only the name stored with the call, checked
against the pattern and resolved inside the recordings folder. Every play and download is in the audit log.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import subprocess
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import settings_store
from .models import Call, LiveCall, Recording, RecordingPause, User
from .telephony import REC_RE
from . import secrets_service as _sv

MAGIC = b"FCCREC1\n"          # encrypted recording: MAGIC + 12-byte nonce + AES-256-GCM(ciphertext + tag)
PROCESSED_RE = __import__("re").compile(r"^\d{4}/\d{2}/\d{2}/[A-Za-z0-9._-]{1,100}\.(wav|mp3)(\.enc)?$")

log = logging.getLogger("cc_recordings")


def folder() -> Path:
    return Path(os.environ.get("CC_RECORDINGS_DIR") or "/var/spool/asterisk/monitor")


def _inside(rel: str) -> Path | None:
    base = folder().resolve()
    p = (base / rel).resolve()
    if base not in p.parents or not p.is_file():
        return None
    return p


def path_of(call: Call) -> Path | None:
    """The recording file for this call, or None (no recording, deleted, or not on this server)."""
    if not call.recording or call.recording_purged_at or not (REC_RE.match(call.recording) or PROCESSED_RE.match(call.recording)):
        return None
    return _inside(call.recording)


def state(call: Call) -> str:
    """none | ready | deleted | missing (stored name, but the file isn't here: another server, or removed by hand)."""
    if not call.recording:
        return "none"
    if call.recording_purged_at:
        return "deleted"
    if not path_of(call):
        return "missing"
    return "processing" if call.recording.endswith(".raw") else "ready"


def can_listen(db: Session, user: User, call: Call) -> bool:
    cfg = settings_store.get(db, "recordings")
    if user.role in cfg.get("listen_roles", []):
        return True
    return bool(cfg.get("agents_hear_own")) and user.role == "agent" and call.agent_id == user.id


def can_download(db: Session, user: User) -> bool:
    return user.role in settings_store.get(db, "recordings").get("download_roles", [])


def keep_days(db: Session) -> int:
    try:
        return max(0, int(settings_store.get(db, "telephony").get("recording_retention_days") or 0))
    except (TypeError, ValueError):
        return 0


def purge(db: Session, now: datetime | None = None) -> dict:
    """Delete recordings older than the keep rule (Phone system > Queues > Keep recordings). 0 days = keep for ever."""
    days = keep_days(db)
    if not days:
        return {"kept_for_ever": True}
    cutoff = (now or datetime.utcnow()) - timedelta(days=days)
    n = gone = 0
    held = {cid for (cid,) in db.execute(select(Recording.call_id).where(Recording.legal_hold.is_(True)))}
    from .privacy import held_customers
    hc = held_customers(db)                            # 9.2: a customer on legal hold keeps all their recordings
    for c in db.scalars(select(Call).where(Call.recording.is_not(None), Call.recording_purged_at.is_(None), Call.started_at < cutoff).limit(5000)):
        if c.id in held or (c.customer_id and c.customer_id in hc):   # legal hold: kept whatever the rule says
            continue
        p = path_of(c)
        if p:
            try:
                p.unlink()
                n += 1
            except OSError as e:
                log.warning("could not delete recording %s: %s", c.recording, e)
                continue
        else:
            gone += 1
        c.recording_purged_at = datetime.utcnow()
    return {"deleted": n, "already_gone": gone, "older_than_days": days}



# ------------------------------------------------------------------ encryption at rest (AES-256-GCM)
def _keys() -> list[bytes]:
    """9.3: every key a recording may have been encrypted with, current first: CC_RECORDING_KEY then CC_RECORDING_KEY_PREVIOUS
    (base64, 32 bytes each), then keys derived from the platform key and its earlier versions (so a backup of app.env is enough
    to read the recordings). Without these keys the files on disk are unreadable."""
    out: list[bytes] = []
    for raw in _sv.keyring("recordings/key", "recordings"):
        try:
            k = base64.b64decode(raw)
        except ValueError:
            continue
        if len(k) == 32 and k not in out:
            out.append(k)
    for m in _sv.keyring("platform/secret-key", "recordings"):
        k = hmac.new(m.encode(), b"fastcc-recordings-v1", hashlib.sha256).digest()
        if k not in out:
            out.append(k)
    return out


def _key() -> bytes:
    return _keys()[0]


def _kid(k: bytes) -> bytes:
    return hmac.new(k, b"fastcc-key-id", hashlib.sha256).digest()[:4]


MAGIC2 = b"FCCREC2\n"         # 9.3: MAGIC2 + 4-byte key id + 12-byte nonce + AES-256-GCM(ciphertext + tag)


def encrypt(data: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    k, nonce = _key(), os.urandom(12)
    head = MAGIC2 + _kid(k)
    return head + nonce + AESGCM(k).encrypt(nonce, data, head)


def decrypt(blob: bytes) -> bytes:
    return decrypt_with_index(blob)[0]


def decrypt_with_index(blob: bytes) -> tuple[bytes, int]:
    """(plain bytes, index of the key that opened it: 0 = current)."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    keys = _keys()
    if blob.startswith(MAGIC2):
        n = len(MAGIC2)
        kid, head = blob[n:n + 4], blob[:n + 4]
        nonce, body = blob[n + 4:n + 16], blob[n + 16:]
        order = sorted(range(len(keys)), key=lambda i: _kid(keys[i]) != kid)
    elif blob.startswith(MAGIC):
        n = len(MAGIC)
        head, nonce, body = MAGIC, blob[n:n + 12], blob[n + 12:]
        order = list(range(len(keys)))
    else:
        raise ValueError("not an encrypted FastCC recording")
    for i in order:
        try:
            return AESGCM(keys[i]).decrypt(nonce, body, head), i
        except InvalidTag:
            continue
    raise ValueError("no recording key opens this file (CC_RECORDING_KEY or the platform key changed?)")


def audio_bytes(call: Call) -> tuple[bytes, str] | None:
    """The playable audio and its media type (decrypted in memory; never written to disk decrypted)."""
    p = path_of(call)
    if not p:
        return None
    data = p.read_bytes()
    if p.suffix == ".enc":
        data = decrypt(data)
        inner = p.with_suffix("").suffix
    else:
        inner = p.suffix
    return data, ("audio/mpeg" if inner.lower() == ".mp3" else "audio/wav")


def verify(db: Session, call: Call) -> dict:
    """Is the stored file exactly as FastCC saved it? (SHA-256 of the file now vs when it was processed.)"""
    r = db.scalar(select(Recording).where(Recording.call_id == call.id))
    p = path_of(call)
    if not r or not r.sha256 or not p:
        return {"state": "unknown", "text": "Not checked: the recording hasn't been processed yet."}
    now = hashlib.sha256(p.read_bytes()).hexdigest()
    ok = hmac.compare_digest(now, r.sha256)
    return {"state": "ok" if ok else "changed", "sha256": r.sha256,
            "text": "Unchanged since the call: the file's fingerprint matches." if ok else
                    "WARNING: the file has changed since FastCC saved it. Treat this recording as unreliable and tell compliance."}


# ------------------------------------------------------------------ after the call: compress, encrypt, fingerprint, waveform
def _ffmpeg(args: list[str], data: bytes | None = None, timeout: int = 120) -> bytes:
    r = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", *args], input=data, capture_output=True, timeout=timeout)
    if r.returncode:
        raise RuntimeError((r.stderr or b"ffmpeg failed").decode(errors="replace")[-300:])
    return r.stdout


def _probe(path: Path) -> tuple[int, float]:
    """(channels, seconds) of a WAV, read from its header."""
    import wave
    try:
        with wave.open(str(path)) as w:
            return w.getnchannels(), w.getnframes() / float(w.getframerate() or 8000)
    except (wave.Error, EOFError):
        return 1, 0.0


def peaks(path: Path, channels: int, buckets: int = 600) -> dict:
    """Loudness per slice for the player's waveform: {"customer": [...], "agent": [...]} (0-100), or {"mix": [...]}."""
    import array
    pcm = _ffmpeg(["-i", str(path), "-f", "s16le", "-acodec", "pcm_s16le", "-ar", "8000", "-ac", str(channels), "-"])
    a = array.array("h")
    a.frombytes(pcm[: len(pcm) // 2 * 2])
    names = ["customer", "agent"] if channels == 2 else ["mix"]
    out = {}
    for ci, name in enumerate(names):
        ch = a[ci::channels]
        if not ch:
            out[name] = []
            continue
        step = max(1, len(ch) // buckets)
        vals = []
        for i in range(0, len(ch), step):
            seg = ch[i:i + step]
            vals.append(max(abs(min(seg)), abs(max(seg))))
        top = max(vals) or 1
        out[name] = [round(100 * v / top) for v in vals[:buckets]]
    return out


def process(db: Session, call: Call) -> Recording:
    """Turn the phone server's WAV into the kept recording. Idempotent; the WAV is removed only once the new file is written."""
    cfg = settings_store.get(db, "recordings")
    r = db.scalar(select(Recording).where(Recording.call_id == call.id))
    if r is None:
        r = Recording(call_id=call.id, file=call.recording, original=call.recording, transcript_status="pending" if cfg.get("transcribe", True) else "off")
        db.add(r)
    src = path_of(call)
    if not src:
        r.error = "The phone server's file isn't in the recordings folder."
        return r
    if src.suffix.lower() not in (".wav", ".raw"):         # already processed
        return r
    raw = src.read_bytes()
    r.audio_sha256 = hashlib.sha256(raw).hexdigest()
    stereo_raw = src.suffix.lower() == ".raw"
    if stereo_raw:                                         # MixMonitor option D: interleaved 16-bit 8 kHz stereo, no header
        wav = src.with_suffix(".wav")
        _ffmpeg(["-y", "-f", "s16le", "-ar", "8000", "-ac", "2", "-i", str(src), "-c:a", "pcm_s16le", str(wav)])
        raw_src, src = src, wav
        raw = src.read_bytes()
    r.channels, r.seconds = _probe(src)
    try:
        r.peaks = peaks(src, r.channels)
    except Exception as e:  # noqa: BLE001
        log.warning("waveform for %s: %s", call.recording, e)
    data, rel = raw, call.recording[:-4] + ".wav" if stereo_raw else call.recording
    if cfg.get("compress", True):
        try:
            data = _ffmpeg(["-i", str(src), "-codec:a", "libmp3lame", "-b:a", "32k" if r.channels == 2 else "16k", "-f", "mp3", "-"])
            rel = rel[:-4] + ".mp3"
        except Exception as e:  # noqa: BLE001 - keep the WAV rather than lose the call
            log.warning("compressing %s: %s", call.recording, e)
            data, rel = raw, call.recording[:-4] + ".wav" if stereo_raw else call.recording
    if cfg.get("encrypt", True):
        data, rel = encrypt(data), rel + ".enc"
    dst = folder() / rel
    tmp = dst.with_name(dst.name + ".part")
    tmp.write_bytes(data)
    os.replace(tmp, dst)
    r.file, r.fmt, r.encrypted = rel, "mp3" if ".mp3" in rel else "wav", rel.endswith(".enc")
    r.bytes, r.sha256, r.processed_at, r.error = len(data), hashlib.sha256(data).hexdigest(), datetime.utcnow(), None
    call.recording = rel
    for f in ([src, raw_src] if stereo_raw else [src]):
        if f.resolve() != dst.resolve():
            try:
                f.unlink()
            except OSError as e:
                log.warning("could not remove %s: %s", f, e)
    return r


def process_pending(db: Session, now: datetime | None = None, most: int = 50) -> dict:
    """Every minute: recordings of calls that ended (a minute ago, so the phone server has closed the file)."""
    before = (now or datetime.utcnow()) - timedelta(minutes=1)
    done = failed = 0
    q = (select(Call).outerjoin(Recording, Recording.call_id == Call.id)
         .where(Call.recording.is_not(None), Call.recording_purged_at.is_(None), (Call.recording.like("%.wav") | Call.recording.like("%.raw")), Recording.id.is_(None) | Recording.processed_at.is_(None),
                Call.started_at <= before).order_by(Call.started_at).limit(most))
    for c in db.scalars(q):
        try:
            r = process(db, c)
            done += 1 if r.processed_at else 0
        except Exception as e:  # noqa: BLE001
            failed += 1
            log.exception("processing recording of call %s", c.id)
            from . import problems
            problems.record(db, "REC-PROCESS", f"call {c.external_id}: {type(e).__name__}: {str(e)[:200]}")
    return {"processed": done, "failed": failed}


# ------------------------------------------------------------------ transcripts (when a speech service is connected)
def transcribe_pending(db: Session, most: int = 5) -> dict:
    from . import speech
    out = {"done": 0, "skipped": 0}
    for r in db.scalars(select(Recording).where(Recording.transcript_status == "pending", Recording.processed_at.is_not(None)).limit(most)):
        c = db.get(Call, r.call_id)
        got = audio_bytes(c) if c else None
        if not got:
            r.transcript_status = "failed"
            continue
        lang = (c.language or "English")
        segs = []
        try:
            with tempfile.TemporaryDirectory() as td:
                src = Path(td) / ("a.mp3" if got[1] == "audio/mpeg" else "a.wav")
                src.write_bytes(got[0])
                names = ["customer", "agent"] if r.channels == 2 else ["call"]
                for ci, who in enumerate(names):
                    pcm_args = ["-i", str(src), "-af", f"pan=mono|c0=c{ci}" if r.channels == 2 else "anull", "-ar", "8000", "-ac", "1"]
                    chunk = 15
                    t = 0.0
                    while t < max(r.seconds, 1):
                        wav = _ffmpeg(["-ss", str(t), "-t", str(chunk), *pcm_args, "-f", "wav", "-"])
                        if len(wav) > 2000:
                            res = speech.stt(db, wav, lang)
                            text = (res.get("text") or "").strip()
                            if text:
                                segs.append({"who": who, "start": round(t, 1), "end": round(min(t + chunk, r.seconds), 1), "text": text[:2000]})
                        t += chunk
        except speech.SpeechNotConnected:
            r.transcript_status = "needs_speech"
            out["skipped"] += 1
            continue
        except Exception as e:  # noqa: BLE001
            log.warning("transcript of call %s: %s", r.call_id, e)
            r.transcript_status = "failed"
            continue
        segs.sort(key=lambda x: (x["start"], x["who"] != "customer"))
        r.transcript, r.transcript_text = segs, " ".join(x["text"] for x in segs)[:100000]
        r.transcript_status = "done"
        out["done"] += 1
    return out


# ------------------------------------------------------------------ pause / resume while card details are given
def current_call(db: Session, user: User) -> LiveCall | None:
    return db.scalar(select(LiveCall).where(LiveCall.agent_id == user.id, LiveCall.state.in_(("talking", "dialing"))).order_by(LiveCall.updated_at.desc()))


def open_pause(db: Session, uid: str) -> RecordingPause | None:
    return db.scalar(select(RecordingPause).where(RecordingPause.call_uid == uid, RecordingPause.ended_at.is_(None)))


async def _mute(uid: str, on: bool) -> None:
    """Mute (or unmute) the recording of the call: MixMonitorMute on the channel that records it (the caller's channel for
    incoming calls, the agent's for outgoing ones). The phone system user may use Status and MixMonitorMute ("call")."""
    from . import ami
    chans = await ami.action_list({"Action": "Status"})
    ch = next((c.get("Channel") for c in chans if c.get("Uniqueid") == uid), None) \
        or next((c.get("Channel") for c in chans if c.get("Linkedid") == uid and (c.get("Channel") or "").startswith("PJSIP/trunk")), None)
    if not ch:
        raise ami.AmiError("The call isn't on the phone system any more.")
    rsp = await ami.action({"Action": "MixMonitorMute", "Channel": ch, "Direction": "both", "State": "1" if on else "0"})
    if rsp.get("Response") != "Success":
        raise ami.AmiError(rsp.get("Message") or "The phone system couldn't pause the recording.")


async def pause(db: Session, user: User, reason: str = "") -> dict:
    lc = current_call(db, user)
    if not lc:
        raise ValueError("You're not on a call.")
    if open_pause(db, lc.uniqueid):
        return status(db, user)
    await _mute(lc.uniqueid, True)
    now = datetime.utcnow()
    off = (now - lc.answered_at).total_seconds() if lc.answered_at else None     # recordings start when the call is answered
    db.add(RecordingPause(call_uid=lc.uniqueid, by=user.full_name or user.username, reason=(reason or "Card or security details")[:80], started_at=now, offset_s=off))
    db.flush()
    return status(db, user)


async def resume(db: Session, user: User | None, uid: str | None = None, why: str | None = None) -> dict:
    lc = current_call(db, user) if user and not uid else None
    uid = uid or (lc.uniqueid if lc else None)
    p = open_pause(db, uid) if uid else None
    if not p:
        return status(db, user) if user else {}
    try:
        await _mute(uid, False)
    except Exception as e:  # noqa: BLE001 - the call may have ended; the pause still ends
        log.info("resume %s: %s", uid, e)
    p.ended_at, p.ended_by = datetime.utcnow(), why or (user.full_name or user.username if user else "auto")
    db.flush()
    return status(db, user) if user else {}


def status(db: Session, user: User) -> dict:
    lc = current_call(db, user)
    if not lc:
        return {"on_call": False}
    p = open_pause(db, lc.uniqueid)
    rec_on = settings_store.get(db, "recordings")
    lim = int(rec_on.get("pause_auto_resume_min") or 3)
    return {"on_call": True, "paused": bool(p), "since": p.started_at.isoformat() + "Z" if p else None, "auto_resume_min": lim}


async def auto_resume(db: Session, now: datetime | None = None) -> int:
    """Pauses past the time limit resume by themselves, so a forgotten pause never leaves a call unrecorded."""
    lim = int(settings_store.get(db, "recordings").get("pause_auto_resume_min") or 3)
    cutoff = (now or datetime.utcnow()) - timedelta(minutes=lim)
    n = 0
    for p in db.scalars(select(RecordingPause).where(RecordingPause.ended_at.is_(None), RecordingPause.started_at < cutoff)):
        live = db.get(LiveCall, p.call_uid)
        if live:
            try:
                await _mute(p.call_uid, False)
            except Exception as e:  # noqa: BLE001
                log.info("auto resume %s: %s", p.call_uid, e)
        p.ended_at, p.ended_by = datetime.utcnow(), "auto (time limit)" if live else "call ended"
        n += 1
    return n


def pauses_for(db: Session, call: Call) -> list[dict]:
    """Paused spans as seconds from the start of the recording, for the player."""
    if not call.external_id:
        return []
    out = []
    for p in db.scalars(select(RecordingPause).where(RecordingPause.call_uid == call.external_id).order_by(RecordingPause.started_at)):
        if p.offset_s is not None:
            start = max(0.0, p.offset_s)
            end = start + (p.ended_at - p.started_at).total_seconds() if p.ended_at else None
        else:
            start = max(0.0, (p.started_at - call.started_at).total_seconds())
            end = (p.ended_at - call.started_at).total_seconds() if p.ended_at else None
        out.append({"start": round(start, 1), "end": round(end, 1) if end is not None else None, "by": p.by, "reason": p.reason, "ended_by": p.ended_by})
    return out
