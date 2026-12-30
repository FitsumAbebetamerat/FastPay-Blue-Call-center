"""Call centre activity report API (8.4.8): run, export, email and share. See app/activity_report.py."""
from __future__ import annotations

import json
from datetime import datetime, timedelta

import jwt
from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from sqlalchemy.orm import Session

from . import activity_report, exports, mailer, regional
from .config import get_settings
from .db import get_db
from .models import User
from .security import audit, require
from . import secrets_service as _sv

router = APIRouter(prefix="/api/reports/activity")
VIEW = require("supervisor", "manager", "admin")
TYPES = {"xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "pdf": "application/pdf",
         "csv": "text/csv; charset=utf-8", "json": "application/json"}


def _ip(r: Request | None) -> str | None:
    return r.client.host if r and r.client else None


def _raw(frm, to, queues, agents, sections, include_tests=None, pdf_call_log=None) -> dict:
    return {"from": frm, "to": to, "queues": [q for q in (queues or "").split(",") if q], "agents": [a for a in (agents or "").split(",") if a],
            "sections": [s for s in (sections or "").split(",") if s], "include_tests": include_tests, "pdf_call_log": pdf_call_log}


def _build(db: Session, raw: dict) -> dict:
    try:
        return activity_report.build(db, raw)
    except ValueError as e:
        raise HTTPException(422, str(e))


def _files(db: Session, user: User | None, r: dict, fmt: str) -> tuple[str, bytes]:
    m = exports.meta_for(db, user, f"Call centre activity · {r['period']}", {"period": r["period"], "queues": r["filters"]["queues"], "agents": r["filters"]["agents"]})
    name = f"call-centre-activity-{r['params']['from']}" + ("" if r["params"]["from"] == r["params"]["to"] else f"-to-{r['params']['to']}")
    if fmt == "xlsx":
        return name + ".xlsx", exports.sections_xlsx(r, m) if r["sections"] else exports.to_xlsx({"columns": [], "rows": [], "summary": r["summary"]}, m)
    if fmt == "pdf":
        if not r["params"].get("pdf_call_log"):       # 8.5: the call log stays in Excel / CSV; a PDF is for reading
            secs = []
            for s in r["sections"]:
                if s["id"] == "calls" and len(s["rows"]) > activity_report.PDF_CALL_LOG_ROWS:
                    s = {**s, "rows": [], "note": f"{len(s['rows'])} calls: the full call log is in the Excel and CSV files "
                                                  "(or tick 'Call log in the PDF' to include it here)."}
                secs.append(s)
            r = {**r, "sections": secs}
        return name + ".pdf", exports.sections_pdf(r, m)
    if fmt == "csv":
        return name + ".csv", ("\ufeff" + exports.sections_csv(r)).encode()
    return name + ".json", json.dumps(r, ensure_ascii=False, indent=1, default=str).encode()


@router.get("")
def run(frm: str | None = Query(None, alias="from"), to: str | None = None, queues: str | None = None, agents: str | None = None,
        sections: str | None = None, include_tests: str | None = None, user: User = Depends(VIEW), db: Session = Depends(get_db)):
    return _build(db, _raw(frm, to, queues, agents, sections, include_tests))


@router.get("/export")
def export(request: Request, format: str = Query("xlsx"), frm: str | None = Query(None, alias="from"), to: str | None = None, queues: str | None = None,
           agents: str | None = None, sections: str | None = None, include_tests: str | None = None, pdf_call_log: str | None = None,
           user: User = Depends(VIEW), db: Session = Depends(get_db)):
    if format not in TYPES:
        raise HTTPException(422, "format: xlsx, pdf, csv or json")
    r = _build(db, _raw(frm, to, queues, agents, sections, include_tests, pdf_call_log))
    name, data = _files(db, user, r, format)
    audit(db, user, "report_export", "call centre activity", f"{format} {r['period']}", _ip(request))
    db.commit()
    return Response(data, media_type=TYPES[format], headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.post("/email")
def email(request: Request, params: dict = Body(...), to: list[str] = Body(...), formats: list[str] = Body(["xlsx", "pdf"]), note: str = Body("", max_length=1000),
          user: User = Depends(VIEW), db: Session = Depends(get_db)):
    try:
        rcpt = mailer.emails(to, "Send to", most=20)
    except mailer.Invalid as e:
        raise HTTPException(422, str(e))
    if not rcpt:
        raise HTTPException(422, "Add at least one email address")
    fm = [f for f in formats if f in TYPES] or ["xlsx"]
    if not mailer.cfg(db)["enabled"]:
        raise HTTPException(409, "Email is switched off: System settings › Email server (SMTP).")
    r = _build(db, params)
    files = [_files(db, user, r, f) for f in fm]
    from .regional import fmt_dt, tz
    m = mailer.queue(db, "report", rcpt, {"report": "Call centre activity" + (f" · {note.strip()}" if note.strip() else ""), "rows": sum(len(s["rows"]) for s in r["sections"]),
                                          "generated_at": fmt_dt(datetime.utcnow(), tz(db)) + f" ({tz(db).key})", "period": r["period"]}, files, force=True)
    audit(db, user, "report_email", "call centre activity", f"{', '.join(rcpt)[:300]} · {','.join(fm)} · {r['period']}", _ip(request))
    db.commit()
    return {"queued": bool(m), "to": rcpt, "files": [n for n, _ in files]}


@router.post("/share")
def share(request: Request, params: dict = Body(...), days: int = Body(7, ge=1, le=90), user: User = Depends(VIEW), db: Session = Depends(get_db)):
    """A link to this report (same filters). It opens only for signed-in supervisors, managers and administrators of this organisation."""
    try:
        activity_report.params(params, regional.tz(db))
    except ValueError as e:
        raise HTTPException(422, str(e))
    exp = datetime.utcnow() + timedelta(days=days)
    tok = jwt.encode({"p": params, "t": user.tenant_id, "by": user.username, "exp": exp, "k": "activity"}, _sv.secret("platform/secret-key", "api_activity"), algorithm="HS256")
    audit(db, user, "report_share", "call centre activity", f"link for {days} days", _ip(request))
    db.commit()
    return {"path": f"/activity?r={tok}", "expires": exp.isoformat(timespec="minutes")}


@router.get("/shared")
def shared(r: str, user: User = Depends(VIEW), db: Session = Depends(get_db)):
    try:
        d = jwt.decode(r, _sv.secret("platform/secret-key", "api_activity"), algorithms=["HS256"])
    except jwt.ExpiredSignatureError:
        raise HTTPException(410, "This shared report link has expired. Ask for a new one.")
    except jwt.PyJWTError:
        raise HTTPException(404, "Not a valid report link")
    if d.get("k") != "activity" or d.get("t") != user.tenant_id:
        raise HTTPException(404, "Not a valid report link")
    return {"params": d["p"], "by": d.get("by")}
