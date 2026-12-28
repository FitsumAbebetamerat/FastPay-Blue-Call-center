"""Knowledge base for retrieval-augmented answers (Phase 2).

Documents are versioned and must be approved by someone other than the author before the AI or agents can
use them. Retrieval is BM25 over approved, unexpired excerpts the user's role may see. (Embedding search with
pgvector can be added once an embedding model is chosen; BM25 needs no external service.)
"""
from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from datetime import date, datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .models import KnowledgeChunk, KnowledgeDoc

STOP = set("a an the and or of to in on for is are was were be been with by at from as it this that these those you your we our can will may not no do does how what when where which who why".split())
AUDIENCE = {"agent": {"all", "staff"}, "supervisor": {"all", "staff"}, "manager": {"all", "staff"}, "admin": {"all", "staff"}, "compliance": {"all", "staff", "compliance"}}


_ARABIC_MARKS = re.compile("[\u0610-\u061a\u064b-\u065f\u0670\u06d6-\u06ed\u0640]")   # harakat and tatweel
_ARABIC_ALEF = str.maketrans({"\u0623": "\u0627", "\u0625": "\u0627", "\u0622": "\u0627", "\u0649": "\u064a", "\u0629": "\u0647"})
_WORD = re.compile(r"[^\W_]+")


def tokens(s: str) -> list[str]:
    """Words in any script (8.5): English, French, Swahili, Amharic and Tigrinya (Ge'ez), Arabic, Somali, Oromo.
    Until 8.4.8 only a-z and 0-9 counted, so a question in Amharic or Arabic found nothing."""
    s = unicodedata.normalize("NFKC", s or "").casefold()
    s = _ARABIC_MARKS.sub("", s).translate(_ARABIC_ALEF)
    return [t for t in _WORD.findall(s) if t not in STOP and (len(t) > 1 or not t.isascii())]


def chunk(body: str, size: int = 900) -> list[tuple[str | None, str]]:
    out, heading, buf = [], None, ""
    for para in re.split(r"\n\s*\n", body.strip()):
        p = para.strip()
        if not p:
            continue
        if p.startswith("#"):
            if buf:
                out.append((heading, buf.strip()))
                buf = ""
            heading = p.lstrip("# ").strip()
            continue
        if len(buf) + len(p) > size and buf:
            out.append((heading, buf.strip()))
            buf = ""
        buf += p + "\n\n"
    if buf.strip():
        out.append((heading, buf.strip()))
    return out


def create(db: Session, title: str, category: str, body: str, user: str, audience: str = "staff", expires_on: date | None = None, doc_key: str | None = None) -> KnowledgeDoc:
    if audience not in ("all", "staff", "compliance"):
        raise ValueError("audience must be all, staff or compliance")
    key = doc_key or re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:60]
    ver = (db.scalar(select(func.max(KnowledgeDoc.version)).where(KnowledgeDoc.doc_key == key)) or 0) + 1
    d = KnowledgeDoc(doc_key=key, version=ver, title=title, category=category, body=body, audience=audience, expires_on=expires_on, created_by=user, status="draft")
    db.add(d)
    db.flush()
    for i, (h, t) in enumerate(chunk(body)):
        db.add(KnowledgeChunk(doc_id=d.id, idx=i, heading=h, text=t))
    return d


def approve(db: Session, d: KnowledgeDoc, user: str, allow_self: bool = False) -> KnowledgeDoc:
    if d.status != "draft":
        raise ValueError("Only drafts can be approved")
    if d.created_by == user and not allow_self:
        raise PermissionError("Someone other than the author must approve")
    for old in db.scalars(select(KnowledgeDoc).where(KnowledgeDoc.doc_key == d.doc_key, KnowledgeDoc.status == "approved")):
        old.status = "retired"
    d.status, d.approved_by, d.approved_at = "approved", user, datetime.utcnow()
    return d


def search(db: Session, query: str, role: str, k: int = 4) -> list[dict]:
    q = tokens(query)
    if not q:
        return []
    today = date.today()
    rows = db.execute(select(KnowledgeChunk, KnowledgeDoc).join(KnowledgeDoc, KnowledgeDoc.id == KnowledgeChunk.doc_id)
                      .where(KnowledgeDoc.status == "approved", KnowledgeDoc.audience.in_(AUDIENCE.get(role, {"all"})),
                             (KnowledgeDoc.expires_on.is_(None)) | (KnowledgeDoc.expires_on >= today))).all()
    if not rows:
        return []
    docs = [(c, d, tokens((c.heading or "") + " " + d.title + " " + c.text)) for c, d in rows]
    n = len(docs)
    avg = sum(len(t) for _, _, t in docs) / n
    df = Counter()
    for _, _, t in docs:
        df.update(set(t))
    out = []
    for c, d, t in docs:
        tf = Counter(t)
        score = 0.0
        for w in q:
            if w in tf:
                idf = math.log(1 + (n - df[w] + 0.5) / (df[w] + 0.5))
                score += idf * tf[w] * 2.2 / (tf[w] + 1.2 * (0.25 + 0.75 * len(t) / avg))
        if score > 0:
            out.append({"id": f"K{c.id}", "score": round(score, 2), "doc": d.title, "version": d.version, "heading": c.heading, "text": c.text, "approved_by": d.approved_by})
    return sorted(out, key=lambda x: -x["score"])[:k]
