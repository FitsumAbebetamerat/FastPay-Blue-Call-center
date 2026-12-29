"""8.6.3: Calls & recordings: find any call, see how it went, play or download its recording (audited)."""
from __future__ import annotations

from datetime import date, datetime, timedelta

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from . import recordings, regional, settings_store
from .db import get_db
from .models import Call, Recording, RecordingNote, User
from .security import audit, current_user, require

router = APIRouter(prefix="/api")
SEE = require("agent", "supervisor", "manager", "admin", "compliance")
OUTCOME = {"human": "Answered by a person", "ai": "Handled by the AI", "ai_then_human": "AI, then a person", "abandoned": "Caller hung up waiting"}


def _ip(r: Request):
    return r.client.host if r.client else None


def _mask(n: str | None, full: bool) -> str:
    if not n:
        return ""
    return n if full or len(n) < 7 else n[:4] + "•••" + n[-3:]


@router.get("/calls")
def calls(request: Request, day_from: str | None = None, day_to: str | None = None, q: str = "", agent: int | None = None, queue: str = "",
          direction: str = "", outcome: str = "", recorded: bool = False, page: int = 1, user: User = Depends(SEE), db: Session = Depends(get_db)):
    zone = regional.tz(db)
    today = regional.local_today(zone)
    try:
        d0 = date.fromisoformat(day_from) if day_from else today - timedelta(days=6)
        d1 = date.fromisoformat(day_to) if day_to else today
    except ValueError:
        raise HTTPException(422, "Dates look like 2026-12-29.")
    if d1 < d0:
        raise HTTPException(422, "The 'to' date is before the 'from' date.")
    if (d1 - d0).days > 92:
        raise HTTPException(422, "Choose at most 3 months at a time (use the Call detail records report for longer periods).")
    fr, to = regional.utc_bounds(d0, d1, zone)
    w = [Call.started_at >= fr, Call.started_at <= to, Call.is_test.is_not(True)]
    own_only = user.role == "agent"
    if own_only:
        w.append(Call.agent_id == user.id)
    elif agent:
        w.append(Call.agent_id == agent)
    if queue:
        w.append(Call.queue == queue)
    if direction in ("inbound", "outbound"):
        w.append(Call.direction == direction)
    if outcome in OUTCOME:
        w.append(Call.handled_by == outcome)
    if recorded:
        w += [Call.recording.is_not(None), Call.recording_purged_at.is_(None)]
    q = q.strip()
    if q:
        digits = "".join(ch for ch in q if ch.isdigit())
        conds = [Call.customer_id == q.upper(), Call.external_id == q]
        if len(digits) >= 6:
            conds.append(Call.caller.like(f"%{digits[-9:]}"))
        if len(q) >= 3 and not digits:                     # 8.7: words said in the call (transcripts)
            conds.append(Call.id.in_(select(Recording.call_id).where(Recording.transcript_text.ilike(f"%{q[:80]}%"))))
        w.append(or_(*conds))
    total = db.scalar(select(func.count()).select_from(Call).where(*w)) or 0
    page = max(1, page)
    rows = list(db.scalars(select(Call).where(*w).order_by(Call.started_at.desc()).offset((page - 1) * 50).limit(50)))
    names = {u.id: u.full_name for u in db.scalars(select(User).where(User.id.in_({c.agent_id for c in rows if c.agent_id})))} if rows else {}
    full = user.role in ("manager", "admin", "compliance")
    out = []
    for c in rows:
        st = recordings.state(c)
        out.append({"id": c.id, "call_id": c.external_id, "at": c.started_at.isoformat() + "Z", "direction": c.direction, "number": _mask(c.caller, full),
                    "customer": c.customer_id, "queue": c.queue, "service": c.service_line, "language": c.language, "outcome": OUTCOME.get(c.handled_by, c.handled_by),
                    "handled_by": c.handled_by, "agent": names.get(c.agent_id, ""), "wait_s": c.wait_s, "talk_s": c.handle_s, "wrap_up": c.disposition,
                    "csat": c.csat, "recording": st, "can_play": st == "ready" and recordings.can_listen(db, user, c)})
    return {"rows": out, "total": total, "page": page, "pages": max(1, -(-total // 50)), "from": d0.isoformat(), "to": d1.isoformat(),
            "can_download": recordings.can_download(db, user), "own_only": own_only, "keep_days": recordings.keep_days(db)}


@router.get("/calls/filters")
def filters(user: User = Depends(SEE), db: Session = Depends(get_db)):
    agents = [{"id": u.id, "name": u.full_name} for u in db.scalars(select(User).where(User.role.in_(("agent", "supervisor")), User.active.is_(True)).order_by(User.full_name))]
    queues = sorted({q for (q,) in db.execute(select(Call.queue).distinct()) if q})
    return {"agents": [] if user.role == "agent" else agents, "queues": queues, "outcomes": OUTCOME}


@router.get("/calls/{cid}/recording")
def play(cid: int, request: Request, download: bool = False, user: User = Depends(SEE), db: Session = Depends(get_db)):
    c = db.get(Call, cid)
    if not c:
        raise HTTPException(404, "No such call.")
    if not recordings.can_listen(db, user, c):
        raise HTTPException(403, "Your role can't listen to this recording. Supervisors, managers, compliance and administrators can; "
                                 "agents only their own calls, if an administrator allows it (Calls & recordings › Settings).")
    if download and not recordings.can_download(db, user):
        raise HTTPException(403, "Your role can listen but not download recordings (Calls & recordings › Settings).")
    st = recordings.state(c)
    if st != "ready":
        raise HTTPException(404, {"processing": "The recording is being processed (compressed, encrypted and fingerprinted): it is ready within a minute of the call ending.",
                                  "none": "This call wasn't recorded (recording is set per queue on Phone system › Queues, and for all calls in pbx.env).",
                                  "deleted": f"This recording was deleted by the keep-recordings rule on {c.recording_purged_at:%d %b %Y}." if c.recording_purged_at else "",
                                  "missing": "The recording file isn't on this server. If the phone server is a separate machine, set CC_RECORDINGS_DIR "
                                             "to a shared folder; otherwise it was removed by hand."}[st])
    if download or not request.headers.get("range", "").startswith("bytes=") or request.headers.get("range") == "bytes=0-":
        audit(db, user, "recording_downloaded" if download else "recording_played", f"call {c.external_id or c.id}", None, _ip(request))
        db.commit()
    try:
        got = recordings.audio_bytes(c)
        if not got:
            raise HTTPException(404, "The recording file isn't on this server any more.")
        data, mt = got
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001 - wrong key or damaged file
        raise HTTPException(409, "This recording can't be decrypted: the recording key (CC_RECORDING_KEY or the platform secret) differs from "
                                 "the one used when it was saved, or the file is damaged.")
    name = f"call-{(c.external_id or str(c.id)).replace('.', '-')}.{'mp3' if mt == 'audio/mpeg' else 'wav'}"
    hdr = {"Cache-Control": "no-store", "Accept-Ranges": "bytes",
           "Content-Disposition": f'{"attachment" if download else "inline"}; filename="{name}"'}
    rng = request.headers.get("range", "")
    if rng.startswith("bytes=") and not download:          # seeking in the player
        a, _, b = rng[6:].split(",")[0].partition("-")
        try:
            start = int(a) if a else max(0, len(data) - int(b))
            end = min(len(data) - 1, int(b)) if a and b else len(data) - 1
        except ValueError:
            start, end = 0, len(data) - 1
        if start >= len(data):
            return Response(status_code=416, headers={"Content-Range": f"bytes */{len(data)}"})
        return Response(data[start:end + 1], 206, media_type=mt, headers={**hdr, "Content-Range": f"bytes {start}-{end}/{len(data)}"})
    return Response(data, media_type=mt, headers=hdr)


@router.get("/recordings/settings")
def get_settings(user: User = Depends(require("admin", "manager", "compliance")), db: Session = Depends(get_db)):
    return {**settings_store.get(db, "recordings"), "keep_days": recordings.keep_days(db)}


@router.post("/recordings/settings")
def put_settings(request: Request, value: dict = Body(..., embed=True), user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    roles = {"supervisor", "manager", "admin", "compliance"}
    try:
        keep = int(value.get("keep_days", recordings.keep_days(db)))
    except (TypeError, ValueError):
        raise HTTPException(422, "Keep recordings: a number of days (0 = keep for ever).")
    if not 0 <= keep <= 3650:
        raise HTTPException(422, "Keep recordings: 0 (for ever) to 3650 days (10 years).")
    listen = [r for r in value.get("listen_roles") or [] if r in roles]
    if "compliance" not in listen:
        listen.append("compliance")             # compliance can always review recordings
    down = [r for r in value.get("download_roles") or [] if r in roles]
    new = {"agents_hear_own": bool(value.get("agents_hear_own")), "listen_roles": listen, "download_roles": down}
    for k in ("notice", "transcribe", "encrypt", "compress"):
        if k in value:
            new[k] = bool(value[k])
    try:
        new["pause_auto_resume_min"] = max(1, min(30, int(value.get("pause_auto_resume_min", settings_store.get(db, "recordings").get("pause_auto_resume_min", 3)))))
    except (TypeError, ValueError):
        raise HTTPException(422, "Pause limit: 1 to 30 minutes.")
    settings_store.put(db, "recordings", new, user.username)
    settings_store.put(db, "telephony", {"recording_retention_days": keep}, user.username)
    audit(db, user, "setting_changed", "recordings", f"keep {keep or 'for ever'} days; listen {', '.join(listen)}; download {', '.join(down) or 'nobody'}; "
          f"agents hear own {'yes' if new['agents_hear_own'] else 'no'}", _ip(request))
    db.commit()
    return {**new, "keep_days": keep}



# ------------------------------------------------------------------ 8.7: one call in full (player, transcript, notes, hold)
def _call_for(db: Session, user: User, cid: int) -> Call:
    c = db.get(Call, cid)
    if not c:
        raise HTTPException(404, "No such call.")
    if user.role == "agent" and c.agent_id != user.id:
        raise HTTPException(403, "Agents see their own calls only.")
    return c


@router.get("/calls/{cid}")
def call_detail(cid: int, user: User = Depends(SEE), db: Session = Depends(get_db)):
    c = _call_for(db, user, cid)
    r = db.scalar(select(Recording).where(Recording.call_id == c.id))
    can = recordings.can_listen(db, user, c)
    agent = db.get(User, c.agent_id) if c.agent_id else None
    notes = [{"id": n.id, "at_s": n.at_s, "text": n.text, "by": n.by, "created": n.created_at.isoformat() + "Z", "mine": n.by == (user.full_name or user.username)}
             for n in db.scalars(select(RecordingNote).where(RecordingNote.call_id == c.id).order_by(RecordingNote.at_s))] if can else []
    return {"id": c.id, "call_id": c.external_id, "at": c.started_at.isoformat() + "Z", "direction": c.direction, "queue": c.queue, "language": c.language,
            "intent": c.intent, "outcome": OUTCOME.get(c.handled_by, c.handled_by), "agent": agent.full_name if agent else "", "customer": c.customer_id,
            "number": _mask(c.caller, user.role in ("manager", "admin", "compliance")), "wait_s": c.wait_s, "talk_s": c.handle_s, "wrap_up": c.disposition,
            "csat": c.csat, "summary": (r.summary if r and r.summary else c.summary) if can else None,
            "recording": recordings.state(c), "can_play": can and recordings.state(c) == "ready", "can_download": recordings.can_download(db, user),
            "can_hold": user.role in ("compliance", "admin"),
            "audio": {"seconds": r.seconds, "channels": r.channels, "fmt": r.fmt, "encrypted": r.encrypted, "bytes": r.bytes, "peaks": r.peaks,
                      "processed": bool(r.processed_at), "sha256": r.sha256} if r and can else None,
            "hold": {"on": r.legal_hold, "reason": r.hold_reason, "by": r.hold_by, "at": r.hold_at.isoformat() + "Z" if r.hold_at else None} if r else {"on": False},
            "transcript": {"status": r.transcript_status if r else "pending", "segments": (r.transcript or []) if r and can else []},
            "pauses": recordings.pauses_for(db, c) if can else [], "notes": notes, "keep_days": recordings.keep_days(db)}


@router.get("/calls/{cid}/verify")
def verify(cid: int, request: Request, user: User = Depends(require("supervisor", "manager", "admin", "compliance")), db: Session = Depends(get_db)):
    c = _call_for(db, user, cid)
    out = recordings.verify(db, c)
    audit(db, user, "recording_verified", f"call {c.external_id or c.id}", out["state"], _ip(request))
    db.commit()
    return out


@router.post("/calls/{cid}/hold")
def hold(cid: int, request: Request, on: bool = Body(..., embed=True), reason: str = Body("", embed=True, max_length=200),
         user: User = Depends(require("compliance", "admin")), db: Session = Depends(get_db)):
    c = _call_for(db, user, cid)
    r = db.scalar(select(Recording).where(Recording.call_id == c.id))
    if not r:
        if not c.recording:
            raise HTTPException(409, "This call has no recording to hold.")
        r = Recording(call_id=c.id, file=c.recording, original=c.recording)
        db.add(r)
    if on and not reason.strip():
        raise HTTPException(422, "Say why the recording is on hold (a complaint, a dispute, an investigation): it is kept until the hold is lifted.")
    r.legal_hold, r.hold_reason = on, reason.strip()[:200] if on else None
    r.hold_by, r.hold_at = (user.full_name or user.username, datetime.utcnow()) if on else (None, None)
    audit(db, user, "recording_hold" if on else "recording_hold_lifted", f"call {c.external_id or c.id}", reason[:200] or None, _ip(request))
    db.commit()
    return {"on": r.legal_hold, "reason": r.hold_reason, "by": r.hold_by}


@router.post("/calls/{cid}/notes")
def add_note(cid: int, at_s: float = Body(..., embed=True, ge=0, le=86400), text: str = Body(..., embed=True, min_length=1, max_length=500),
             user: User = Depends(SEE), db: Session = Depends(get_db)):
    c = _call_for(db, user, cid)
    if not recordings.can_listen(db, user, c):
        raise HTTPException(403, "You can add notes only to recordings you can listen to.")
    n = RecordingNote(call_id=c.id, at_s=round(at_s, 1), text=text.strip(), by=user.full_name or user.username)
    db.add(n)
    db.commit()
    return {"id": n.id}


@router.delete("/calls/{cid}/notes/{nid}")
def del_note(cid: int, nid: int, user: User = Depends(SEE), db: Session = Depends(get_db)):
    n = db.get(RecordingNote, nid)
    if not n or n.call_id != cid:
        raise HTTPException(404, "That note no longer exists.")
    if n.by != (user.full_name or user.username) and user.role not in ("admin", "manager"):
        raise HTTPException(403, "Only the person who wrote a note (or a manager) can delete it.")
    db.delete(n)
    db.commit()
    return {"ok": True}


# ------------------------------------------------------------------ 8.7: pause the recording while card details are given
@router.get("/phone/recording")
def rec_status(user: User = Depends(SEE), db: Session = Depends(get_db)):
    return recordings.status(db, user)


@router.post("/phone/recording")
async def rec_pause(request: Request, action: str = Body(..., embed=True), reason: str = Body("", embed=True, max_length=80),
                    user: User = Depends(SEE), db: Session = Depends(get_db)):
    from . import ami, problems
    try:
        out = await recordings.pause(db, user, reason) if action == "pause" else await recordings.resume(db, user)
    except ValueError as e:
        raise HTTPException(409, str(e))
    except ami.AmiError as e:
        raise problems.Problem(503, "REC-PAUSE", str(e))
    audit(db, user, "recording_paused" if action == "pause" else "recording_resumed", "current call", reason or None, _ip(request))
    db.commit()
    return out
