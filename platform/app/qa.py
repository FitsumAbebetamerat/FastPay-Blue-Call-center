"""9.1: quality assurance: evaluation forms with weighted sections and questions, scoring, disputes, coaching and history.

Scoring
  question  yes/no: yes = full marks; scale 0..max: value / max; "na" (if allowed) leaves the question out
  section   sum(question fraction x question weight) / sum(weights of the questions answered) -> 0..100
  total     sections weighted by their weight (sections with nothing answered are left out) -> 0..100
  critical  a critical question answered "no" (or 0) makes the whole evaluation 0 and failed, whatever else was scored
An evaluation moves draft -> submitted (the agent sees it) -> acknowledged, or disputed -> final (a reviewer decides, and may
change answers; every change is kept in its history).
"""
from __future__ import annotations

import random
import re
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import settings_store
from .models import Call, QaCoaching, QaEvaluation, QaForm, User

EVALUATORS = ("supervisor", "manager", "admin")


class Refused(Exception):
    pass


def cfg(db: Session) -> dict:
    return settings_store.get(db, "quality")


# ---------------------------------------------------------------- forms
def check_form(v: dict) -> dict:
    name = (v.get("name") or "").strip()
    if not 3 <= len(name) <= 80:
        raise Refused("Form name: 3-80 characters")
    secs, seen = [], set()
    for i, s in enumerate(v.get("sections") or []):
        sn = (s.get("name") or "").strip()
        if not sn:
            raise Refused(f"Section {i + 1} needs a name")
        try:
            sw = float(s.get("weight", 1))
        except (TypeError, ValueError):
            raise Refused(f"{sn}: weight must be a number")
        if not 0 < sw <= 100:
            raise Refused(f"{sn}: weight 0-100 (more than 0)")
        qs = []
        for j, q in enumerate(s.get("questions") or []):
            text = (q.get("text") or "").strip()
            if not 3 <= len(text) <= 300:
                raise Refused(f"{sn}, question {j + 1}: 3-300 characters")
            kind = q.get("kind", "yesno")
            if kind not in ("yesno", "scale"):
                raise Refused(f"{sn}, question {j + 1}: yes/no or a scale")
            mx = int(q.get("max", 5)) if kind == "scale" else 1
            if kind == "scale" and not 2 <= mx <= 10:
                raise Refused(f"{sn}, question {j + 1}: a scale from 0 to 2-10")
            qw = float(q.get("weight", 1))
            if not 0 < qw <= 100:
                raise Refused(f"{sn}, question {j + 1}: weight 0-100 (more than 0)")
            qid = re.sub(r"[^a-z0-9_]", "", str(q.get("id") or "").lower())[:24] or f"q{i + 1}_{j + 1}"
            while qid in seen:
                qid += "x"
            seen.add(qid)
            qs.append({"id": qid, "text": text, "kind": kind, "max": mx, "weight": qw, "critical": bool(q.get("critical")),
                       "na": bool(q.get("na", True)) and not q.get("critical"), "guide": (q.get("guide") or "").strip()[:300]})
        if not qs:
            raise Refused(f"{sn}: add at least one question")
        secs.append({"name": sn[:80], "weight": sw, "questions": qs})
    if not secs:
        raise Refused("Add at least one section")
    pm = int(v.get("pass_mark", 80))
    if not 0 <= pm <= 100:
        raise Refused("Pass mark: 0-100")
    ch = v.get("channel", "any")
    if ch not in ("call", "message", "any"):
        raise Refused("Used for: call, message or any")
    return {"name": name, "description": (v.get("description") or "").strip()[:300] or None, "sections": secs, "pass_mark": pm, "channel": ch}


def save_form(db: Session, v: dict, by: str, form: QaForm | None = None) -> QaForm:
    """A new form, or a change: a form already used for an evaluation is kept, and the change becomes its next version."""
    c = check_form(v)
    if form is not None:
        used = db.scalar(select(QaEvaluation.id).where(QaEvaluation.form_id == form.id).limit(1))
        if not used:
            for k, val in c.items():
                setattr(form, k, val)
            return form
        form.active = False
        f = QaForm(family=form.family or form.id, version=form.version + 1, created_by=by, active=True, **c)
    else:
        f = QaForm(version=1, created_by=by, active=True, **c)
    db.add(f)
    db.flush()
    if f.family is None:
        f.family = f.id
    return f


STARTER = {"name": "Customer call (starter)", "description": "A starting point: change the questions and weights to your own standard.", "pass_mark": 80,
           "channel": "call", "sections": [
    {"name": "Opening and verification", "weight": 20, "questions": [
        {"id": "greet", "text": "Greeted the customer and gave their name", "kind": "yesno", "weight": 1},
        {"id": "verify", "text": "Verified the customer's identity before discussing the account", "kind": "yesno", "weight": 3, "critical": True}]},
    {"name": "Understanding and resolution", "weight": 50, "questions": [
        {"id": "listen", "text": "Understood the reason for the call (questions, summary)", "kind": "scale", "max": 5, "weight": 2},
        {"id": "accurate", "text": "Information given was accurate and complete", "kind": "scale", "max": 5, "weight": 3},
        {"id": "resolve", "text": "Resolved the request, or set clear next steps and a case", "kind": "scale", "max": 5, "weight": 3}]},
    {"name": "Compliance and records", "weight": 20, "questions": [
        {"id": "nocard", "text": "Did not ask for card numbers, PINs or passwords", "kind": "yesno", "weight": 2, "critical": True},
        {"id": "notes", "text": "Wrap-up code and notes recorded correctly", "kind": "yesno", "weight": 1}]},
    {"name": "Courtesy", "weight": 10, "questions": [
        {"id": "tone", "text": "Polite, patient and professional throughout", "kind": "scale", "max": 5, "weight": 1},
        {"id": "close", "text": "Offered further help and closed the call properly", "kind": "yesno", "weight": 1}]}]}


def ensure_starter(db: Session) -> None:
    if db.scalar(select(QaForm.id).limit(1)) is None:
        save_form(db, STARTER, "system")


def form_dict(f: QaForm) -> dict:
    return {"id": f.id, "family": f.family, "version": f.version, "name": f.name, "description": f.description, "sections": f.sections,
            "pass_mark": f.pass_mark, "channel": f.channel, "active": f.active, "questions": sum(len(s["questions"]) for s in f.sections)}


# ---------------------------------------------------------------- scoring
def score(form: QaForm, answers: dict) -> dict:
    total_w = total = 0.0
    secs, critical, missing = [], False, []
    for s in form.sections:
        got = w = 0.0
        for q in s["questions"]:
            a = (answers or {}).get(q["id"]) or {}
            v = a.get("value")
            if v is None or v == "":
                missing.append(q["text"])
                continue
            if v == "na":
                if not q.get("na"):
                    raise Refused(f"“{q['text']}” can't be not applicable")
                continue
            try:
                v = int(v)
            except (TypeError, ValueError):
                raise Refused(f"“{q['text']}”: answer with a number")
            if not 0 <= v <= q["max"]:
                raise Refused(f"“{q['text']}”: 0-{q['max']}")
            if q.get("critical") and v == 0:
                critical = True
            got += v / q["max"] * q["weight"]
            w += q["weight"]
        pct = round(got / w * 100, 1) if w else None
        secs.append({"name": s["name"], "weight": s["weight"], "score": pct})
        if pct is not None:
            total += pct * s["weight"]
            total_w += s["weight"]
    sc = 0.0 if critical else (round(total / total_w, 1) if total_w else None)
    return {"score": sc, "sections": secs, "critical": critical, "passed": None if sc is None else (not critical and sc >= form.pass_mark),
            "missing": missing}


# ---------------------------------------------------------------- evaluations
def evaluate(db: Session, form: QaForm, agent: User, by: User, answers: dict, comments: str, call_id: int | None = None,
             conversation_id: str | None = None, submit: bool = False, ev: QaEvaluation | None = None) -> QaEvaluation:
    if by.id == agent.id:
        raise Refused("You can't evaluate your own work")
    if call_id is not None:
        call = db.get(Call, call_id)
        if call is None:
            raise Refused("No such call")
        if call.agent_id and call.agent_id != agent.id:
            raise Refused("That call was handled by someone else")
    r = score(form, answers)
    if submit and r["missing"]:
        raise Refused(f"Answer every question before submitting ({len(r['missing'])} left), or mark it not applicable")
    if ev is None:
        ev = QaEvaluation(form_id=form.id, agent_id=agent.id, evaluator_id=by.id, call_id=call_id, conversation_id=conversation_id, history=[])
        db.add(ev)
    elif ev.status != "draft":
        raise Refused("Only drafts can be changed; a submitted evaluation is changed through a dispute")
    ev.answers, ev.section_scores, ev.score, ev.passed, ev.critical_failed = answers, r["sections"], r["score"], r["passed"], r["critical"]
    ev.comments = (comments or "").strip()[:4000] or None
    db.flush()
    if submit:
        ev.status, ev.submitted_at = "submitted", datetime.utcnow()
        ev.history = (ev.history or []) + [{"at": ev.submitted_at.isoformat(timespec="seconds"), "by": by.username, "what": f"submitted: {r['score']}"}]
        from . import updates
        updates.post(db, "quality", "A new quality evaluation of your work", f"Score {r['score']}% ({'passed' if r['passed'] else 'below the pass mark'}). "
                     "Open it to read the comments and acknowledge it, or dispute it.", user_id=agent.id, link="/self-service#quality", ref=f"qa{ev.id}")
    db.flush()
    return ev


def acknowledge(db: Session, ev: QaEvaluation, agent: User, comment: str | None) -> None:
    if ev.agent_id != agent.id or ev.status != "submitted":
        raise Refused("Only the agent acknowledges a submitted evaluation")
    ev.status, ev.acknowledged_at = "acknowledged", datetime.utcnow()
    ev.agent_comment = (comment or "").strip()[:2000] or None
    ev.history = (ev.history or []) + [{"at": ev.acknowledged_at.isoformat(timespec="seconds"), "by": agent.username, "what": "acknowledged"}]


def dispute(db: Session, ev: QaEvaluation, agent: User, reason: str) -> None:
    c = cfg(db)
    if ev.agent_id != agent.id or ev.status not in ("submitted", "acknowledged"):
        raise Refused("Only the agent disputes a submitted evaluation")
    if ev.submitted_at and datetime.utcnow() - ev.submitted_at > timedelta(days=int(c["dispute_days"])):
        raise Refused(f"Evaluations can be disputed within {c['dispute_days']} days")
    reason = (reason or "").strip()
    if len(reason) < 10:
        raise Refused("Say what you disagree with (10 characters or more)")
    ev.status, ev.dispute_reason = "disputed", reason[:2000]
    ev.history = (ev.history or []) + [{"at": datetime.utcnow().isoformat(timespec="seconds"), "by": agent.username, "what": "disputed"}]
    from . import updates
    updates.post(db, "quality", "A quality evaluation is disputed", f"Evaluation {ev.id}: {reason[:200]}", roles=("supervisor", "manager"),
                 link=f"/quality#eval={ev.id}", ref=f"qa-d{ev.id}")


def resolve(db: Session, ev: QaEvaluation, form: QaForm, by: User, outcome: str, answers: dict | None) -> None:
    if ev.status != "disputed":
        raise Refused("This evaluation isn't disputed")
    if by.id in (ev.agent_id,):
        raise Refused("You can't decide your own dispute")
    outcome = (outcome or "").strip()
    if len(outcome) < 5:
        raise Refused("Write the decision for the agent")
    old = ev.score
    if answers is not None:
        r = score(form, answers)
        if r["missing"]:
            raise Refused("Answer every question")
        ev.answers, ev.section_scores, ev.score, ev.passed, ev.critical_failed = answers, r["sections"], r["score"], r["passed"], r["critical"]
    ev.status, ev.dispute_outcome, ev.resolved_at, ev.resolved_by = "final", outcome[:2000], datetime.utcnow(), by.username
    ev.history = (ev.history or []) + [{"at": ev.resolved_at.isoformat(timespec="seconds"), "by": by.username,
                                        "what": f"dispute decided: {old} -> {ev.score}" if old != ev.score else "dispute decided: score kept"}]
    from . import updates
    updates.post(db, "quality", "Your dispute was decided", f"Score {ev.score}%. {outcome[:200]}", user_id=ev.agent_id, link="/self-service#quality",
                 ref=f"qa-r{ev.id}")


def ev_dict(db: Session, ev: QaEvaluation, for_agent: bool = False) -> dict:
    f = db.get(QaForm, ev.form_id)
    ag, by = db.get(User, ev.agent_id), db.get(User, ev.evaluator_id)
    d = {"id": ev.id, "form": f.name if f else "?", "form_id": ev.form_id, "form_version": f.version if f else None, "agent": ag.full_name if ag else "?",
         "agent_id": ev.agent_id, "evaluator": by.full_name if by else "?", "call_id": ev.call_id, "conversation_id": ev.conversation_id,
         "score": ev.score, "passed": ev.passed, "critical_failed": ev.critical_failed, "sections": ev.section_scores, "answers": ev.answers,
         "comments": ev.comments, "status": ev.status, "agent_comment": ev.agent_comment, "dispute_reason": ev.dispute_reason,
         "dispute_outcome": ev.dispute_outcome, "history": ev.history or [], "created_at": ev.created_at.isoformat(timespec="minutes"),
         "submitted_at": ev.submitted_at.isoformat(timespec="minutes") if ev.submitted_at else None,
         "coaching": [coach_dict(db, c) for c in db.scalars(select(QaCoaching).where(QaCoaching.evaluation_id == ev.id))]}
    if for_agent and not cfg(db).get("agents_see_evaluator", True):
        d["evaluator"] = "Quality team"
    if f:
        d["questions"] = f.sections
    return d


# ---------------------------------------------------------------- coaching
def coach(db: Session, agent: User, by: User, topic: str, notes: str, actions: str, due_day, evaluation_id: int | None) -> QaCoaching:
    topic = (topic or "").strip()
    if not 3 <= len(topic) <= 120:
        raise Refused("Topic: 3-120 characters")
    if evaluation_id is not None:
        ev = db.get(QaEvaluation, evaluation_id)
        if ev is None or ev.agent_id != agent.id:
            raise Refused("That evaluation isn't this agent's")
    c = QaCoaching(agent_id=agent.id, coach_id=by.id, evaluation_id=evaluation_id, topic=topic, notes=(notes or "").strip()[:4000] or None,
                   actions=(actions or "").strip()[:2000] or None, due_day=due_day)
    db.add(c)
    db.flush()
    from . import updates
    updates.post(db, "quality", f"Coaching planned: {topic}", (actions or notes or "")[:200], user_id=agent.id, link="/self-service#quality", ref=f"coach{c.id}")
    return c


def coach_dict(db: Session, c: QaCoaching) -> dict:
    a, b = db.get(User, c.agent_id), db.get(User, c.coach_id)
    return {"id": c.id, "agent_id": c.agent_id, "agent": a.full_name if a else "?", "coach": b.full_name if b else "?", "topic": c.topic, "notes": c.notes,
            "actions": c.actions, "due_day": c.due_day.isoformat() if c.due_day else None, "status": c.status, "outcome": c.outcome,
            "evaluation_id": c.evaluation_id, "acknowledged": bool(c.agent_ack_at), "created_at": c.created_at.isoformat(timespec="minutes")}


# ---------------------------------------------------------------- sampling and results
def sample(db: Session, per_agent: int | None = None, days: int = 7, seed: int | None = None) -> list[dict]:
    """Calls to evaluate this week: a random choice from each agent's answered calls that nobody has evaluated yet."""
    per_agent = per_agent or int(cfg(db)["sample_per_agent_week"])
    since = datetime.utcnow() - timedelta(days=days)
    done = set(db.scalars(select(QaEvaluation.call_id).where(QaEvaluation.call_id.is_not(None))))
    by_agent: dict[int, list[Call]] = {}
    for c in db.scalars(select(Call).where(Call.started_at >= since, Call.agent_id.is_not(None), Call.is_test.is_(False), Call.handle_s > 30)):
        if c.id not in done:
            by_agent.setdefault(c.agent_id, []).append(c)
    rnd = random.Random(seed)
    out = []
    for aid, calls in by_agent.items():
        u = db.get(User, aid)
        have = db.scalar(select(func.count(QaEvaluation.id)).where(QaEvaluation.agent_id == aid, QaEvaluation.created_at >= since)) or 0
        for c in rnd.sample(calls, min(len(calls), max(0, per_agent - have))):
            out.append({"call_id": c.id, "agent_id": aid, "agent": u.full_name if u else "?", "started_at": c.started_at.isoformat(timespec="minutes"),
                        "queue": c.queue, "handle_s": c.handle_s, "csat": c.csat, "intent": c.intent})
    return out


def results(db: Session, days: int = 30) -> dict:
    since = datetime.utcnow() - timedelta(days=days)
    rows = list(db.scalars(select(QaEvaluation).where(QaEvaluation.status != "draft", QaEvaluation.submitted_at >= since)))
    agents: dict[int, list[QaEvaluation]] = {}
    for e in rows:
        agents.setdefault(e.agent_id, []).append(e)
    per = []
    for aid, es in agents.items():
        u = db.get(User, aid)
        sc = [e.score for e in es if e.score is not None]
        per.append({"agent_id": aid, "agent": u.full_name if u else "?", "evaluations": len(es), "average": round(sum(sc) / len(sc), 1) if sc else None,
                    "passed": sum(1 for e in es if e.passed), "critical": sum(1 for e in es if e.critical_failed),
                    "disputed": sum(1 for e in es if e.dispute_reason), "lowest": min(sc) if sc else None})
    per.sort(key=lambda r: (r["average"] is None, r["average"] or 0))
    sc = [e.score for e in rows if e.score is not None]
    return {"days": days, "evaluations": len(rows), "average": round(sum(sc) / len(sc), 1) if sc else None,
            "pass_rate": round(100 * sum(1 for e in rows if e.passed) / len(rows), 1) if rows else None,
            "disputes_open": sum(1 for e in rows if e.status == "disputed"), "agents": per}
