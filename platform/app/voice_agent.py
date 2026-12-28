"""AI voice agent (Phase 2): answers calls the IVR routes to the AI, in the caller's language, and hands over to a person when it should.

How a call reaches it
  The FastAGI IVR creates a VoiceSession (id = a UUID) and sets IVR_AI_UUID. The dialplan then runs
      AudioSocket(${IVR_AI_UUID}, <app server>:9093)
  Asterisk streams the caller's audio here (8 kHz 16-bit mono, 20 ms frames) and plays back what we send.
  When we close the socket the dialplan continues with AGI(.../fastpay-ai-after), which reads our decision
  (AI_ROUTE human|end, AI_QUEUE, AI_PRIORITY) and queues the caller for a person if needed.

Each turn: wait for the caller to stop talking -> speech-to-text -> fixed rules that never depend on the AI
(fraud, asks for a person, not understood twice, too long, not verified) -> Claude, grounded on FACTS from FastPay systems and
approved KNOWLEDGE -> text-to-speech. Personal data is shown to the AI only as the AI settings allow (masked by default).
Every call ends in the supervisors' "AI calls to review" queue.

Run: python -m app.voice_agent   (port CC_VOICE_AGENT_PORT, default 9093). Only the PBX may reach it (see infra/firewall).
"""
from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import struct
import uuid
import wave
from datetime import date, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import ai, knowledge, settings_store, speech, telephony
from .ivr import FACE_OF, _adapter
from .models import Customer, TransferSnapshot, VoiceSession

log = logging.getLogger("cc_voice_agent")

# What callers may hear about a transfer: the approved, customer-facing message only.
SAY_STATUS = {"in_progress": "Your latest transfer is on its way and is being credited to the recipient.",
              "under_review": "Your latest transfer is going through a standard check. You'll get a message when it's complete.",
              "paid": "Your latest transfer has been paid to the recipient.",
              "unsuccessful": "Your latest transfer couldn't be completed. A colleague can help with the next steps.",
              "reversed": "Your latest transfer was returned. A colleague can help with the next steps.",
              "cancelled": "Your latest transfer was cancelled."}
NEEDS_PERSON_AFTER = {"unsuccessful", "reversed"}
# Fixed English lines (the AI writes everything else in the caller's language). Translations: same route as the IVR prompts.
LINES = {"greeting": "Hello, you're speaking with FastPay's virtual assistant. You can say 'agent' at any time to speak to a person. How can I help?",
         "repeat": "Sorry, I didn't catch that. Could you say it again?",
         "ask_dob": "Before I look at your account, please tell me your date of birth.",
         "dob_wrong": "That doesn't match our records. Please say your date of birth again, for example the twelfth of March nineteen ninety.",
         "verified": "Thank you, you're verified.",
         "to_person": "I'm connecting you to a colleague now. Please stay on the line.",
         "to_fraud": "Thank you for telling us. I'm connecting you to our fraud team straight away. Please don't share any codes with anyone.",
         "bye": "Thank you for calling FastPay. Goodbye."}
PERSON = re.compile(r"\b(agent|human|person|operator|representative|someone|somebody|real person)\b|ሰው|ኦፕሬተር|nama|namoo|ሰብ", re.I)
FRAUD = re.compile(r"\b(fraud|scam|stolen|hack(ed)?|code|pin|password|otp|pretend(ing)?|impersonat\w*|someone called)\b", re.I)
COMPLAINT = re.compile(r"\b(complain(t)?|unacceptable|angry|lawyer|regulator|report you)\b", re.I)
STATUS_Q = re.compile(r"\b(transfer|money|sent|send|arriv\w*|receiv\w*|status|where is|delay\w*|paid)\b|ገንዘብ|ማስተላለፍ|maallaq|qarshii", re.I)
MONTHS = {m: i for i, m in enumerate(["january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december"], 1)}


# ------------------------------------------------------------------ can it talk in this language?
def readiness(db: Session, language: str, live: bool = True) -> str | None:
    """None if the agent can hold a conversation in `language`, else the reason a person must take the call."""
    rows = {r["language"]: r for r in speech.status(db)}
    r = rows.get(language)
    if not r:
        return f"No speech route for {language}"
    if live and not r["ai_voice_agent"]:
        return f"Speech for {language} isn't ready ({r['stt'].get('problem') or r['tts'].get('problem') or 'recordings only'})"
    prov = settings_store.get(db, "ai")["provider"]
    if live and prov != "anthropic":
        return "The AI provider is the test stand-in (not AI): real calls go to people"
    if not settings_store.get(db, "ai")["features"].get("voice_agent", True):
        return "The AI voice agent is switched off in AI settings"
    return None


# ------------------------------------------------------------------ dialogue engine (transport-independent)
def create(db: Session, language: str, customer_id: str | None = None, intent: str | None = None, ivr_session_id: str | None = None,
           call_id: str | None = None, test: bool = False, user: str | None = None) -> VoiceSession:
    s = VoiceSession(id=str(uuid.uuid4()), language=language, customer_id=customer_id, intent=intent, ivr_session_id=ivr_session_id,
                     call_external_id=call_id, test=test, created_by=user, state={"verified": False, "dob_tries": 0, "low_conf": 0, "turns": 0}, transcript=[])
    db.add(s)
    db.flush()
    return s


def _say(s: VoiceSession, who: str, text: str):
    s.transcript = list(s.transcript or []) + [{"who": who, "text": text, "t": datetime.utcnow().isoformat(timespec="seconds")}]


def _handover(db: Session, s: VoiceSession, reason: str, fraud: bool = False) -> str:
    s.status, s.outcome, s.handover_reason = "handover", "to_person", reason[:200]
    s.queue = "FRAUD" if fraud else f"CS-{s.language.split()[0]}"
    s.priority = 10 if fraud else 5
    line = LINES["to_fraud"] if fraud else LINES["to_person"]
    _say(s, "agent", line)
    return line


def opening(db: Session, s: VoiceSession, live: bool = True) -> str | None:
    from . import ai_safety
    on, off_why = ai_safety.channel_on(db, "voice")        # 8.6: kill switch and the voice channel switch
    why = readiness(db, s.language, live=live) or (None if on else off_why)
    if why:
        s.status, s.outcome, s.handover_reason = "handover", "not_available", why[:200]
        s.queue, s.priority = f"CS-{s.language.split()[0]}", 5
        _say(s, "system", f"AI voice agent not available: {why}. Sent to a person.")
        return None
    _say(s, "agent", LINES["greeting"])
    return LINES["greeting"]


def _month(word: str) -> int:
    word = word.lower()
    return next((n for name, n in MONTHS.items() if len(word) >= 3 and name.startswith(word[:3])), 0)


def parse_dob(text: str) -> date | None:
    """'12 March 1990', 'March 12th, 1990', '1990-03-12', '12/03/1990' (day first). None if no date is found."""
    t = text.lower().replace(",", " ")
    y = mo = d = None
    if m := re.search(r"\b(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})\b", t):
        y, mo, d = map(int, m.groups())
    elif m := re.search(r"\b(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})\b", t):
        d, mo, y = map(int, m.groups())
    elif m := re.search(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?([a-z]+)\s+(\d{4})\b", t):
        d, mo, y = int(m.group(1)), _month(m.group(2)), int(m.group(3))
    elif m := re.search(r"\b([a-z]+)\s+(\d{1,2})(?:st|nd|rd|th)?\s+(\d{4})\b", t):
        mo, d, y = _month(m.group(1)), int(m.group(2)), int(m.group(3))
    try:
        return date(y, mo, d) if y else None
    except (ValueError, TypeError):
        return None


def _facts(db: Session, s: VoiceSession) -> list[dict]:
    """What the agent may tell this caller: only after verification, only customer-facing statuses."""
    if not s.customer_id or not s.state.get("verified"):
        return [{"id": "F-verify", "text": "The caller is not verified yet: don't share any account or transfer information."}]
    out = []
    t = db.scalar(select(TransferSnapshot).where(TransferSnapshot.customer_id == s.customer_id).order_by(TransferSnapshot.created_at.desc()).limit(1))
    if t:
        face = FACE_OF.get(t.status, "in_progress")
        code, d = _adapter(f"/v1/transactions/{t.ref}", 3)
        if code == 200 and d.get("customerFacingStatus"):
            face = d["customerFacingStatus"]
        out.append({"id": "F-latest", "text": SAY_STATUS.get(face, SAY_STATUS["in_progress"]) + (f" It was sent on {t.created_at:%d %B}." if t.created_at else "")})
        s.state = {**s.state, "last_face": face}
    else:
        out.append({"id": "F-latest", "text": "There's no recent transfer on this account."})
    return out


def turn(db: Session, s: VoiceSession, said: str, confidence: float = 1.0, user: str = "voice-agent") -> dict:
    """One caller turn. Returns {"say": text, "done": bool}. Fixed rules run before the AI and can't be overridden by it."""
    if s.status != "active":
        return {"say": "", "done": True}
    cfg = settings_store.get(db, "speech")["voice_agent"]
    said = (said or "").strip()
    st = dict(s.state)
    st["turns"] = st.get("turns", 0) + 1
    s.state = st
    if said:
        _say(s, "caller", said)
    # 1) not understood
    if not said or confidence < float(cfg["min_confidence"]):
        st["low_conf"] = st.get("low_conf", 0) + 1
        s.state = st
        if st["low_conf"] >= 2:
            return {"say": _handover(db, s, "Couldn't understand the caller twice"), "done": True}
        _say(s, "agent", LINES["repeat"])
        return {"say": LINES["repeat"], "done": False}
    st["low_conf"] = 0
    # 2) rules that always win
    if FRAUD.search(said):
        s.intent = "Report fraud"
        return {"say": _handover(db, s, "Possible fraud or shared code: a person must handle it", fraud=True), "done": True}
    if PERSON.search(said):
        s.intent = s.intent or "Agent request"
        return {"say": _handover(db, s, "Caller asked for a person"), "done": True}
    if COMPLAINT.search(said):
        s.intent = "Complaint"
        return {"say": _handover(db, s, "Complaint: a person should handle it"), "done": True}
    if st["turns"] > int(cfg["max_turns"]):
        return {"say": _handover(db, s, "Conversation too long without resolution"), "done": True}
    # 3) verification before any account information
    if st.get("awaiting_dob"):
        c = db.get(Customer, s.customer_id) if s.customer_id else None
        dob = parse_dob(said)
        if c and c.date_of_birth and dob == c.date_of_birth:
            st.update(verified=True, awaiting_dob=False)
            s.state = st
            said = st.get("pending_question") or said
            prefix = LINES["verified"] + " "
        else:
            st["dob_tries"] = st.get("dob_tries", 0) + 1
            s.state = st
            if st["dob_tries"] >= 2:
                return {"say": _handover(db, s, "Caller couldn't be verified"), "done": True}
            _say(s, "agent", LINES["dob_wrong"])
            return {"say": LINES["dob_wrong"], "done": False}
    else:
        prefix = ""
        if STATUS_Q.search(said) and not st.get("verified"):
            if not s.customer_id:
                return {"say": _handover(db, s, "Phone number not linked to a customer: needs a person to identify the caller"), "done": True}
            st.update(awaiting_dob=True, pending_question=said)
            s.state = st
            s.intent = s.intent or "Transaction status"
            _say(s, "agent", LINES["ask_dob"])
            return {"say": LINES["ask_dob"], "done": False}
    # 4) the AI answers, grounded
    facts = _facts(db, s)
    kn = [{"id": h["id"], "text": h["text"]} for h in knowledge.search(db, said, "agent", 3)]
    payload = {"LANGUAGE": s.language, "TRANSCRIPT": [{"who": x["who"], "text": x["text"]} for x in (s.transcript or [])[-8:] if x["who"] != "system"],
               "FACTS": facts, "KNOWLEDGE": kn}
    try:
        out = ai.run(db, user, "voice_turn_v1", payload)
    except ai.AiError as e:
        return {"say": _handover(db, s, f"AI unavailable: {str(e)[:120]}"), "done": True}
    reply = (out.get("reply") or "").strip()
    s.intent = out.get("intent") or s.intent
    from . import ai_safety
    bad = ai_safety.check_reply(db, reply)                  # 8.6: the same safety rules as in messages
    if bad:
        ai_safety.event(db, "blocked", "voice", "; ".join(bad))
        return {"say": _handover(db, s, "AI reply stopped by the safety rules: " + "; ".join(bad)), "done": True}
    if out.get("action") == "handover" or not reply:
        return {"say": _handover(db, s, out.get("handover_reason") or "The AI couldn't help from approved information"), "done": True}
    if st.get("last_face") in NEEDS_PERSON_AFTER:
        _say(s, "agent", prefix + reply)
        return {"say": prefix + reply + " " + _handover(db, s, "Transfer unsuccessful or returned: next steps need a person"), "done": True}
    reply = prefix + reply
    _say(s, "agent", reply)
    if out.get("action") == "end":
        s.status, s.outcome = "ended", "resolved"
        return {"say": reply, "done": True}
    return {"say": reply, "done": False}


def finish(db: Session, s: VoiceSession, hung_up: bool = False) -> None:
    """Close the session: summary, call record for reports and the supervisors' review queue (real calls only)."""
    if s.ended_at:
        return
    if hung_up and s.status == "active":
        s.status, s.outcome = "ended", "hung_up"
    s.ended_at = datetime.utcnow()
    if s.test or s.outcome == "not_available":
        return  # tests stay out of reports; if the AI never spoke, the phone system's own call event records the person who took it
    lines = [{"who": x["who"], "text": x["text"]} for x in s.transcript or [] if x["who"] != "system"]
    summary = None
    if lines:
        try:
            summary = ai.run(db, "voice-agent", "summary_v1", {"TRANSCRIPT": lines}).get("summary")
        except ai.AiError:
            summary = None
    if summary:      # 8.5: the agent who takes the call over sees it on the ringing call (caller check)
        s.state = {**(s.state or {}), "summary": summary[:600]}
    started = s.started_at.isoformat() + "Z"
    telephony.ingest_call_event(db, {
        "external_id": s.call_external_id or s.id, "started_at": started, "language": s.language, "queue": s.queue or f"CS-{s.language.split()[0]}",
        "intent": s.intent or "Unknown", "handled_by": "ai_then_human" if s.status == "handover" and s.outcome == "to_person" else "ai",
        "disposition": {"resolved": "resolved", "to_person": "transferred", "hung_up": "abandoned", "not_available": "transferred"}.get(s.outcome or "", "resolved"),
        "handle_s": int((s.ended_at - s.started_at).total_seconds()), "transcript": "\n".join(f"{x['who']}: {x['text']}" for x in lines)[:20000],
        "summary": summary or (s.handover_reason or "AI voice agent call"), "first_contact_resolved": s.outcome == "resolved"})


# ------------------------------------------------------------------ audio: Asterisk AudioSocket
KIND_HANGUP, KIND_UUID, KIND_AUDIO, KIND_ERROR = 0x00, 0x01, 0x10, 0xFF
FRAME = 320  # 20 ms of 8 kHz 16-bit mono


def wav_bytes(pcm: bytes, rate: int = 8000) -> bytes:
    b = io.BytesIO()
    with wave.open(b, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return b.getvalue()


def pcm_of(wav: bytes) -> bytes:
    try:
        with wave.open(io.BytesIO(wav)) as w:
            return w.readframes(w.getnframes())
    except wave.Error:
        return wav  # already raw PCM


def rms(frame: bytes) -> float:
    n = len(frame) // 2
    if not n:
        return 0.0
    s = struct.unpack(f"<{n}h", frame[: n * 2])
    return (sum(x * x for x in s) / n) ** 0.5


async def _read_frame(r: asyncio.StreamReader) -> tuple[int, bytes]:
    hdr = await r.readexactly(3)
    kind, ln = hdr[0], struct.unpack(">H", hdr[1:])[0]
    return kind, (await r.readexactly(ln)) if ln else b""


async def _send_audio(w: asyncio.StreamWriter, pcm: bytes, pace: float = 0.02):
    for i in range(0, len(pcm), FRAME):
        chunk = pcm[i:i + FRAME].ljust(FRAME, b"\x00")
        w.write(bytes([KIND_AUDIO]) + struct.pack(">H", len(chunk)) + chunk)
        await w.drain()
        if pace:
            await asyncio.sleep(pace)


async def _listen(r: asyncio.StreamReader, cfg: dict, threshold: float = 500.0) -> bytes | None:
    """Collect one utterance: starts when sound is heard, ends after `silence_ms` of quiet. None if the caller hung up."""
    voiced, quiet, buf, waited = 0, 0, bytearray(), 0
    max_frames = int(cfg["max_utterance_seconds"]) * 50
    quiet_end = max(1, int(cfg["silence_ms"]) // 20)
    while True:
        kind, data = await _read_frame(r)
        if kind == KIND_HANGUP:
            return None
        if kind != KIND_AUDIO:
            continue
        loud = rms(data) > threshold
        if not buf:
            waited += 1
            if loud:
                voiced += 1
                if voiced >= 3:
                    buf.extend(data)
            else:
                voiced = 0
            if waited >= int(cfg["no_speech_seconds"]) * 50:
                return b""
            continue
        buf.extend(data)
        quiet = 0 if loud else quiet + 1
        if quiet >= quiet_end or len(buf) // FRAME >= max_frames:
            return bytes(buf)


def _db_call(fn, *a, **kw):
    from . import db as dbm
    with dbm._Session() as db:
        out = fn(db, *a, **kw)
        db.commit()
        return out


def _load(db: Session, sid: str):
    s = db.get(VoiceSession, sid)
    return (s.id, s.language, s.status) if s else None


def _open(db: Session, sid: str):
    return opening(db, db.get(VoiceSession, sid))


def _turn(db: Session, sid: str, text: str, conf: float):
    return turn(db, db.get(VoiceSession, sid), text, conf)


def _finish(db: Session, sid: str, hung_up: bool):
    finish(db, db.get(VoiceSession, sid), hung_up)


def _stt(db: Session, pcm: bytes, language: str):
    return speech.stt(db, wav_bytes(pcm), language)


def _tts(db: Session, text: str, language: str):
    return pcm_of(speech.tts(db, text, language)["audio"])


async def handle(r: asyncio.StreamReader, w: asyncio.StreamWriter, pace: float = 0.02):
    sid, hung_up = None, False
    try:
        kind, data = await asyncio.wait_for(_read_frame(r), 10)
        if kind != KIND_UUID or len(data) != 16:
            return
        sid = str(uuid.UUID(bytes=data))
        found = await asyncio.to_thread(_db_call, _load, sid)
        if not found:
            log.warning("Unknown voice session %s", sid)
            sid = None
            return
        _, language, _ = found
        cfg = await asyncio.to_thread(lambda: _db_call(lambda db: settings_store.get(db, "speech")["voice_agent"]))
        say = await asyncio.to_thread(_db_call, _open, sid)
        done = say is None
        while True:
            if say:
                try:
                    pcm = await asyncio.to_thread(_db_call, _tts, say, language)
                    await _send_audio(w, pcm, pace)
                except speech.SpeechNotConnected as e:
                    await asyncio.to_thread(_db_call, lambda db: _handover(db, db.get(VoiceSession, sid), f"Speech failed: {e}"))
                    break
            if done:
                break
            heard = await _listen(r, cfg)
            if heard is None:
                hung_up = True
                break
            text, conf = "", 0.0
            if heard:
                try:
                    res = await asyncio.to_thread(_db_call, _stt, heard, language)
                    text, conf = res["text"], res["confidence"]
                except speech.SpeechNotConnected:
                    text, conf = "", 0.0
            out = await asyncio.to_thread(_db_call, _turn, sid, text, conf)
            say, done = out["say"], out["done"]
    except (asyncio.IncompleteReadError, ConnectionError, asyncio.TimeoutError):
        hung_up = True
    except Exception:
        log.exception("Voice agent error")
        if sid:  # never strand a caller
            await asyncio.to_thread(_db_call, lambda db: _handover(db, db.get(VoiceSession, sid), "Voice agent error"))
    finally:
        if sid:
            await asyncio.to_thread(_db_call, _finish, sid, hung_up)
        try:
            w.write(bytes([KIND_HANGUP, 0, 0]))
            await w.drain()
        except Exception:
            pass
        w.close()


async def serve(host: str = "0.0.0.0", port: int | None = None):
    from . import db as dbm
    dbm.engine()
    port = port or int(os.environ.get("CC_VOICE_AGENT_PORT", "9093"))
    server = await asyncio.start_server(handle, host, port)
    log.info("AI voice agent (AudioSocket) listening on %s:%s", host, port)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    asyncio.run(serve())
