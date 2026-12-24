"""Languages (8.4.7). The interface, emails and IVR prompts are translated from catalogs in web/i18n/<code>.json, keyed by the
English text. web/i18n.js translates pages in the browser; emails and exports use t() here. Arabic is right-to-left."""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

LANGUAGES: dict[str, dict] = {
    "en": {"name": "English", "native": "English", "dir": "ltr", "tts": "en-us"},
    "ar": {"name": "Arabic", "native": "العربية", "dir": "rtl", "tts": "ar"},
    "fr": {"name": "French", "native": "Français", "dir": "ltr", "tts": "fr-fr"},
    "am": {"name": "Amharic", "native": "አማርኛ", "dir": "ltr", "tts": "am"},
    "om": {"name": "Afaan Oromo", "native": "Afaan Oromoo", "dir": "ltr", "tts": "om"},
    "ti": {"name": "Tigrinya", "native": "ትግርኛ", "dir": "ltr", "tts": ""},
    "sw": {"name": "Swahili", "native": "Kiswahili", "dir": "ltr", "tts": "sw"},
    "ha": {"name": "Hausa", "native": "Hausa", "dir": "ltr", "tts": ""},
    "yo": {"name": "Yoruba", "native": "Yorùbá", "dir": "ltr", "tts": ""},
    "ig": {"name": "Igbo", "native": "Igbo", "dir": "ltr", "tts": ""},
    "zu": {"name": "Zulu", "native": "isiZulu", "dir": "ltr", "tts": ""},
    "wo": {"name": "Wolof", "native": "Wolof", "dir": "ltr", "tts": ""},
}
DIR = Path(__file__).resolve().parents[1] / "web" / "i18n"


@lru_cache(maxsize=32)
def catalog(lang: str) -> dict[str, str]:
    p = DIR / f"{lang}.json"
    if lang == "en" or not p.exists():
        return {}
    return json.loads(p.read_text(encoding="utf-8")).get("strings", {})


def t(text: str, lang: str | None, overrides: dict | None = None) -> str:
    """Translate one English string (tenant overrides first). Unknown strings stay English."""
    if not lang or lang == "en":
        return text
    o = (overrides or {}).get(lang, {})
    return o.get(text) or catalog(lang).get(text) or text


def lang_of(db, user=None) -> str:
    """The person's language, else the tenant's default."""
    from . import settings_store
    ui = ((getattr(user, "phone_settings", None) or {}).get("ui_language") if user is not None else None)
    if ui in LANGUAGES:
        return ui
    lg = settings_store.get(db, "regional").get("language") or "en"
    return lg if lg in LANGUAGES else "en"
