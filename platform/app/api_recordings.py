"""8.6.3: Calls & recordings: find any call, see how it went, play or download its recording (audited)."""
from __future__ import annotations

from datetime import date, timedelta

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from . import recordings, regional, settings_store
from .db import get_db
from .models import Call, User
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
        raise HTTPException(404, {"none": "This call wasn't recorded (recording is set per queue on Phone system › Queues, and for all calls in pbx.env).",
                                  "deleted": f"This recording was deleted by the keep-recordings rule on {c.recording_purged_at:%d %b %Y}.",
                                  "missing": "The recording file isn't on this server. If the phone server is a separate machine, set CC_RECORDINGS_DIR "
                                             "to a shared folder; otherwise it was removed by hand."}[st])
    audit(db, user, "recording_downloaded" if download else "recording_played", f"call {c.external_id or c.id}", None, _ip(request))
    db.commit()
    p = recordings.path_of(c)
    name = f"call-{(c.external_id or str(c.id)).replace('.', '-')}{p.suffix}"
    return FileResponse(p, media_type="audio/wav" if p.suffix.lower() == ".wav" else "audio/mpeg", filename=name if download else None,
                        content_disposition_type="attachment" if download else "inline", headers={"Cache-Control": "no-store"})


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
    settings_store.put(db, "recordings", new, user.username)
    settings_store.put(db, "telephony", {"recording_retention_days": keep}, user.username)
    audit(db, user, "setting_changed", "recordings", f"keep {keep or 'for ever'} days; listen {', '.join(listen)}; download {', '.join(down) or 'nobody'}; "
          f"agents hear own {'yes' if new['agents_hear_own'] else 'no'}", _ip(request))
    db.commit()
    return {**new, "keep_days": keep}
