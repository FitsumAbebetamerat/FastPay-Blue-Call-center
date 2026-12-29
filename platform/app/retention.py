"""9.2: how long each kind of data is kept, applied every night. Legal holds (customer, case, conversation, call) always win.

Recordings keep their own rule (Phone system › Queues › Keep recordings) and staff messages theirs (Messages settings); both
also respect customer holds. The audit log is append-only: the application can't delete it (the database owner can).
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from . import settings_store
from .models import (Call, Case, CaseNote, ChannelMessage, Conversation, CrmFile, DataRequest, LeaveRequest, LegalHold, MeetingParticipant, Meeting,
                     Notice, NoticeRead, QaCoaching, QaEvaluation, ShiftSwap, SmsMessage, SurveyInvite)

LABELS = {"call_transcripts": "Call transcripts and summaries", "conversations": "Closed conversations (all message channels)",
          "survey_answers": "Satisfaction survey answers", "sms_log": "Text message log", "closed_cases": "Closed cases, their notes and files",
          "notices": "Updates (the bell)", "meeting_attendance": "Meetings and attendance", "quality": "Quality evaluations and coaching",
          "leave_and_swaps": "Leave requests and shift swaps", "data_requests": "Closed data requests", "auth_log": "Sign-in log (file)"}
MIN_DAYS = {"closed_cases": 365, "data_requests": 365, "auth_log": 90}


def cfg(db: Session) -> dict:
    return settings_store.get(db, "retention")


def check(v: dict) -> dict:
    out = {}
    for k in LABELS:
        try:
            n = int(v[k])
        except (KeyError, TypeError, ValueError):
            raise ValueError(f"{LABELS[k]}: a number of days (0 = for ever)")
        if n < 0 or n > 36500 or (n and n < MIN_DAYS.get(k, 7)):
            raise ValueError(f"{LABELS[k]}: 0 (for ever) or {MIN_DAYS.get(k, 7)}-36500 days")
        out[k] = n
    return out


def _holds(db: Session) -> dict[str, set[str]]:
    h: dict[str, set[str]] = {"customer": set(), "case": set(), "conversation": set(), "call": set()}
    for x in db.scalars(select(LegalHold).where(LegalHold.released_at.is_(None))):
        h.setdefault(x.scope, set()).add(x.ref)
    return h


def run(db: Session, now: datetime | None = None) -> dict:
    now = now or datetime.utcnow()
    c, h, out = cfg(db), _holds(db), {}

    def cut(k):
        return now - timedelta(days=int(c[k])) if int(c.get(k) or 0) else None

    if (t := cut("call_transcripts")):
        n = 0
        for call in db.scalars(select(Call).where(Call.started_at < t, (Call.transcript.is_not(None)) | (Call.summary.is_not(None))).limit(20000)):
            if str(call.id) in h["call"] or (call.customer_id and call.customer_id in h["customer"]):
                continue
            call.transcript = call.summary = None
            n += 1
        out["call_transcripts"] = n
    if (t := cut("conversations")):
        n = 0
        for cv in db.scalars(select(Conversation).where(Conversation.status == "closed", Conversation.last_message_at < t).limit(5000)):
            if cv.id in h["conversation"] or (cv.customer_id and cv.customer_id in h["customer"]) or (cv.case_id and cv.case_id in h["case"]):
                continue
            from .channels import storage
            import shutil
            for m in db.scalars(select(ChannelMessage).where(ChannelMessage.conversation_id == cv.id)):
                if m.attachments:
                    shutil.rmtree(storage(m.id, cv.tenant_id), ignore_errors=True)
                db.delete(m)
            db.delete(cv)
            n += 1
        out["conversations"] = n
    if (t := cut("survey_answers")):
        n = 0
        for s in db.scalars(select(SurveyInvite).where(SurveyInvite.sent_at < t)):
            if s.customer_id and s.customer_id in h["customer"]:
                continue
            db.delete(s)
            n += 1
        out["survey_answers"] = n
    if (t := cut("sms_log")):
        out["sms_log"] = db.execute(delete(SmsMessage).where(SmsMessage.created_at < t)).rowcount
    if (t := cut("closed_cases")):
        n = 0
        from .crm import folder
        for case in db.scalars(select(Case).where(Case.resolved_at.is_not(None), Case.resolved_at < t, Case.status.in_(("closed", "resolved"))).limit(5000)):
            if case.id in h["case"] or (case.customer_id and case.customer_id in h["customer"]):
                continue
            for f in db.scalars(select(CrmFile).where(CrmFile.case_id == case.id)):
                (folder() / f.id).unlink(missing_ok=True)
                db.delete(f)
            db.execute(delete(CaseNote).where(CaseNote.case_id == case.id))
            db.delete(case)
            n += 1
        out["closed_cases"] = n
    if (t := cut("notices")):
        old = list(db.scalars(select(Notice.id).where(Notice.created_at < t)))
        if old:
            db.execute(delete(NoticeRead).where(NoticeRead.notice_id.in_(old)))
            db.execute(delete(Notice).where(Notice.id.in_(old)))
        out["notices"] = len(old)
    if (t := cut("meeting_attendance")):
        ms = list(db.scalars(select(Meeting.id).where(Meeting.created_at < t, Meeting.status.in_(("ended", "cancelled")))))
        if ms:
            db.execute(delete(MeetingParticipant).where(MeetingParticipant.meeting_id.in_(ms)))
            db.execute(delete(Meeting).where(Meeting.id.in_(ms)))
        out["meeting_attendance"] = len(ms)
    if (t := cut("quality")):
        n = db.execute(delete(QaCoaching).where(QaCoaching.created_at < t)).rowcount
        out["quality"] = n + db.execute(delete(QaEvaluation).where(QaEvaluation.created_at < t, QaEvaluation.status.in_(("acknowledged", "final", "submitted")))).rowcount
    if (t := cut("leave_and_swaps")):
        out["leave_and_swaps"] = (db.execute(delete(LeaveRequest).where(LeaveRequest.end_day < t.date())).rowcount
                                  + db.execute(delete(ShiftSwap).where(ShiftSwap.created_at < t)).rowcount)
    if (t := cut("data_requests")):
        out["data_requests"] = db.execute(delete(DataRequest).where(DataRequest.closed_at.is_not(None), DataRequest.closed_at < t)).rowcount
    if (t := cut("auth_log")):
        out["auth_log"] = _trim_auth_log(t)
    return out


def _trim_auth_log(t: datetime) -> int:
    """The sign-in log file (fail2ban reads it): lines older than the rule are dropped."""
    import os
    p = os.environ.get("CC_AUTH_LOG", "")
    if not p or not os.path.exists(p):
        return 0
    keep, gone = [], 0
    with open(p, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                when = datetime.fromisoformat(line[:19].replace(" ", "T"))
            except ValueError:
                keep.append(line)
                continue
            if when < t:
                gone += 1
            else:
                keep.append(line)
    if gone:
        with open(p + ".tmp", "w", encoding="utf-8") as f:
            f.writelines(keep)
        os.replace(p + ".tmp", p)
    return gone
