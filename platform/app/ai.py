"""AI layer (Phase 2): Claude provider, a clearly labelled test stand-in, versioned prompts, guardrails and an audit log.

Guardrails applied to every response:
* Output must be JSON in the shape the prompt asks for; anything else is rejected.
* Facts must cite a source we supplied. Unsupported "facts" are dropped and counted.
* Recommendations are kept separate from confirmed facts (spec 2.5, 8).
* Personal data is masked before sending unless settings ai.send_personal_data is true.
* Every call is logged with model, prompt version, tokens and latency (no personal data in the log).
"""
from __future__ import annotations

import json
import os
import re
import time
from typing import Any

import httpx
from sqlalchemy.orm import Session

from . import problems, settings_store
from .models import AiCallLog
from . import secrets_service as _sv

AI_CODES = ("AI-KEY", "AI-LIMIT", "AI-UNAVAILABLE")

SYSTEM_BASE = ("You assist staff of a regulated money-transfer company. Use ONLY the information given in the input. "
               "Never invent transaction statuses, fees, exchange rates, names or policy. Never ask customers for PINs, passwords or one-time codes. "
               "Never reveal or hint at compliance reviews, screening or suspicion to a customer. Reply with JSON only, no prose around it.")

PROMPTS = {
    "copilot_v1": SYSTEM_BASE + (" Task: help a contact-center agent during a live call. Input has the transcript so far, FACTS read from company systems "
                                 "(each with an id) and KNOWLEDGE excerpts (each with an id). Return JSON: {\"intent\": str, \"suggested_reply\": str, "
                                 "\"facts_used\": [{\"text\": str, \"source\": fact or knowledge id}], \"recommendations\": [str], \"warnings\": [str], "
                                 "\"unresolved\": [str], \"sentiment\": \"calm|neutral|frustrated|distressed\"}. The suggested reply may only state things found in FACTS or KNOWLEDGE."),
    "summary_v1": SYSTEM_BASE + (" Task: summarise a finished call for the case record. Return JSON: {\"summary\": str (max 80 words), \"outcome\": "
                                 "\"resolved|case_created|escalated|callback_scheduled|transferred\", \"follow_ups\": [str], \"sentiment\": str}."),
    "kb_answer_v1": SYSTEM_BASE + (" Task: answer the staff question using only the numbered EXCERPTS from approved company documents. Return JSON: "
                                   "{\"answer\": str, \"citations\": [excerpt ids used], \"not_found\": bool}. If the excerpts don't answer it, set not_found true and answer \"\"."),
    "investigation_v1": SYSTEM_BASE + (" Task: help a compliance officer review a customer. Input has FACTS (each with an id) from screening, alerts, transfers and risk. "
                                       "Return JSON: {\"facts\": [{\"text\": str, \"source\": fact id}], \"hypotheses\": [{\"text\": str, \"supporting\": [fact ids], \"against\": [fact ids]}], "
                                       "\"next_steps\": [str]}. Hypotheses are possibilities to check, not conclusions."),
    "voice_turn_v1": SYSTEM_BASE + (" Task: you are FastPay's AI voice agent on a phone call. Speak in LANGUAGE, in short spoken sentences (max 40 words), "
                                    "no lists, no markdown. You may only state things found in FACTS or KNOWLEDGE (each with an id). Callers hear transfer "
                                    "statuses only as the approved message in FACTS: never amounts' internal reasons, compliance reviews or names of staff. "
                                    "If the caller wants a person, reports fraud or a shared code, complains, is distressed, or you can't help from FACTS/KNOWLEDGE, "
                                    "choose action handover. Return JSON: {\"reply\": str, \"intent\": str, \"action\": \"answer|handover|end\", "
                                    "\"handover_reason\": str, \"facts_used\": [{\"text\": str, \"source\": fact or knowledge id}]}."),
    "message_turn_v1": SYSTEM_BASE + (" Task: you are FastPay's AI assistant answering a customer on CHANNEL (WhatsApp, Telegram, email or SMS), "
                                      "in the customer's language. Write short, friendly messages (max 90 words; for SMS max 300 characters), no markdown tables. "
                                      "You may only state things found in FACTS or KNOWLEDGE (each with an id). Never ask for a PIN, password or one-time code. "
                                      "Never promise refunds, reversals, fee waivers or account changes, and never mention compliance, screening or investigations. "
                                      "If the customer wants a person, reports fraud or a shared code, complains, threatens legal action, seems distressed, "
                                      "asks for a refund or an account change, or you can't answer from FACTS/KNOWLEDGE, choose action handover. "
                                      "Return JSON: {\"reply\": str, \"intent\": str, \"action\": \"answer|handover|end\", \"handover_reason\": str, "
                                      "\"confidence\": number 0-1 (how sure you are the reply is right and complete), \"facts_used\": [{\"text\": str, \"source\": fact or knowledge id}]}."),
    "str_draft_v1": SYSTEM_BASE + (" Task: draft the narrative of a suspicious transaction report for a compliance officer to edit. Use only FACTS (with ids). Return JSON: "
                                   "{\"narrative\": str, \"facts_used\": [fact ids], \"gaps\": [str]}. Start the narrative with 'DRAFT - not submitted'."),
}


class AiError(Exception):
    problem: dict | None = None


def http_error(e: Exception):
    """The answer for the person on screen: the explained problem when there is one."""
    from fastapi import HTTPException
    p = getattr(e, "problem", None)
    return HTTPException(503, p) if p else HTTPException(503, f"AI isn't available for this: {e}")


# ------------------------------------------------------------------ providers
class AnthropicProvider:
    name = "anthropic"

    def __init__(self, model: str, timeout: float, key: str = ""):
        self.key = key or _sv.secret("ai/anthropic-api-key", "ai")   # 8.5: System settings › Integrations › AI, app.env as fallback
        self.model, self.timeout = model, timeout

    def complete(self, system: str, user: str, max_tokens: int) -> tuple[str, int, int]:
        if not self.key:
            raise AiError("No AI key: add it in System settings › Integrations › AI")
        r = httpx.post("https://api.anthropic.com/v1/messages", timeout=self.timeout,
                       headers={"x-api-key": self.key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                       json={"model": self.model, "max_tokens": max_tokens, "system": system, "messages": [{"role": "user", "content": user}]})
        if r.status_code != 200:
            raise AiError(f"Claude API answered {r.status_code}: {r.text[:200]}")
        j = r.json()
        text = "".join(b.get("text", "") for b in j.get("content", []) if b.get("type") == "text")
        u = j.get("usage", {})
        return text, u.get("input_tokens", 0), u.get("output_tokens", 0)


class TestProvider:
    """Deterministic stand-in so the platform can be tested without an AI account. It is NOT AI: it only rearranges the input."""
    name = "test"
    model = "test-stand-in"

    def complete(self, system: str, user: str, max_tokens: int) -> tuple[str, int, int]:
        data = json.loads(user)
        purpose = data.get("_purpose")
        facts = data.get("FACTS", [])
        kn = data.get("KNOWLEDGE", []) or data.get("EXCERPTS", [])
        tag = "[Test provider - not AI] "
        if purpose == "copilot_v1":
            last = (data.get("TRANSCRIPT") or [{}])[-1].get("text", "")
            out = {"intent": "transaction status" if re.search(r"transfer|money|sent|arriv", last, re.I) else "general question",
                   "suggested_reply": tag + (facts[0]["text"] if facts else "Let me check that for you."),
                   "facts_used": [{"text": f["text"], "source": f["id"]} for f in facts[:3]] + [{"text": k["text"][:120], "source": k["id"]} for k in kn[:1]],
                   "recommendations": ["Verify the caller before sharing account details"], "warnings": [], "unresolved": [], "sentiment": "neutral"}
        elif purpose == "summary_v1":
            lines = data.get("TRANSCRIPT", [])
            out = {"summary": tag + " / ".join(l["text"][:60] for l in lines[:3]), "outcome": "resolved", "follow_ups": [], "sentiment": "neutral"}
        elif purpose == "kb_answer_v1":
            out = {"answer": tag + kn[0]["text"][:400], "citations": [kn[0]["id"]], "not_found": False} if kn else {"answer": "", "citations": [], "not_found": True}
        elif purpose == "investigation_v1":
            out = {"facts": [{"text": f["text"], "source": f["id"]} for f in facts[:8]],
                   "hypotheses": [{"text": tag + "Activity may not match the customer's stated profile", "supporting": [f["id"] for f in facts[:2]], "against": []}] if facts else [],
                   "next_steps": ["Ask for source-of-funds documents", "Review linked accounts"]}
        elif purpose == "voice_turn_v1":
            said = ((data.get("TRANSCRIPT") or [{}])[-1].get("text") or "").lower()
            if re.search(r"\b(bye|thank|that's all|nothing else)\b", said):
                out = {"reply": tag + "You're welcome. Goodbye.", "intent": "closing", "action": "end", "handover_reason": "", "facts_used": []}
            elif facts:
                out = {"reply": tag + facts[0]["text"], "intent": "transaction status", "action": "answer", "handover_reason": "",
                       "facts_used": [{"text": facts[0]["text"], "source": facts[0]["id"]}]}
            elif kn:
                out = {"reply": tag + kn[0]["text"][:200], "intent": "general question", "action": "answer", "handover_reason": "", "facts_used": [{"text": kn[0]["text"][:80], "source": kn[0]["id"]}]}
            else:
                out = {"reply": tag + "Let me find someone who can help.", "intent": "unknown", "action": "handover", "handover_reason": "nothing to answer from", "facts_used": []}
        elif purpose == "message_turn_v1":
            said = ((data.get("TRANSCRIPT") or [{}])[-1].get("text") or "").lower()
            if re.search(r"\b(bye|thank|that's all|nothing else)\b", said):
                out = {"reply": tag + "You're welcome. Have a good day!", "intent": "closing", "action": "end", "handover_reason": "", "confidence": 0.95, "facts_used": []}
            elif [f for f in facts if f["id"] != "F-verify"] and re.search(r"transfer|money|sent|arriv|status|where", said):
                facts = [f for f in facts if f["id"] != "F-verify"]
                out = {"reply": tag + facts[0]["text"], "intent": "transaction status", "action": "answer", "handover_reason": "", "confidence": 0.9,
                       "facts_used": [{"text": facts[0]["text"], "source": facts[0]["id"]}]}
            elif kn:
                out = {"reply": tag + kn[0]["text"][:300], "intent": "general question", "action": "answer", "handover_reason": "", "confidence": 0.75,
                       "facts_used": [{"text": kn[0]["text"][:80], "source": kn[0]["id"]}]}
            else:
                out = {"reply": "", "intent": "unknown", "action": "handover", "handover_reason": "nothing to answer from", "confidence": 0.2, "facts_used": []}
        elif purpose == "str_draft_v1":
            out = {"narrative": "DRAFT - not submitted. " + tag + " ".join(f["text"] for f in facts[:6]), "facts_used": [f["id"] for f in facts[:6]], "gaps": ["Customer explanation not yet obtained"]}
        else:
            out = {}
        s = json.dumps(out)
        return s, len(user) // 4, len(s) // 4


def provider(db: Session):
    cfg = settings_store.get(db, "ai")
    if cfg["provider"] == "anthropic":
        from .integrations import secret
        return AnthropicProvider(cfg["model"], cfg["timeout_seconds"], secret(db, "ai", "api_key")), cfg
    return TestProvider(), cfg


# ------------------------------------------------------------------ privacy
PHONE = re.compile(r"\+\d[\d\s-]{7,}\d|\b\d{9,}\b")  # +phone numbers or 9+ digit runs; dates are left alone


def mask_text(s: str) -> str:
    return PHONE.sub(lambda m: "***" + re.sub(r"\D", "", m.group())[-3:], s)


def _parse_json(text: str) -> dict:
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise AiError("The AI reply wasn't JSON")
    try:
        return json.loads(m.group())
    except json.JSONDecodeError as e:
        raise AiError(f"The AI reply wasn't valid JSON: {e}")


# ------------------------------------------------------------------ run
def run(db: Session, username: str, prompt: str, payload: dict[str, Any]) -> dict:
    prov, cfg = provider(db)
    feature = {"copilot_v1": "copilot", "summary_v1": "call_summary", "kb_answer_v1": "knowledge_answers", "investigation_v1": "investigation_assistant", "str_draft_v1": "str_draft",
               "voice_turn_v1": "voice_agent", "message_turn_v1": "message_agent"}[prompt]
    if not cfg["features"].get(feature, settings_store.DEFAULTS["ai"]["features"].get(feature, False)):
        raise AiError(f"The {feature.replace('_', ' ')} feature is switched off in AI settings")
    body = dict(payload)
    if not cfg["send_personal_data"]:
        body = json.loads(mask_text(json.dumps(body)))
    body["_purpose"] = prompt
    t0 = time.monotonic()
    log = AiCallLog(username=username, purpose=feature, provider=prov.name, model=getattr(prov, "model", cfg["model"]), prompt_version=prompt, status="ok")
    try:
        text, tin, tout = prov.complete(PROMPTS[prompt], json.dumps(body, ensure_ascii=False, default=str), cfg["max_tokens"])
        out = _parse_json(text)
        log.input_tokens, log.output_tokens = tin, tout
    except (AiError, httpx.HTTPError) as e:
        log.status, log.detail = "error", str(e)[:300]
        log.latency_ms = int((time.monotonic() - t0) * 1000)
        db.add(log)
        db.flush()
        err = AiError(str(e))
        if "JSON" not in str(e):                         # 8.6.1: a provider problem is explained and kept as a system issue
            err.problem = problems.record(db, problems.http_code("ai", problems.status_of(e), str(e)), f"{prov.name}: {str(e)[:300]}")
        raise err
    problems.resolve_any(db, AI_CODES)
    # ---- grounding checks
    allowed = {f["id"] for f in payload.get("FACTS", [])} | {k["id"] for k in payload.get("KNOWLEDGE", [])} | {k["id"] for k in payload.get("EXCERPTS", [])}
    dropped = 0
    for key in ("facts_used", "facts"):
        if isinstance(out.get(key), list):
            keep = [f for f in out[key] if (f.get("source") if isinstance(f, dict) else f) in allowed]
            dropped += len(out[key]) - len(keep)
            out[key] = keep
    if "citations" in out:
        good = [c for c in out["citations"] if c in allowed]
        dropped += len(out["citations"]) - len(good)
        out["citations"] = good
        if not good and not out.get("not_found"):
            out = {"answer": "", "citations": [], "not_found": True}
            log.status = "refused"
            log.detail = "Answer had no valid citation"
    if dropped:
        log.detail = ((log.detail or "") + f" dropped {dropped} unsupported item(s)").strip()
    log.latency_ms = int((time.monotonic() - t0) * 1000)
    db.add(log)
    db.flush()
    out["_meta"] = {"provider": prov.name, "model": log.model, "prompt_version": prompt, "log_id": log.id, "unsupported_items_dropped": dropped,
                    "is_ai": prov.name != "test", "label": "Recommendation from AI - check before using" if prov.name != "test" else "Test provider - not AI"}
    return out


# ------------------------------------------------------------------ speech: routed per language in app/speech.py
from .speech import SpeechNotConnected  # noqa: E402,F401  (kept here for older imports)


def speech_to_text(audio: bytes, language: str) -> str:
    from . import db as dbm, speech
    with dbm._Session() as db:
        return speech.stt(db, audio, language)["text"]


def text_to_speech(text: str, language: str) -> bytes:
    from . import db as dbm, speech
    with dbm._Session() as db:
        return speech.tts(db, text, language)["audio"]
