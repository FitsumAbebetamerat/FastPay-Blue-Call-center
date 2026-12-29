"""9.1: quality (/api/quality), satisfaction surveys (/api/quality/surveys) and the public survey page (/s/<id>)."""
from __future__ import annotations

import hashlib
import html
import secrets
from datetime import date

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import db as dbm, qa, roles, settings_store, surveys
from .db import get_db
from .models import Call, QaCoaching, QaEvaluation, QaForm, SurveyInvite, User
from .security import audit, client_ip, current_user, require

router = APIRouter(prefix="/api/quality")
public = APIRouter()
EVAL = require("supervisor", "manager", "admin")
VIEW = require("supervisor", "manager", "admin", "auditor")


def _r(e: Exception, code: int = 422):
    raise HTTPException(code, str(e))


def _agent(db: Session, uid: int) -> User:
    u = db.get(User, uid)
    if u is None or not u.active:
        raise HTTPException(404, "No such person")
    return u


def _may_see(user: User, ev: QaEvaluation) -> bool:
    return ev.agent_id == user.id or user.role in ("supervisor", "manager", "admin") or roles.profile_name(user) == "auditor"


# ---------------------------------------------------------------- forms
@router.get("/forms")
def forms(all: bool = False, user: User = Depends(VIEW), db: Session = Depends(get_db)):
    qa.ensure_starter(db)
    db.commit()
    st = select(QaForm).order_by(QaForm.name, QaForm.version.desc())
    if not all:
        st = st.where(QaForm.active.is_(True))
    return {"forms": [qa.form_dict(f) for f in db.scalars(st)]}


@router.post("/forms")
def save_form(request: Request, value: dict = Body(..., embed=True), form_id: int | None = Body(None), user: User = Depends(require("manager", "admin")),
              db: Session = Depends(get_db)):
    f = db.get(QaForm, form_id) if form_id else None
    if form_id and f is None:
        raise HTTPException(404, "No such form")
    try:
        f = qa.save_form(db, value, user.username, f)
    except qa.Refused as e:
        _r(e)
    audit(db, user, "qa_form_saved", str(f.id), f"{f.name} v{f.version}", client_ip(request))
    db.commit()
    return qa.form_dict(f)


@router.post("/forms/{fid}/retire")
def retire_form(fid: int, request: Request, user: User = Depends(require("manager", "admin")), db: Session = Depends(get_db)):
    f = db.get(QaForm, fid)
    if f is None:
        raise HTTPException(404, "No such form")
    f.active = False
    audit(db, user, "qa_form_retired", str(f.id), f.name, client_ip(request))
    db.commit()
    return {"ok": True}


# ---------------------------------------------------------------- evaluations
@router.get("/sample")
def sample(user: User = Depends(VIEW), db: Session = Depends(get_db)):
    return {"calls": qa.sample(db)}


@router.get("/evaluations")
def evaluations(agent_id: int | None = None, status: str | None = None, days: int = 90, user: User = Depends(current_user), db: Session = Depends(get_db)):
    from datetime import datetime, timedelta
    st = select(QaEvaluation).where(QaEvaluation.created_at >= datetime.utcnow() - timedelta(days=max(1, min(days, 730)))).order_by(QaEvaluation.id.desc())
    mine = user.role not in ("supervisor", "manager", "admin") and roles.profile_name(user) != "auditor"
    if mine:
        st = st.where(QaEvaluation.agent_id == user.id, QaEvaluation.status != "draft")
    elif agent_id:
        st = st.where(QaEvaluation.agent_id == agent_id)
    if status:
        st = st.where(QaEvaluation.status == status)
    return {"evaluations": [qa.ev_dict(db, e, for_agent=mine) for e in db.scalars(st.limit(300))]}


@router.get("/evaluations/{eid}")
def evaluation(eid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    ev = db.get(QaEvaluation, eid)
    if ev is None or not _may_see(user, ev) or (ev.agent_id == user.id and ev.status == "draft"):
        raise HTTPException(404, "No such evaluation")
    d = qa.ev_dict(db, ev, for_agent=ev.agent_id == user.id)
    if ev.call_id:
        c = db.get(Call, ev.call_id)
        if c:
            d["call"] = {"id": c.id, "started_at": c.started_at.isoformat(timespec="minutes"), "queue": c.queue, "handle_s": c.handle_s,
                         "intent": c.intent, "csat": c.csat, "summary": c.summary, "has_recording": bool(c.recording and not c.recording_purged_at)}
    return d


@router.post("/evaluations")
def save_evaluation(request: Request, form_id: int = Body(...), agent_id: int = Body(...), answers: dict = Body({}), comments: str = Body(""),
                    call_id: int | None = Body(None), conversation_id: str | None = Body(None), submit: bool = Body(False),
                    evaluation_id: int | None = Body(None), user: User = Depends(EVAL), db: Session = Depends(get_db)):
    f = db.get(QaForm, form_id)
    if f is None:
        raise HTTPException(404, "No such form")
    ev = db.get(QaEvaluation, evaluation_id) if evaluation_id else None
    if evaluation_id and (ev is None or ev.evaluator_id != user.id):
        raise HTTPException(404, "No such draft of yours")
    if ev is None and not f.active:
        raise HTTPException(422, "That form was replaced by a newer version")
    try:
        ev = qa.evaluate(db, f, _agent(db, agent_id), user, answers, comments, call_id, conversation_id, submit, ev)
    except qa.Refused as e:
        _r(e)
    audit(db, user, "qa_evaluation_submitted" if submit else "qa_evaluation_saved", str(ev.id), f"agent {agent_id}: {ev.score}", client_ip(request))
    db.commit()
    return {"id": ev.id, "score": ev.score, "passed": ev.passed, "status": ev.status, "sections": ev.section_scores}


@router.post("/evaluations/{eid}/acknowledge")
def acknowledge(eid: int, comment: str = Body("", embed=True), user: User = Depends(current_user), db: Session = Depends(get_db)):
    ev = db.get(QaEvaluation, eid)
    if ev is None:
        raise HTTPException(404, "No such evaluation")
    try:
        qa.acknowledge(db, ev, user, comment)
    except qa.Refused as e:
        _r(e, 403)
    db.commit()
    return {"ok": True}


@router.post("/evaluations/{eid}/dispute")
def dispute(eid: int, request: Request, reason: str = Body(..., embed=True), user: User = Depends(current_user), db: Session = Depends(get_db)):
    ev = db.get(QaEvaluation, eid)
    if ev is None:
        raise HTTPException(404, "No such evaluation")
    try:
        qa.dispute(db, ev, user, reason)
    except qa.Refused as e:
        _r(e)
    audit(db, user, "qa_disputed", str(eid), reason[:200], client_ip(request))
    db.commit()
    return {"ok": True}


@router.post("/evaluations/{eid}/resolve")
def resolve(eid: int, request: Request, outcome: str = Body(...), answers: dict | None = Body(None), user: User = Depends(EVAL), db: Session = Depends(get_db)):
    ev = db.get(QaEvaluation, eid)
    if ev is None:
        raise HTTPException(404, "No such evaluation")
    try:
        qa.resolve(db, ev, db.get(QaForm, ev.form_id), user, outcome, answers)
    except qa.Refused as e:
        _r(e)
    audit(db, user, "qa_dispute_decided", str(eid), f"{ev.score}: {outcome[:150]}", client_ip(request))
    db.commit()
    return {"ok": True, "score": ev.score}


# ---------------------------------------------------------------- coaching
@router.get("/coaching")
def coaching(agent_id: int | None = None, user: User = Depends(current_user), db: Session = Depends(get_db)):
    st = select(QaCoaching).order_by(QaCoaching.id.desc())
    if user.role not in ("supervisor", "manager", "admin"):
        st = st.where(QaCoaching.agent_id == user.id)
    elif agent_id:
        st = st.where(QaCoaching.agent_id == agent_id)
    return {"coaching": [qa.coach_dict(db, c) for c in db.scalars(st.limit(300))]}


@router.post("/coaching")
def new_coaching(request: Request, agent_id: int = Body(...), topic: str = Body(...), notes: str = Body(""), actions: str = Body(""),
                 due_day: str | None = Body(None), evaluation_id: int | None = Body(None), user: User = Depends(EVAL), db: Session = Depends(get_db)):
    try:
        d = date.fromisoformat(due_day) if due_day else None
        c = qa.coach(db, _agent(db, agent_id), user, topic, notes, actions, d, evaluation_id)
    except ValueError:
        raise HTTPException(422, "Due date: YYYY-MM-DD")
    except qa.Refused as e:
        _r(e)
    audit(db, user, "coaching_planned", str(c.id), f"agent {agent_id}: {topic[:80]}", client_ip(request))
    db.commit()
    return qa.coach_dict(db, c)


@router.post("/coaching/{cid}")
def update_coaching(cid: int, request: Request, status: str | None = Body(None), outcome: str | None = Body(None), acknowledge: bool = Body(False),
                    user: User = Depends(current_user), db: Session = Depends(get_db)):
    from datetime import datetime
    c = db.get(QaCoaching, cid)
    if c is None or (c.agent_id != user.id and user.role not in ("supervisor", "manager", "admin")):
        raise HTTPException(404, "No such coaching")
    if acknowledge:
        if c.agent_id != user.id:
            raise HTTPException(403, "Only the agent acknowledges their coaching")
        c.agent_ack_at = datetime.utcnow()
    if status:
        if user.role not in ("supervisor", "manager", "admin"):
            raise HTTPException(403, "Coaches change the status")
        if status not in ("planned", "done", "cancelled"):
            raise HTTPException(422, "planned, done or cancelled")
        c.status, c.outcome = status, (outcome or c.outcome or "").strip()[:4000] or None
        c.done_at = datetime.utcnow() if status == "done" else None
    audit(db, user, "coaching_updated", str(cid), status or "acknowledged", client_ip(request))
    db.commit()
    return qa.coach_dict(db, c)


@router.get("/results")
def results(days: int = 30, user: User = Depends(VIEW), db: Session = Depends(get_db)):
    return {"quality": qa.results(db, max(1, min(days, 365))), "satisfaction": surveys.results(db, max(1, min(days, 365)))}


@router.get("/settings")
def get_settings_(user: User = Depends(VIEW), db: Session = Depends(get_db)):
    s = dict(surveys.cfg(db))
    s["app_key_set"] = bool(s.pop("app_key_hash", ""))
    return {"quality": qa.cfg(db), "surveys": s, "can_edit": user.role in ("manager", "admin"), "public_url": surveys.base_url(db)}


@router.post("/settings")
def save_settings(request: Request, quality: dict | None = Body(None), surveys_: dict | None = Body(None, alias="surveys"),
                  user: User = Depends(require("manager", "admin")), db: Session = Depends(get_db)):
    if quality is not None:
        v = {**qa.cfg(db), **quality}
        try:
            v = {"dispute_days": int(v["dispute_days"]), "agents_see_evaluator": bool(v["agents_see_evaluator"]),
                 "sample_per_agent_week": int(v["sample_per_agent_week"]), "coaching_below": int(v["coaching_below"])}
        except (KeyError, TypeError, ValueError):
            raise HTTPException(422, "Quality: numbers for days and counts")
        if not (0 <= v["dispute_days"] <= 60 and 0 <= v["sample_per_agent_week"] <= 50 and 0 <= v["coaching_below"] <= 100):
            raise HTTPException(422, "Dispute within 0-60 days; 0-50 calls a week per agent; coaching threshold 0-100")
        settings_store.put(db, "quality", v, user.username)
    if surveys_ is not None:
        cur = surveys.cfg(db)
        v = {**cur, **{k: x for k, x in surveys_.items() if k != "app_key_hash"}}
        try:
            for k in ("enabled", "after_calls", "after_conversations", "sms", "whatsapp", "telegram", "email", "ask_comment", "low_score_case"):
                v[k] = bool(v[k])
            for k in ("delay_minutes", "cooldown_days", "expires_hours", "quiet_from", "quiet_to", "low_score"):
                v[k] = int(v[k])
            v["sample_percent"] = float(v["sample_percent"])
        except (KeyError, TypeError, ValueError):
            raise HTTPException(422, "Surveys: numbers for minutes, days, hours and percent")
        q = str(v.get("question") or "").strip()
        if not (0 <= v["sample_percent"] <= 100 and 0 <= v["delay_minutes"] <= 1440 and 0 <= v["cooldown_days"] <= 365 and 1 <= v["expires_hours"] <= 720
                and 0 <= v["quiet_from"] <= 23 and 0 <= v["quiet_to"] <= 23 and 1 <= v["low_score"] <= 4 and 10 <= len(q) <= 200):
            raise HTTPException(422, "Share 0-100%; wait 0-1440 minutes; cool-down 0-365 days; link 1-720 hours; quiet hours 0-23; low score 1-4; question 10-200 characters")
        pu = str(v.get("public_url") or "").strip().rstrip("/")
        if pu and not pu.startswith("https://"):
            raise HTTPException(422, "The public address must start with https://")
        v["question"], v["public_url"] = q, pu
        settings_store.put(db, "surveys", v, user.username)
    audit(db, user, "setting_changed", "quality/surveys", "", client_ip(request))
    db.commit()
    return get_settings_(user, db)


@router.post("/surveys/app-key")
def new_app_key(request: Request, user: User = Depends(require("manager", "admin")), db: Session = Depends(get_db)):
    """A key for FastPay's mobile app to send in-app survey answers; shown once, stored only as a hash."""
    k = "fcs_" + secrets.token_urlsafe(30)
    v = dict(surveys.cfg(db))
    v["app_key_hash"] = hashlib.sha256(k.encode()).hexdigest()
    settings_store.put(db, "surveys", v, user.username)
    audit(db, user, "survey_app_key_created", "surveys", "", client_ip(request))
    db.commit()
    return {"key": k}


@router.get("/surveys/answers")
def survey_answers(days: int = 30, agent_id: int | None = None, user: User = Depends(VIEW), db: Session = Depends(get_db)):
    from datetime import datetime, timedelta
    st = select(SurveyInvite).where(SurveyInvite.status == "answered", SurveyInvite.answered_at >= datetime.utcnow() - timedelta(days=max(1, min(days, 365))))
    if agent_id:
        st = st.where(SurveyInvite.agent_id == agent_id)
    return {"answers": [{"id": r.id[:6] + "…", "channel": r.channel, "source": r.source, "rating": r.rating, "comment": r.comment, "agent_id": r.agent_id,
                         "customer_id": r.customer_id, "call_id": r.call_id, "case": r.followup_case_id, "at": r.answered_at.isoformat(timespec="minutes"),
                         "to": r.to_masked} for r in db.scalars(st.order_by(SurveyInvite.answered_at.desc()).limit(500))]}


# ---------------------------------------------------------------- the customer's side (no sign-in)
def _invite(token: str) -> tuple[SurveyInvite | None, str | None]:
    with dbm.system_session() as db:
        inv = db.get(SurveyInvite, token) if len(token) <= 24 else None
        return (inv, inv.tenant_id) if inv else (None, None)


PAGE = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex"><title>FastPay: how did we do?</title><style>
body{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;margin:0;background:#f4f6fa;color:#14213d}main{max-width:460px;margin:8vh auto;background:#fff;border-radius:16px;padding:28px 24px;box-shadow:0 4px 24px rgba(20,33,61,.08)}
h1{font-size:21px;margin:0 0 6px}p{color:#4b5563;line-height:1.5}.r{display:flex;gap:8px;margin:18px 0}.r label{flex:1}.r label{position:relative}.r input{position:absolute;opacity:0;width:1px;height:1px;pointer-events:none}
.r span{display:block;text-align:center;padding:14px 0;border:1.5px solid #cbd5e1;border-radius:12px;font-size:20px;font-weight:700;cursor:pointer}
.r input:checked+span{background:#14213d;color:#fff;border-color:#14213d}.r input:focus-visible+span{outline:3px solid #f59e0b}
.k{display:flex;justify-content:space-between;font-size:12.5px;color:#6b7280}textarea{width:100%;box-sizing:border-box;min-height:90px;border:1.5px solid #cbd5e1;border-radius:12px;padding:10px;font:inherit;margin-top:14px}
button{margin-top:16px;width:100%;padding:13px;border:0;border-radius:12px;background:#14213d;color:#fff;font-size:16px;font-weight:600}.e{color:#b42318}</style></head>
<body><main>%BODY%</main></body></html>"""


@public.get("/s/{token}", include_in_schema=False)
def survey_page(token: str):
    inv, tenant = _invite(token)
    if inv is None:
        return HTMLResponse(PAGE.replace("%BODY%", "<h1>This link isn't valid</h1><p>Please check the link in your message.</p>"), 404)
    from datetime import datetime
    if inv.status == "answered":
        return HTMLResponse(PAGE.replace("%BODY%", "<h1>Thank you</h1><p>We already have your answer.</p>"))
    if inv.status != "sent" or inv.expires_at < datetime.utcnow():
        return HTMLResponse(PAGE.replace("%BODY%", "<h1>This survey has closed</h1><p>Thank you for your time.</p>"))
    with dbm.system_session(tenant) as db:
        c = surveys.cfg(db)
    body = (f"<h1>{html.escape(c['question'])}</h1><p>1 is very unhappy, 5 is very happy.</p><form method='post' action='/s/{html.escape(token)}'>"
            "<div class='r' role='radiogroup' aria-label='Your rating'>" + "".join(f"<label><input type='radio' name='rating' value='{i}' required><span>{i}</span></label>" for i in range(1, 6))
            + "</div><div class='k'><span>Very unhappy</span><span>Very happy</span></div>"
            + ("<textarea name='comment' maxlength='1000' placeholder='Anything you would like to tell us? (optional)'></textarea>" if c["ask_comment"] else "")
            + "<button>Send</button></form><p style='font-size:12.5px;margin-top:18px'>Please don't write card numbers, PINs or passwords here.</p>")
    return HTMLResponse(PAGE.replace("%BODY%", body), headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY"})


@public.post("/s/{token}", include_in_schema=False)
async def survey_submit(token: str, request: Request):
    form = await request.form()
    inv, tenant = _invite(token)
    if inv is None:
        return HTMLResponse(PAGE.replace("%BODY%", "<h1>This link isn't valid</h1>"), 404)
    with dbm.system_session(tenant) as db:
        inv = db.get(SurveyInvite, token)
        try:
            surveys.answer(db, inv, form.get("rating"), str(form.get("comment") or ""), "web")
            db.commit()
        except surveys.Refused as e:
            return HTMLResponse(PAGE.replace("%BODY%", f"<h1>{html.escape(str(e))}</h1>"), 422 if "1 to 5" in str(e) else 200)
    return HTMLResponse(PAGE.replace("%BODY%", "<h1>Thank you</h1><p>Your answer helps us serve you better.</p>"))


@public.post("/api/public/surveys/app", include_in_schema=False)
def app_answer(request: Request, rating: int = Body(...), comment: str | None = Body(None), customer_id: str | None = Body(None),
               reference: str | None = Body(None), tenant: str | None = Body(None)):
    """FastPay's mobile app: an in-app survey answer (header X-App-Key)."""
    with dbm.system_session(tenant or settings_store.TENANT) as db:
        if not surveys.app_key_ok(db, request.headers.get("x-app-key")):
            raise HTTPException(401, "Wrong or missing app key")
        from .models import Customer
        if customer_id and db.get(Customer, customer_id) is None:
            raise HTTPException(404, "No such customer")
        inv = surveys._new(db, "app", "app", None, customer_id=customer_id)
        inv.to_masked = (reference or "")[:40] or None
        try:
            surveys.answer(db, inv, rating, comment, "app")
        except surveys.Refused as e:
            raise HTTPException(422, str(e))
        db.commit()
        return {"ok": True, "id": inv.id, "followup_case": inv.followup_case_id}
