"""Speech-to-text and text-to-speech, routed per language (settings "speech").

Route values:
  azure:<locale or voice>  Microsoft Azure Speech REST (needs CC_AZURE_SPEECH_KEY and azure_region). Azure lists Amharic (am-ET)
                           speech-to-text and Amharic neural voices (am-ET-MekdesNeural, am-ET-AmehaNeural), plus English, Arabic, French.
  http:<code>              Any provider behind a small bridge with this contract (e.g. a local Ethiopian speech provider for
                           Afaan Oromo and Tigrinya, which the big clouds cover poorly or not at all):
                             POST <http_url>/stt {"language", "audio_base64" (WAV), "sample_rate"} -> {"text", "confidence"}
                             POST <http_url>/tts {"language", "voice", "text"} -> WAV bytes
                           Bearer token: CC_SPEECH_HTTP_TOKEN.
  recorded                 Text-to-speech only: play the studio recordings of the IVR prompts; free text can't be spoken, so the
                           AI voice agent hands callers in this language to a person.
  none                     Not available.
Telephone audio: 8 kHz, 16-bit mono PCM WAV in and out.
"""
from __future__ import annotations

import base64
import os
from xml.sax.saxutils import escape

import httpx
from sqlalchemy.orm import Session

from . import problems, settings_store


class SpeechNotConnected(Exception):
    pass


def cfg(db: Session) -> dict:
    return settings_store.get(db, "speech")


def _route(db: Session, language: str, kind: str) -> tuple[str, str]:
    r = (cfg(db)["routes"].get(language) or {}).get(kind, "none")
    kind_, _, arg = r.partition(":")
    return kind_, arg


def _ready(db: Session, provider: str) -> str | None:
    c = cfg(db)
    if provider == "azure":
        if not _key(db, "azure_key") or not c["azure_region"]:
            return "Azure Speech needs its key and region (System settings › Integrations › Speech)"
    elif provider == "http":
        if not c["http_url"]:
            return "The speech bridge needs http_url"
    elif provider == "recorded":
        return None
    else:
        return "No speech provider for this language"
    return None


def status(db: Session) -> list[dict]:
    """One row per language: what each direction uses and whether it can work right now."""
    out = []
    for lang, r in cfg(db)["routes"].items():
        row = {"language": lang}
        for kind in ("stt", "tts"):
            p, arg = (r.get(kind) or "none").partition(":")[::2]
            problem = _ready(db, p)
            row[kind] = {"route": r.get(kind, "none"), "ready": problem is None and p != "none", "problem": problem}
        row["ai_voice_agent"] = row["stt"]["ready"] and row["tts"]["ready"] and not r.get("tts", "").startswith("recorded")
        out.append(row)
    return out


def stt(db: Session, audio_wav: bytes, language: str, client: httpx.Client | None = None, sample_rate: int = 8000) -> dict:
    p, arg = _route(db, language, "stt")
    problem = _ready(db, p) if p != "recorded" else "Recordings can't be used for speech-to-text"
    if problem or p == "none":
        raise SpeechNotConnected(f"Speech-to-text for {language}: {problem or 'not available'}")
    c = cfg(db)
    own = client is None
    client = client or httpx.Client(timeout=float(c["timeout_seconds"]))
    try:
        if p == "azure":
            r = client.post(f"https://{c['azure_region']}.stt.speech.microsoft.com/speech/recognition/conversation/cognitiveservices/v1",
                            params={"language": arg, "format": "detailed"}, content=audio_wav,
                            headers={"Ocp-Apim-Subscription-Key": _key(db, "azure_key"),
                                     "Content-Type": f"audio/wav; codecs=audio/pcm; samplerate={sample_rate}", "Accept": "application/json"})
            r.raise_for_status()
            j = r.json()
            if j.get("RecognitionStatus") != "Success":
                return {"text": "", "confidence": 0.0, "provider": "azure", "status": j.get("RecognitionStatus")}
            best = (j.get("NBest") or [{}])[0]
            return {"text": best.get("Display") or j.get("DisplayText", ""), "confidence": float(best.get("Confidence", 0)), "provider": "azure", "status": "Success"}
        r = client.post(c["http_url"].rstrip("/") + "/stt", json={"language": arg, "audio_base64": base64.b64encode(audio_wav).decode(), "sample_rate": sample_rate},
                        headers=_bearer(db))
        r.raise_for_status()
        j = r.json()
        return {"text": str(j.get("text", "")), "confidence": float(j.get("confidence", 0)), "provider": "http", "status": "Success"}
    except (httpx.HTTPError, ValueError) as e:
        problems.record(db, problems.http_code("speech", problems.status_of(e)), f"speech-to-text {language}: {type(e).__name__} {str(e)[:200]}")
        raise SpeechNotConnected(f"Speech-to-text for {language} failed: {type(e).__name__}")
    finally:
        if own:
            client.close()


def tts(db: Session, text: str, language: str, client: httpx.Client | None = None) -> dict:
    p, arg = _route(db, language, "tts")
    if p == "recorded":
        raise SpeechNotConnected(f"{language} has studio recordings only: free text can't be spoken")
    problem = _ready(db, p)
    if problem or p == "none":
        raise SpeechNotConnected(f"Text-to-speech for {language}: {problem or 'not available'}")
    c = cfg(db)
    own = client is None
    client = client or httpx.Client(timeout=float(c["timeout_seconds"]))
    try:
        if p == "azure":
            locale = "-".join(arg.split("-")[:2])
            ssml = f"<speak version='1.0' xml:lang='{locale}'><voice name='{escape(arg)}'>{escape(text)}</voice></speak>"
            r = client.post(f"https://{c['azure_region']}.tts.speech.microsoft.com/cognitiveservices/v1", content=ssml.encode(),
                            headers={"Ocp-Apim-Subscription-Key": _key(db, "azure_key"), "Content-Type": "application/ssml+xml",
                                     "X-Microsoft-OutputFormat": "riff-8khz-16bit-mono-pcm", "User-Agent": "fastpay-contact-center"})
        else:
            r = client.post(c["http_url"].rstrip("/") + "/tts", json={"language": arg.split(":")[0], "voice": arg, "text": text}, headers=_bearer(db))
        r.raise_for_status()
        return {"audio": r.content, "format": "wav-8k-pcm16", "provider": p}
    except httpx.HTTPError as e:
        problems.record(db, problems.http_code("speech", problems.status_of(e)), f"text-to-speech {language}: {type(e).__name__} {str(e)[:200]}")
        raise SpeechNotConnected(f"Text-to-speech for {language} failed: {type(e).__name__}")
    finally:
        if own:
            client.close()


def _key(db: Session, field: str) -> str:
    from .integrations import secret      # 8.5: sealed in System settings › Integrations › Speech; app.env as fallback
    return secret(db, "speech", field)


def _bearer(db: Session) -> dict:
    tok = _key(db, "http_token")
    return {"Authorization": f"Bearer {tok}"} if tok else {}
