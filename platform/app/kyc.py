"""KYC documents and lifecycle (Phase 3).

Built here: file intake, OCR (Tesseract), passport/ID card MRZ reading with ICAO 9303 check digits,
expiry checks, comparison with the customer profile, duplicate document and duplicate identity detection,
periodic reviews, document-expiry reviews and enhanced due diligence with two-person approval.
Not built (need a vendor): face match, liveness, forensic document authenticity, government registry
lookups. Those checks are recorded as "not_connected", never as passed. OCR alone is not verification.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import settings_store
from .models import Customer, KycDocument, KycReview
from .screening import name_score, normalize

STORAGE = Path(os.environ.get("CC_STORAGE_DIR", "./storage"))
EDD_CHECKLIST = ["Source of funds documents collected", "Source of wealth explained", "Business or employment verified", "Relationship with main beneficiaries verified",
                 "Supporting documents reviewed", "Senior compliance approval"]
IMAGE_TYPES = {b"\x89PNG": "png", b"\xff\xd8\xff": "jpg", b"%PDF": "pdf", b"II*\x00": "tif", b"MM\x00*": "tif"}


# ------------------------------------------------------------------ MRZ (ICAO 9303)
def _val(ch: str) -> int:
    if ch.isdigit():
        return int(ch)
    if ch == "<":
        return 0
    return ord(ch) - 55  # A=10


def check_digit(s: str) -> str:
    return str(sum(_val(c) * (7, 3, 1)[i % 3] for i, c in enumerate(s)) % 10)


def _date(yymmdd: str, birth: bool) -> date | None:
    try:
        yy, mm, dd = int(yymmdd[:2]), int(yymmdd[2:4]), int(yymmdd[4:6])
        cur = date.today().year % 100
        year = (1900 + yy if yy > cur else 2000 + yy) if birth else 2000 + yy
        return date(year, mm, dd)
    except ValueError:
        return None


def _names(field: str) -> tuple[str, str]:
    sur, _, given = field.partition("<<")
    return sur.replace("<", " ").strip(), given.replace("<", " ").strip()


def parse_mrz(text: str) -> dict | None:
    lines = [re.sub(r"\s", "", l).upper().replace("«", "<") for l in text.splitlines()]
    lines = [l for l in lines if re.fullmatch(r"[A-Z0-9<]{28,46}", l)]
    for i in range(len(lines)):
        if len(lines[i]) >= 43 and i + 1 < len(lines) and lines[i][0] == "P":  # TD3 passport
            l1, l2 = lines[i][:44].ljust(44, "<"), lines[i + 1][:44].ljust(44, "<")
            sur, given = _names(l1[5:])
            checks = {"document_number": check_digit(l2[0:9]) == l2[9], "date_of_birth": check_digit(l2[13:19]) == l2[19],
                      "expiry_date": check_digit(l2[21:27]) == l2[27], "composite": check_digit(l2[0:10] + l2[13:20] + l2[21:43]) == l2[43]}
            return {"format": "TD3", "document_type": "passport", "issuing_country": l1[2:5].replace("<", ""), "surname": sur, "given_names": given,
                    "document_number": l2[0:9].replace("<", ""), "nationality": l2[10:13].replace("<", ""), "date_of_birth": _date(l2[13:19], True),
                    "sex": l2[20], "expiry_date": _date(l2[21:27], False), "check_digits": checks, "valid": all(checks.values())}
        if len(lines[i]) >= 30 and i + 2 < len(lines) and lines[i][0] in "IAC":  # TD1 ID card
            l1, l2, l3 = (x[:30].ljust(30, "<") for x in lines[i:i + 3])
            sur, given = _names(l3)
            checks = {"document_number": check_digit(l1[5:14]) == l1[14], "date_of_birth": check_digit(l2[0:6]) == l2[6],
                      "expiry_date": check_digit(l2[8:14]) == l2[14], "composite": check_digit(l1[5:30] + l2[0:7] + l2[8:15] + l2[18:29]) == l2[29]}
            return {"format": "TD1", "document_type": "national_id", "issuing_country": l1[2:5].replace("<", ""), "surname": sur, "given_names": given,
                    "document_number": l1[5:14].replace("<", ""), "nationality": l2[15:18].replace("<", ""), "date_of_birth": _date(l2[0:6], True),
                    "sex": l2[7], "expiry_date": _date(l2[8:14], False), "check_digits": checks, "valid": all(checks.values())}
    return None


# ------------------------------------------------------------------ OCR
def ocr_available() -> bool:
    return shutil.which("tesseract") is not None


def ocr(data: bytes, ext: str) -> str | None:
    if not ocr_available() or ext == "pdf":
        return None
    with tempfile.NamedTemporaryFile(suffix="." + ext) as f:
        f.write(data)
        f.flush()
        try:
            out = subprocess.run(["tesseract", f.name, "stdout", "--psm", "6"], capture_output=True, timeout=60, check=False)
            return out.stdout.decode("utf-8", "ignore")
        except (subprocess.TimeoutExpired, OSError):
            return None


# ------------------------------------------------------------------ document intake
def sniff(data: bytes) -> str | None:
    for magic, ext in IMAGE_TYPES.items():
        if data.startswith(magic):
            return ext
    return None


def process_document(db: Session, c: Customer, doc_type: str, filename: str, data: bytes, user: str, mrz_text: str | None = None) -> KycDocument:
    cfg = settings_store.get(db, "kyc")
    if doc_type not in cfg["allowed_doc_types"]:
        raise ValueError("Unknown document type")
    if len(data) > cfg["max_upload_mb"] * 1024 * 1024:
        raise ValueError(f"File is larger than {cfg['max_upload_mb']} MB")
    ext = sniff(data)
    if not ext:
        raise ValueError("Upload a JPG, PNG, TIFF or PDF file")
    digest = hashlib.sha256(data).hexdigest()
    from .db import tenant_of
    from .tenants import root
    folder = root(tenant_of(db)) / "kyc" if tenant_of(db) not in (None, "fastpay") else STORAGE   # per-tenant folder (8.4.7)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{digest}.{ext}"
    if not path.exists():
        path.write_bytes(data)
        os.chmod(path, 0o600)
    checks = [{"check": "File type", "result": "pass", "detail": ext.upper()}]
    text = ocr(data, ext)
    if text is None:
        checks.append({"check": "Text extraction (OCR)", "result": "warn", "detail": "OCR not available for this file; enter the MRZ lines by hand" if ocr_available() else "OCR engine not installed"})
    else:
        checks.append({"check": "Text extraction (OCR)", "result": "pass" if text.strip() else "warn", "detail": f"{len(text.split())} words read"})
    mrz = parse_mrz((mrz_text or "") + "\n" + (text or ""))
    extracted = {}
    if mrz:
        extracted = {k: (v.isoformat() if isinstance(v, date) else v) for k, v in mrz.items()}
        bad = [k for k, ok in mrz["check_digits"].items() if not ok]
        checks.append({"check": "MRZ check digits (ICAO 9303)", "result": "pass" if not bad else "fail", "detail": "All check digits correct" if not bad else "Wrong: " + ", ".join(bad)})
    elif doc_type in ("passport", "national_id", "residence_permit"):
        checks.append({"check": "MRZ check digits (ICAO 9303)", "result": "warn", "detail": "No machine-readable zone found"})
    expiry = mrz["expiry_date"] if mrz else None
    if expiry:
        days = (expiry - date.today()).days
        checks.append({"check": "Expiry date", "result": "fail" if days < 0 else "warn" if days < cfg["expiry_notice_days"] else "pass",
                       "detail": f"Expired {-days} days ago" if days < 0 else f"Expires {expiry.isoformat()} ({days} days)"})
    if mrz:
        s = name_score(normalize(c.full_name), normalize(f"{mrz['given_names']} {mrz['surname']}"))
        checks.append({"check": "Name matches profile", "result": "pass" if s >= 88 else "warn" if s >= 72 else "fail", "detail": f"Similarity {s}"})
        if c.date_of_birth and mrz["date_of_birth"]:
            ok = c.date_of_birth == mrz["date_of_birth"]
            checks.append({"check": "Date of birth matches profile", "result": "pass" if ok else "fail", "detail": "Same" if ok else "Different from profile"})
        other = db.scalar(select(KycDocument).where(KycDocument.doc_number == mrz["document_number"], KycDocument.customer_id != c.id))
        other_c = db.scalar(select(Customer).where(Customer.id_number == mrz["document_number"], Customer.id != c.id))
        dup = other.customer_id if other else other_c.id if other_c else None
        checks.append({"check": "Document used by another customer", "result": "fail" if dup else "pass", "detail": f"Also on {dup}" if dup else "Not found elsewhere"})
    if c.date_of_birth:
        twins = [x.id for x in db.scalars(select(Customer).where(Customer.date_of_birth == c.date_of_birth, Customer.id != c.id))
                 if name_score(normalize(x.full_name), normalize(c.full_name)) >= 92]
        checks.append({"check": "Possible duplicate identity", "result": "warn" if twins else "pass", "detail": ("Same name and birth date: " + ", ".join(twins[:5])) if twins else "None found"})
    for k, label in (("face_match", "Face match with selfie"), ("liveness", "Liveness"), ("document_authenticity", "Document authenticity (forensic)"),
                     ("government_registry", "Government registry check")):
        checks.append({"check": label, "result": "not_connected", "detail": "Needs an identity-verification vendor; not counted as passed"})
    doc = KycDocument(customer_id=c.id, doc_type=doc_type, doc_number=(mrz or {}).get("document_number"), issuing_country=(mrz or {}).get("issuing_country"),
                      expiry_date=expiry, file_name=os.path.basename(filename)[:200], storage_key=path.name, sha256=digest, extracted=extracted, checks=checks,
                      status="checked", uploaded_by=user)
    db.add(doc)
    db.flush()
    return doc


# ------------------------------------------------------------------ reviews and lifecycle
def open_review(db: Session, c: Customer, review_type: str, due: date | None = None) -> KycReview:
    r = db.scalar(select(KycReview).where(KycReview.customer_id == c.id, KycReview.review_type == review_type, KycReview.status.in_(["open", "awaiting_second_approval"])))
    if r:
        return r
    items = EDD_CHECKLIST if review_type == "edd" else ["Identity document valid", "Profile details confirmed", "Screening results reviewed"]
    r = KycReview(customer_id=c.id, review_type=review_type, due_date=due or date.today() + timedelta(days=14), checklist=[{"item": i, "done": False} for i in items])
    db.add(r)
    db.flush()
    return r


def run_lifecycle(db: Session, today: date | None = None) -> dict:
    today = today or date.today()
    expired = due = edd = 0
    for c in db.scalars(select(Customer).where(Customer.kyc_status == "verified", Customer.kyc_expiry < today)):
        c.kyc_status = "expired"
        open_review(db, c, "document_expiry", today + timedelta(days=7))
        expired += 1
    for c in db.scalars(select(Customer).where(Customer.kyc_status == "verified", Customer.next_review_due <= today)):
        c.kyc_status = "review_due"
        open_review(db, c, "periodic", today + timedelta(days=30))
        due += 1
    for c in db.scalars(select(Customer).where(Customer.risk_level.in_(["High", "Critical"]))):
        recent = db.scalar(select(KycReview).where(KycReview.customer_id == c.id, KycReview.review_type == "edd",
                                                   (KycReview.status.in_(["open", "awaiting_second_approval"])) | (KycReview.decided_at >= datetime.utcnow() - timedelta(days=365))))
        if not recent:
            open_review(db, c, "edd", today + timedelta(days=30))
            edd += 1
    if expired or due:                                  # 8.6.1: one plain summary for the leads instead of silence
        from . import updates
        parts = ([f"{expired} customer(s) now have expired KYC and can't send money until they renew"] if expired else []) + \
                ([f"{due} customer(s) are due for a periodic KYC review"] if due else [])
        updates.summary(db, "KYC changes today", "; ".join(parts) + ". Agents see it in the caller check and the customer's Recent changes. "
                        "A KYC renewal campaign can call them (Outbound campaigns › Add from KYC).", roles=("supervisor", "manager", "admin", "compliance"), link="/campaigns")
    return {"documents_expired": expired, "periodic_reviews_opened": due, "edd_reviews_opened": edd}


def decide_review(db: Session, r: KycReview, decision: str, user: str, note: str) -> KycReview:
    c = db.get(Customer, r.customer_id)
    if r.status in ("approved", "rejected"):
        raise ValueError("Already decided")
    if decision not in ("approve", "reject"):
        raise ValueError("decision must be approve or reject")
    if decision == "reject":
        if not note.strip():
            raise ValueError("Give the reason for rejecting")
        r.status, r.decided_by, r.decided_at, r.notes = "rejected", user, datetime.utcnow(), note
        c.kyc_status = "rejected"
        return r
    if r.review_type == "edd" and not all(i["done"] for i in r.checklist):
        raise ValueError("Complete every EDD checklist item first")
    needs_two = r.review_type == "edd" or (c.risk_level in settings_store.get(db, "kyc")["require_second_approval_for"])
    if needs_two and r.status == "open":
        r.status, r.first_decision, r.first_by, r.notes = "awaiting_second_approval", "approve", user, note
        return r
    if needs_two and r.first_by == user:
        raise PermissionError("A second, different officer must approve")
    r.status, r.decided_by, r.decided_at = "approved", user, datetime.utcnow()
    r.notes = ((r.notes or "") + f"\n{user}: {note}").strip()
    c.kyc_status = "verified"
    days = settings_store.get(db, "risk")["review_days"].get(c.risk_level or "Low", 730)
    c.next_review_due = date.today() + timedelta(days=days)
    return r


def build_td3(surname: str, given: str, number: str, nationality: str, dob: date, sex: str, expiry: date, issuer: str | None = None) -> str:
    """Make a passport MRZ with correct check digits (for tests and sample data)."""
    l1 = f"P<{issuer or nationality}{surname.upper().replace(' ', '<')}<<{given.upper().replace(' ', '<')}".ljust(44, "<")[:44]
    num = number.upper().ljust(9, "<")[:9]
    d, e = dob.strftime("%y%m%d"), expiry.strftime("%y%m%d")
    personal = "<" * 14
    body = num + check_digit(num) + nationality + d + check_digit(d) + sex + e + check_digit(e) + personal + check_digit(personal)
    comp = check_digit(body[0:10] + body[13:20] + body[21:43])
    return l1 + "\n" + body + comp
