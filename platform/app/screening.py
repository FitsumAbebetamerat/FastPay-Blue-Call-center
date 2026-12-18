"""Sanctions and PEP screening.

Lists: the UN Security Council consolidated list (XML, downloaded from the UN) plus the company's own
sanctions, PEP and internal watchlists (CSV). Matching: name and aliases (fuzzy, word-order independent),
then date of birth, nationality and ID number adjust the score. Every result above the review threshold
becomes a *potential* match for a person to review. Nothing is confirmed automatically, and confirming a
match needs two different compliance officers.
"""
from __future__ import annotations

import csv
import io
import re
import unicodedata
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import settings_store
from .models import Customer, ScreeningHit, WatchlistEntry
from .sla import create_case, open_case_exists

TITLES = {"mr", "mrs", "ms", "dr", "haji", "hajji", "sheikh", "shaykh", "mullah", "maulana", "sir", "ato", "w/ro", "wro", "weizero", "abba", "gen", "col", "general"}
COUNTRY_WORDS = {"ethiopia": "ET", "ethiopian": "ET", "eritrea": "ER", "eritrean": "ER", "somalia": "SO", "somali": "SO", "kenya": "KE", "sudan": "SD",
                 "united states": "US", "yemen": "YE", "afghanistan": "AF", "iraq": "IQ", "syria": "SY", "libya": "LY", "mali": "ML"}


# ------------------------------------------------------------------ normalisation and similarity
def normalize(name: str) -> list[str]:
    s = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower()
    s = re.sub(r"\b(al|el|bin|ibn|abu|abd)[\s-]+", r"\1", s)  # al-Rashid / al Rashid -> alrashid
    toks = [t for t in re.split(r"[^a-z0-9]+", s) if t and t not in TITLES]
    return toks


def jaro_winkler(a: str, b: str) -> float:
    if a == b:
        return 1.0
    la, lb = len(a), len(b)
    if not la or not lb:
        return 0.0
    rng = max(la, lb) // 2 - 1
    ma, mb = [False] * la, [False] * lb
    m = 0
    for i, ch in enumerate(a):
        for j in range(max(0, i - rng), min(lb, i + rng + 1)):
            if not mb[j] and b[j] == ch:
                ma[i] = mb[j] = True
                m += 1
                break
    if not m:
        return 0.0
    t = k = 0
    for i in range(la):
        if ma[i]:
            while not mb[k]:
                k += 1
            if a[i] != b[k]:
                t += 1
            k += 1
    jaro = (m / la + m / lb + (m - t / 2) / m) / 3
    p = 0
    for x, y in zip(a[:4], b[:4]):
        if x != y:
            break
        p += 1
    return jaro + p * 0.1 * (1 - jaro)


def skeleton(t: str) -> str:
    """Consonant skeleton so transliterations line up: Mohammed/Muhammad -> mhmd, Osama/Usama -> sm."""
    t = t.replace("ph", "f").replace("ck", "k").replace("q", "k").replace("c", "k").replace("j", "g").replace("w", "v")
    out = re.sub(r"[aeiouy]", "", t)
    return re.sub(r"(.)\1+", r"\1", out)


def token_sim(t: str, u: str) -> float:
    s = jaro_winkler(t, u)
    st, su = skeleton(t), skeleton(u)
    if len(st) >= 2 and len(su) >= 2 and min(len(t), len(u)) >= 4:
        s = max(s, (0.95 if min(len(st), len(su)) >= 3 else 0.9) * jaro_winkler(st, su))
    return s


def name_score(a: list[str], b: list[str]) -> float:
    """0-100. Order-independent best-token matching with a penalty for unmatched words."""
    if not a or not b:
        return 0.0
    if a == b or sorted(a) == sorted(b):
        return 100.0
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    used, sims = set(), []
    for t in short:
        best, bj = 0.0, None
        for j, u in enumerate(long_):
            if j in used:
                continue
            s = token_sim(t, u)
            if len(t) == 1 or len(u) == 1:  # initials
                s = 0.9 if t[0] == u[0] else 0.0
            if s > best:
                best, bj = s, j
        if bj is not None:
            used.add(bj)
        sims.append(best)
    avg = sum(sims) / len(sims)
    coverage = sum(1 for s in sims if s >= 0.9) / len(long_)
    return round(100 * (0.6 * avg + 0.4 * coverage), 1)


def _keys(tokens: list[str]) -> set[str]:
    return {t[:3] for t in tokens if len(t) >= 3}


# ------------------------------------------------------------------ list import
def _t(el, path):
    x = el.find(path)
    return (x.text or "").strip() if x is not None and x.text else ""


def import_un_xml(db: Session, data: bytes) -> dict:
    root = ET.fromstring(data)
    version = root.get("dateGenerated", "")[:19] or datetime.utcnow().isoformat(timespec="seconds")
    seen, added, updated = set(), 0, 0
    for kind, tag, alias_tag in (("individual", "INDIVIDUALS/INDIVIDUAL", "INDIVIDUAL_ALIAS"), ("entity", "ENTITIES/ENTITY", "ENTITY_ALIAS")):
        for el in root.findall(tag):
            ref = _t(el, "REFERENCE_NUMBER") or _t(el, "DATAID")
            if not ref:
                continue
            name = " ".join(x for x in (_t(el, "FIRST_NAME"), _t(el, "SECOND_NAME"), _t(el, "THIRD_NAME"), _t(el, "FOURTH_NAME")) if x)
            aliases = [_t(a, "ALIAS_NAME") for a in el.findall(alias_tag) if _t(a, "ALIAS_NAME")]
            dob = ""
            for d in el.findall("INDIVIDUAL_DATE_OF_BIRTH"):
                dob = _t(d, "DATE")[:10] or _t(d, "YEAR") or dob
                if dob:
                    break
            nat = ", ".join(_t(v, ".") for v in el.findall("NATIONALITY/VALUE") if _t(v, "."))
            ids = [_t(d, "NUMBER") for d in el.findall("INDIVIDUAL_DOCUMENT") if _t(d, "NUMBER")]
            data_ = dict(list_type="sanctions", entity_type=kind, name=name, aliases=aliases, date_of_birth=dob or None, nationality=nat or None,
                         id_numbers=ids, listed_on=_t(el, "LISTED_ON")[:10] or None, remarks=(_t(el, "COMMENTS1") or None), list_version=version, active=True)
            row = db.scalar(select(WatchlistEntry).where(WatchlistEntry.source == "UN", WatchlistEntry.reference == ref))
            if row:
                for k, v in data_.items():
                    setattr(row, k, v)
                updated += 1
            else:
                db.add(WatchlistEntry(source="UN", reference=ref, **data_))
                added += 1
            seen.add(ref)
    removed = 0
    for row in db.scalars(select(WatchlistEntry).where(WatchlistEntry.source == "UN", WatchlistEntry.active.is_(True))):
        if row.reference not in seen:
            row.active = False
            removed += 1
    db.flush()
    return {"source": "UN", "version": version, "added": added, "updated": updated, "removed": removed}


def import_csv(db: Session, text: str, source: str) -> dict:
    """Columns: reference,name,aliases,date_of_birth,nationality,id_numbers,list_type,remarks  (aliases/id_numbers separated by ';')."""
    rdr = csv.DictReader(io.StringIO(text))
    need = {"reference", "name", "list_type"}
    if not need <= set(rdr.fieldnames or []):
        raise ValueError(f"CSV needs columns: {', '.join(sorted(need))}")
    added = updated = 0
    for r in rdr:
        lt = (r.get("list_type") or "internal").strip().lower()
        if lt not in ("sanctions", "pep", "internal"):
            raise ValueError(f"list_type must be sanctions, pep or internal (row {r.get('reference')})")
        data_ = dict(list_type=lt, entity_type=(r.get("entity_type") or "individual"), name=r["name"].strip(),
                     aliases=[a.strip() for a in (r.get("aliases") or "").split(";") if a.strip()], date_of_birth=(r.get("date_of_birth") or None),
                     nationality=(r.get("nationality") or None), id_numbers=[a.strip() for a in (r.get("id_numbers") or "").split(";") if a.strip()],
                     remarks=r.get("remarks") or None, list_version=datetime.utcnow().date().isoformat(), active=True)
        row = db.scalar(select(WatchlistEntry).where(WatchlistEntry.source == source, WatchlistEntry.reference == r["reference"].strip()))
        if row:
            for k, v in data_.items():
                setattr(row, k, v)
            updated += 1
        else:
            db.add(WatchlistEntry(source=source, reference=r["reference"].strip(), **data_))
            added += 1
    db.flush()
    return {"source": source, "added": added, "updated": updated}


# ------------------------------------------------------------------ matching
class Index:
    def __init__(self, entries: list[WatchlistEntry]):
        self.entries = {e.id: e for e in entries}
        self.names: dict[int, list[tuple[str, list[str]]]] = defaultdict(list)
        self.by_key: dict[str, set[int]] = defaultdict(set)
        self.by_id: dict[str, set[int]] = defaultdict(set)
        for e in entries:
            for n in [e.name, *(e.aliases or [])]:
                toks = normalize(n)
                if toks:
                    self.names[e.id].append((n, toks))
                    for k in _keys(toks):
                        self.by_key[k].add(e.id)
            for i in e.id_numbers or []:
                self.by_id[re.sub(r"\W", "", i).upper()].add(e.id)

    @classmethod
    def load(cls, db: Session) -> "Index":
        return cls(list(db.scalars(select(WatchlistEntry).where(WatchlistEntry.active.is_(True)))))


def _country_of(nat: str | None) -> set[str]:
    out = set()
    for part in re.split(r"[,;/]", (nat or "").lower()):
        p = part.strip()
        if len(p) == 2:
            out.add(p.upper())
        elif p in COUNTRY_WORDS:
            out.add(COUNTRY_WORDS[p])
    return out


def match_customer(c: Customer, idx: Index, threshold: float) -> list[dict]:
    toks = normalize(c.full_name)
    cand = set()
    for k in _keys(toks):
        cand |= idx.by_key.get(k, set())
    cid = re.sub(r"\W", "", c.id_number or "").upper()
    id_hits = idx.by_id.get(cid, set()) if cid else set()
    cand |= id_hits
    out = []
    for eid in cand:
        e = idx.entries[eid]
        best, best_name = 0.0, e.name
        for raw, et in idx.names[eid]:
            s = name_score(toks, et)
            if s > best:
                best, best_name = s, raw
        ev = {"customer_name": c.full_name, "matched_name": best_name, "name_score": best, "list": f"{e.source} {e.list_type}", "reference": e.reference}
        score = best
        if eid in id_hits:
            score = max(score, 99.0)
            ev["id_number"] = "exact match"
        if e.date_of_birth and c.date_of_birth:
            cd = c.date_of_birth.isoformat()
            if len(e.date_of_birth) >= 10 and e.date_of_birth[:10] == cd:
                score += 5; ev["date_of_birth"] = "exact match"
            elif e.date_of_birth[:4] == cd[:4]:
                score += 2; ev["date_of_birth"] = "same year"
            elif abs(int(e.date_of_birth[:4]) - c.date_of_birth.year) > 1:
                score -= 15; ev["date_of_birth"] = f"different ({e.date_of_birth} vs {cd})"
        if e.nationality and c.nationality:
            if c.nationality in _country_of(e.nationality):
                score += 2; ev["nationality"] = "match"
            elif _country_of(e.nationality):
                score -= 5; ev["nationality"] = f"different ({e.nationality})"
        score = round(max(0.0, min(100.0, score)), 1)
        if score >= threshold:
            ev["final_score"] = score
            out.append({"entry": e, "score": score, "evidence": ev})
    return sorted(out, key=lambda x: -x["score"])


def screen_customer(db: Session, c: Customer, idx: Index | None = None, actor: str = "system") -> list[ScreeningHit]:
    cfg = settings_store.get(db, "screening")
    idx = idx or Index.load(db)
    new = []
    for m in match_customer(c, idx, cfg["review_threshold"]):
        e = m["entry"]
        hit = db.scalar(select(ScreeningHit).where(ScreeningHit.customer_id == c.id, ScreeningHit.entry_id == e.id))
        if hit:
            if hit.status == "false_positive" and hit.evidence.get("matched_name") == m["evidence"]["matched_name"] and abs(hit.score - m["score"]) < 3:
                continue  # already cleared by a person; don't raise the same match again
            if hit.status == "pending_review":
                hit.score, hit.evidence = m["score"], m["evidence"]
            continue
        hit = ScreeningHit(customer_id=c.id, entry_id=e.id, list_type="pep" if e.list_type == "pep" else "sanctions", score=m["score"], evidence=m["evidence"])
        db.add(hit)
        new.append(hit)
    db.flush()
    _refresh_status(db, c)
    c.last_screened_at = datetime.utcnow()
    for h in new:
        cat = "PEP reviews" if h.list_type == "pep" else "Sanctions alerts"
        case = open_case_exists(db, cat, c.id) or create_case(db, cat, customer_id=c.id, created_by=actor,
                                                               description=f"Potential {h.list_type} match {h.score}: {h.evidence['matched_name']} ({h.evidence['list']} {h.evidence['reference']}). Needs review.")
        h.case_id = case.id
    return new


def _refresh_status(db: Session, c: Customer):
    hits = list(db.scalars(select(ScreeningHit).where(ScreeningHit.customer_id == c.id)))
    for lt, attr in (("sanctions", "sanctions_status"), ("pep", "pep_status")):
        hs = [h for h in hits if h.list_type == lt]
        if any(h.status == "confirmed" for h in hs):
            setattr(c, attr, "confirmed_match")
        elif any(h.status in ("pending_review", "confirm_pending") for h in hs):
            setattr(c, attr, "potential_match")
        else:
            setattr(c, attr, "clear")


def screen_all(db: Session, actor: str = "system") -> dict:
    idx = Index.load(db)
    n = hits = 0
    for c in db.scalars(select(Customer)):
        hits += len(screen_customer(db, c, idx, actor))
        n += 1
    return {"customers": n, "new_potential_matches": hits, "list_entries": len(idx.entries)}


def review_hit(db: Session, hit: ScreeningHit, decision: str, user: str, note: str) -> ScreeningHit:
    """false_positive: one compliance officer. confirm: first officer proposes, a different officer confirms."""
    if hit.status in ("false_positive", "confirmed"):
        raise ValueError("This match has already been decided")
    if decision == "false_positive":
        if not note.strip():
            raise ValueError("Explain why it isn't a match (kept as evidence)")
        hit.status, hit.reviewed_by, hit.reviewed_at, hit.review_note = "false_positive", user, datetime.utcnow(), note
    elif decision == "confirm":
        if hit.status == "pending_review":
            hit.status, hit.reviewed_by, hit.reviewed_at, hit.review_note = "confirm_pending", user, datetime.utcnow(), note
        elif hit.status == "confirm_pending":
            if hit.reviewed_by == user:
                raise PermissionError("A second compliance officer must confirm this match")
            hit.status, hit.second_reviewer = "confirmed", user
            hit.review_note = (hit.review_note or "") + f"\nConfirmed by {user}: {note}"
    else:
        raise ValueError("decision must be false_positive or confirm")
    c = db.get(Customer, hit.customer_id)
    _refresh_status(db, c)
    return hit
