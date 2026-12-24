"""8.4.7 languages: each person picks their language (My account); administrators set the organisation's default, download a
catalog as CSV for translators and upload it back (their wording wins over the shipped drafts)."""
from __future__ import annotations

import csv
import io
import json

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response, UploadFile
from sqlalchemy.orm import Session

from . import i18n, settings_store
from .db import get_db
from .models import User
from .security import audit, current_user, require

router = APIRouter(prefix="/api/i18n", tags=["languages"])


def _source() -> list[str]:
    p = i18n.DIR / "_source.json"
    return json.loads(p.read_text(encoding="utf-8"))["strings"] if p.exists() else []


@router.get("/languages")
def languages(user: User = Depends(current_user), db: Session = Depends(get_db)):
    src = _source()
    ov = settings_store.get(db, "i18n_overrides")
    out = []
    for code, meta in i18n.LANGUAGES.items():
        cat = i18n.catalog(code) if code != "en" else {s: s for s in src}
        done = sum(1 for s in src if s in cat or s in (ov.get(code) or {}))
        out.append({"code": code, **meta, "strings": done, "of": len(src), "pct": round(100 * done / len(src), 1) if src else 100,
                    "status": "complete" if code == "en" else "draft: needs a native speaker's review", "voice_prompts": bool(meta["tts"])})
    return {"languages": out, "mine": i18n.lang_of(db, user), "default": settings_store.get(db, "regional").get("language") or "en"}


@router.post("/mine")
def set_mine(request: Request, lang: str = Body(..., embed=True), user: User = Depends(current_user), db: Session = Depends(get_db)):
    if lang not in i18n.LANGUAGES and lang != "":
        raise HTTPException(422, "Unknown language")
    ps = dict(user.phone_settings or {})
    if lang:
        ps["ui_language"] = lang
    else:
        ps.pop("ui_language", None)
    user.phone_settings = ps
    audit(db, user, "language_changed", user.username, lang or "organisation default", request.client.host if request.client else None)
    db.commit()
    return {"ok": True, "lang": i18n.lang_of(db, user)}


@router.get("/overrides")
def overrides(lang: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return {"strings": (settings_store.get(db, "i18n_overrides").get(lang) or {}) if lang in i18n.LANGUAGES else {}}


@router.get("/catalog/{lang}.csv")
def export_catalog(lang: str, user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    if lang not in i18n.LANGUAGES or lang == "en":
        raise HTTPException(404, "Unknown language")
    cat, ov = i18n.catalog(lang), settings_store.get(db, "i18n_overrides").get(lang) or {}
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["english", lang, "source"])
    for s in _source():
        w.writerow([s, ov.get(s) or cat.get(s) or "", "yours" if s in ov else "shipped draft" if s in cat else "missing"])
    return Response("\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="fastpay-blue-{lang}.csv"'})


@router.post("/catalog/{lang}")
async def import_catalog(lang: str, request: Request, file: UploadFile, user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    if lang not in i18n.LANGUAGES or lang == "en":
        raise HTTPException(404, "Unknown language")
    raw = (await file.read())[:3_000_000].decode("utf-8-sig", errors="replace")
    known = set(_source())
    new = {}
    for row in csv.DictReader(io.StringIO(raw)):
        en, tr = (row.get("english") or "").strip(), (row.get(lang) or "").strip()
        if en in known and tr and len(tr) <= 600 and "<" not in tr:
            new[en] = tr
    if not new:
        raise HTTPException(422, f"No translations found: the file needs the columns english and {lang}")
    allov = dict(settings_store.get(db, "i18n_overrides"))
    cat = i18n.catalog(lang)
    allov[lang] = {k: v for k, v in new.items() if cat.get(k) != v}
    settings_store.put(db, "i18n_overrides", allov, user.username)
    audit(db, user, "translations_imported", lang, f"{len(new)} strings", request.client.host if request.client else None)
    db.commit()
    return {"ok": True, "strings": len(new)}
