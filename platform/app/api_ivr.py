"""IVR APIs: runtime for the phone system (token), designer, publishing, simulator, prompt sheet."""
from __future__ import annotations

import csv
import io
from datetime import datetime

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import ivr
from .api_v2 import telephony_auth
from .db import get_db
from .models import IvrFlow, IvrSession, User
from .security import audit, require

from .api_v2 import telephony_auth  # noqa: E402

router = APIRouter(prefix="/api/ivr")
EDIT = ("admin", "manager")
VIEW = ("admin", "manager", "supervisor")


def _inst(fn):
    try:
        return fn()
    except ivr.FlowError as e:
        raise HTTPException(409, str(e))


# ---------------- runtime (phone system) ----------------
@router.post("/start", dependencies=[Depends(telephony_auth)])
def rt_start(call_id: str = Body(...), caller: str | None = Body(None), db: Session = Depends(get_db)):
    s, inst = ivr.start(db, call_id, caller)
    db.commit()
    return inst


@router.post("/{sid}/input", dependencies=[Depends(telephony_auth)])
def rt_input(sid: str, digits: str = Body("", max_length=30), timeout: bool = Body(False), agents_free: int | None = Body(None, ge=0), queue_length: int | None = Body(None, ge=0),
             db: Session = Depends(get_db)):
    s = db.get(IvrSession, sid)
    if not s:
        raise HTTPException(404, "No such session")
    out = _inst(lambda: ivr.step(db, s, digits, timeout, agents_free, queue_length))
    db.commit()
    return out


@router.post("/{sid}/hangup", dependencies=[Depends(telephony_auth)])
def rt_hangup(sid: str, db: Session = Depends(get_db)):
    s = db.get(IvrSession, sid)
    if s:
        ivr.end_abandoned(db, s)
        db.commit()
    return {"ok": True}


# ---------------- designer ----------------
def _flow(f: IvrFlow | None):
    if not f:
        return None
    return {"id": f.id, "version": f.version, "status": f.status, "definition": f.definition, "edited_by": f.edited_by, "edited_at": f.edited_at.isoformat(timespec="minutes"),
            "published_by": f.published_by, "published_at": f.published_at.isoformat(timespec="minutes") if f.published_at else None, "note": f.change_note,
            "validation": ivr.validate(f.definition)}


@router.get("/flow")
def get_flow(user: User = Depends(require(*VIEW)), db: Session = Depends(get_db)):
    pub = ivr.published(db)
    db.commit()
    draft = db.scalar(select(IvrFlow).where(IvrFlow.status == "draft").order_by(IvrFlow.version.desc()).limit(1))
    hist = [{"id": f.id, "version": f.version, "status": f.status, "edited_by": f.edited_by, "published_by": f.published_by, "note": f.change_note,
             "published_at": f.published_at.isoformat(timespec="minutes") if f.published_at else None} for f in db.scalars(select(IvrFlow).order_by(IvrFlow.version.desc()).limit(20))]
    return {"published": _flow(pub), "draft": _flow(draft), "history": hist, "can_edit": user.role in EDIT, "languages": list(ivr.LANGS),
            "types": sorted(ivr.TYPES), "actions": sorted(ivr.ACTIONS), "conditions": sorted(ivr.CONDITIONS)}


@router.post("/flow/validate")
def validate_flow(definition: dict = Body(..., embed=True), user: User = Depends(require(*VIEW))):
    return ivr.validate(definition)


@router.post("/flow/draft")
def save_draft(request: Request, definition: dict = Body(...), note: str = Body("", max_length=300), user: User = Depends(require(*EDIT)), db: Session = Depends(get_db)):
    if not isinstance(definition.get("nodes"), dict) or not isinstance(definition.get("prompts"), dict):
        raise HTTPException(422, "definition needs nodes and prompts")
    f, v = ivr.save_draft(db, definition, user.username, note)
    audit(db, user, "ivr_draft_saved", f"v{f.version}", note[:200], request.client.host if request.client else None)
    db.commit()
    return _flow(f)


@router.post("/flow/{fid}/publish")
def publish(fid: int, request: Request, user: User = Depends(require(*EDIT)), db: Session = Depends(get_db)):
    f = db.get(IvrFlow, fid)
    if not f:
        raise HTTPException(404, "No such flow")
    try:
        ivr.publish(db, f, user.username)
    except PermissionError as e:
        raise HTTPException(403, str(e))
    except ivr.FlowError as e:
        raise HTTPException(422, str(e))
    audit(db, user, "ivr_published", f"v{f.version}", f.change_note, request.client.host if request.client else None)
    db.commit()
    return _flow(f)


@router.post("/flow/{fid}/discard")
def discard(fid: int, request: Request, user: User = Depends(require(*EDIT)), db: Session = Depends(get_db)):
    f = db.get(IvrFlow, fid)
    if not f or f.status != "draft":
        raise HTTPException(404, "No such draft")
    f.status = "retired"
    f.change_note = (f.change_note or "") + " (discarded)"
    audit(db, user, "ivr_draft_discarded", f"v{f.version}", ip=request.client.host if request.client else None)
    db.commit()
    return {"ok": True}


@router.get("/telephony/ivr-prompts", include_in_schema=False)
def ivr_prompt_texts(db: Session = Depends(get_db), _=Depends(telephony_auth)):
    """For the phone server's prompt generator (infra/asterisk/make-prompts.sh)."""
    from . import db as dbm
    dbm.scope(db, "fastpay")
    f = ivr.published(db)
    return {"languages": ivr.voice_texts(f.definition if f else ivr.DEFAULT_FLOW)}


@router.get("/prompts.csv")
def prompts_csv(which: str = "published", user: User = Depends(require(*VIEW)), db: Session = Depends(get_db)):
    f = db.scalar(select(IvrFlow).where(IvrFlow.status == "draft").order_by(IvrFlow.version.desc()).limit(1)) if which == "draft" else ivr.published(db)
    if not f:
        raise HTTPException(404, "No draft")
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=["key", "language", "file", "status", "english", "text", "used"])
    w.writeheader()
    for r in ivr.prompt_sheet(f.definition):
        w.writerow(r)
    return Response("﻿" + buf.getvalue(), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="ivr_prompts_v{f.version}.csv"'})


# ---------------- simulator ----------------
@router.post("/simulate/start")
def sim_start(caller: str = Body(""), which: str = Body("published"), business_hours: bool | None = Body(None), user: User = Depends(require(*VIEW)), db: Session = Depends(get_db)):
    fid = None
    if which == "draft":
        d = db.scalar(select(IvrFlow).where(IvrFlow.status == "draft").order_by(IvrFlow.version.desc()).limit(1))
        if not d:
            raise HTTPException(404, "No draft to test")
        if not ivr.validate(d.definition)["ok"]:
            raise HTTPException(422, "Fix the draft's errors before testing it")
        fid = d.id
    s, inst = _inst(lambda: ivr.start(db, f"SIM-{user.username}-{int(datetime.utcnow().timestamp())}", caller or None, test=True, force_hours=business_hours, flow_id=fid))
    db.commit()
    return {**inst, "customer_id": s.customer_id}


@router.post("/simulate/{sid}/input")
def sim_input(sid: str, digits: str = Body("", max_length=30), timeout: bool = Body(False), agents_free: int = Body(1, ge=0), user: User = Depends(require(*VIEW)), db: Session = Depends(get_db)):
    s = db.get(IvrSession, sid)
    if not s or not s.test:
        raise HTTPException(404, "No such test session")
    out = _inst(lambda: ivr.step(db, s, digits, timeout, agents_free))
    db.commit()
    return {**out, "path": s.path}


@router.get("/sessions")
def sessions(limit: int = 50, user: User = Depends(require(*VIEW)), db: Session = Depends(get_db)):
    return [{"id": s.id, "started": s.started_at.isoformat(timespec="seconds"), "language": s.language, "intent": s.intent, "outcome": s.outcome, "status": s.status,
             "customer_id": s.customer_id, "steps": len(s.path or []), "path": s.path}
            for s in db.scalars(select(IvrSession).where(IvrSession.test.is_(False)).order_by(IvrSession.started_at.desc()).limit(min(limit, 200)))]


# ------------------------------------------------------------------ AI voice agent: text test (no phone line, no speech)
@router.post("/agent-test/start")
def agent_test_start(request: Request, language: str = Body("English"), customer_id: str | None = Body(None), user: User = Depends(require("admin", "manager", "supervisor")),
                     db: Session = Depends(get_db)):
    from . import voice_agent as va
    from .models import Customer
    if customer_id and not db.get(Customer, customer_id):
        raise HTTPException(404, "No such customer")
    s = va.create(db, language, customer_id=customer_id or None, test=True, user=user.username)
    say = va.opening(db, s, live=False)
    live = va.readiness(db, language, live=True)
    audit(db, user, "voice_agent_test", s.id, language)
    db.commit()
    return {"id": s.id, "say": say, "live_ready": live is None, "live_note": live or "On a real call the agent would talk in this language.", **_va_state(s)}


@router.post("/agent-test/{sid}/say")
def agent_test_say(sid: str, text: str = Body(..., embed=True, max_length=500), user: User = Depends(require("admin", "manager", "supervisor")), db: Session = Depends(get_db)):
    from . import voice_agent as va
    from .models import VoiceSession
    s = db.get(VoiceSession, sid)
    if not s or not s.test or s.created_by != user.username:
        raise HTTPException(404, "No such test conversation")
    out = va.turn(db, s, text, 1.0, user=user.username)
    if out["done"]:
        va.finish(db, s)
    db.commit()
    return {**out, **_va_state(s)}


def _va_state(s) -> dict:
    return {"status": s.status, "outcome": s.outcome, "handover_reason": s.handover_reason, "queue": s.queue, "priority": s.priority, "intent": s.intent,
            "verified": bool((s.state or {}).get("verified")), "transcript": s.transcript}
