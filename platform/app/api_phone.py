"""Browser phones, the PBX staff sync and the supervisors' live board."""
from __future__ import annotations

import os

import httpx
from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy.orm import Session

from . import phone, telephony
from .api_v2 import telephony_auth
from .db import get_db
from .models import User
from .security import audit, current_user, require
from . import secrets_service as _sv

router = APIRouter(prefix="/api")


def _ip(request: Request) -> str | None:
    return request.client.host if request.client else None


@router.get("/phone/me")
def my_phone(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    import re
    import secrets
    from fastapi.responses import JSONResponse
    key = request.cookies.get("cc_dev", "")            # 8.10: this browser, for device approval and revocation
    new = not re.fullmatch(r"[0-9a-f]{32}", key)
    if new:
        key = secrets.token_hex(16)
    cfg = phone.browser_config(db, user, {"key": key, "ip": _ip(request), "agent": request.headers.get("user-agent", "")[:300]})
    if cfg.get("password"):
        audit(db, user, "phone_signin", cfg["extension"], "browser phone settings issued", _ip(request))
    db.commit()
    resp = JSONResponse(cfg)
    if new:
        resp.set_cookie("cc_dev", key, httponly=True, samesite="strict", secure=request.url.scheme == "https", max_age=400 * 86400, path="/api/phone")
    return resp


@router.get("/phone/auth", include_in_schema=False)
def phone_ws_auth(user: User = Depends(current_user)):
    """nginx auth_request for the phone WebSocket: only signed-in staff with a browser phone may open it."""
    if not phone.has_phone(user) or (user.phone_type or "browser") != "browser":
        raise HTTPException(403, "No browser phone")
    return Response(status_code=204)


@router.get("/phone/call/{uniqueid}")
def call_info(uniqueid: str, user: User = Depends(require(*phone.PHONE_ROLES)), db: Session = Depends(get_db)):
    r = phone.screen_pop(db, user, uniqueid)
    if r is None:
        raise HTTPException(404, "No such call in progress")
    return r


@router.get("/telephony/phones", dependencies=[Depends(telephony_auth)])
def pbx_phone_directory(db: Session = Depends(get_db)):
    """For FastCC: install-asterisk.sh --sync turns this into staff phones and queue members (no passwords here)."""
    return {"phones": phone.directory(db)}


# ------------------------------------------------------------------ supervisors' live board
LEAD = require(*phone.SUPERVISE)


@router.get("/live")
async def live_board(user: User = Depends(LEAD), db: Session = Depends(get_db)):
    b = phone.board(db)
    b["phones_online"] = await _phones_online()
    return b


async def _phones_online() -> list[str] | None:
    """Extensions whose phone is signed in to FastCC (ARI). None when the PBX isn't connected."""
    url = os.environ.get("CC_ARI_URL", "").rstrip("/")
    if not url:
        return None
    try:
        async with httpx.AsyncClient(timeout=3) as c:
            r = await c.get(f"{url}/ari/endpoints/PJSIP", auth=(os.environ.get("CC_ARI_USER", ""), _sv.secret("pbx/ari-password", "api_phone")))
        return sorted(e["resource"] for e in r.json() if e.get("state") == "online" and e.get("resource", "").isdigit())
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return None


@router.post("/live/monitor")
def start_monitor(request: Request, ext: str = Body(..., max_length=6), mode: str = Body(...), user: User = Depends(LEAD), db: Session = Depends(get_db)):
    """Records who listened to whom before the supervisor's phone dials the code; returns the code to dial."""
    if mode not in phone.MONITOR_CODES or not ext.isdigit():
        raise HTTPException(422, "mode must be listen, coach or join, and ext an extension")
    if ext == phone.extension(db, user):
        raise HTTPException(422, "You can't monitor your own phone")
    audit(db, user, f"call_{mode}", ext, f"{mode} on extension {ext}", _ip(request))
    db.commit()
    return {"dial": phone.MONITOR_CODES[mode] + ext}


@router.post("/live/agents/{uid}/{action}")
async def set_agent_queue(uid: int, action: str, request: Request, user: User = Depends(LEAD), db: Session = Depends(get_db)):
    """Supervisor pauses or resumes an agent's queue calls (e.g. after a hard call)."""
    if action not in ("pause", "resume"):
        raise HTTPException(404, "Not found")
    u = db.get(User, uid)
    if not u or not u.active or u.role not in phone.PHONE_ROLES:
        raise HTTPException(404, "No such staff member")
    old = u.status
    u.status = "break" if action == "pause" else "available"
    audit(db, user, f"agent_{action}", u.username, f"{old} -> {u.status} (by supervisor)", _ip(request))
    db.commit()
    r = await telephony.set_queue_state(phone.extension(db, u), action == "resume")
    return {"status": u.status, "pbx": r}
