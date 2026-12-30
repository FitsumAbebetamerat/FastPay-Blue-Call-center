"""9.0: video calls and meetings.

FastCC decides who may join and when; the video server on this machine (LiveKit, open source, Apache 2.0) carries the
audio, video and screen sharing. A person gets a short-lived pass (a signed token) for one room only after FastCC lets
them in: the host and moderators come straight in, everyone else waits in the waiting room until a moderator admits them
(unless the meeting has no waiting room). Moderators can mute or remove people. Attendance comes from the video server's
own reports (who joined, when, for how long), not from the browser.

Relay for restrictive networks (TURN): coturn on this machine with short-lived credentials made from a shared secret, for
the browser phone and for meetings.

Settings: app.env (CC_MEET_API_KEY, CC_MEET_API_SECRET, CC_MEET_INTERNAL, CC_MEET_URL, CC_TURN_SECRET, CC_TURN_URLS,
CC_TURN_HOURS), written by the installer from /etc/fastpay-blue/media.env; rules in System settings (meetings).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from datetime import datetime, timedelta

import httpx
import jwt
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import settings_store
from .models import Meeting, MeetingParticipant, User
from . import secrets_service as _sv


class Refused(Exception):
    pass


def cfg(db: Session) -> dict:
    return settings_store.get(db, "meetings")


def key() -> str:
    return _sv.secret("meet/api-key", "meetings")


def _secret() -> str:
    return _sv.secret("meet/api-secret", "meetings")


def configured() -> bool:
    return bool(key() and len(_secret()) >= 32)


def internal() -> str:
    return os.environ.get("CC_MEET_INTERNAL", "http://127.0.0.1:7880").rstrip("/")


def public_url(request_host: str | None, https: bool) -> str:
    """Where browsers reach the video server: CC_MEET_URL, or this site's own address (nginx passes /rtc on)."""
    u = os.environ.get("CC_MEET_URL", "").strip()
    if u:
        return u
    return f"{'wss' if https else 'ws'}://{request_host or 'localhost'}"


ROOM_PREFIX = "fcc."


def room(m: Meeting) -> str:
    return ROOM_PREFIX + m.id


def identity(u: User) -> str:
    return f"u{u.id}"


# ---------------------------------------------------------------- passes (LiveKit access tokens)
def token(m: Meeting, u: User, moderator: bool, camera: bool, screen: bool = True, minutes: int = 10) -> str:
    """A pass for this room only, valid for a few minutes to join (the connection then stays up)."""
    sources = ["microphone"] + (["camera"] if camera else []) + (["screen_share", "screen_share_audio"] if camera and screen else [])
    now = int(time.time())
    claims = {"iss": key(), "sub": identity(u), "nbf": now - 5, "exp": now + minutes * 60, "name": u.full_name or u.username,
              "metadata": json.dumps({"role": "moderator" if moderator else "attendee"}),
              "video": {"room": room(m), "roomJoin": True, "canSubscribe": True, "canPublish": True, "canPublishData": True,
                        "canPublishSources": sources, "roomAdmin": bool(moderator), "canUpdateOwnMetadata": False}}
    return jwt.encode(claims, _secret(), algorithm="HS256")


def _admin_token(rm: str | None = None, create: bool = False) -> str:
    now = int(time.time())
    v = {"roomAdmin": True, "room": rm} if rm else {}
    if create:
        v.update({"roomCreate": True, "roomList": True})
    return jwt.encode({"iss": key(), "sub": "fastcc", "nbf": now - 5, "exp": now + 60, "video": v}, _secret(), algorithm="HS256")


def _rpc(method: str, body: dict, rm: str | None = None, create: bool = False) -> dict:
    r = httpx.post(f"{internal()}/twirp/livekit.RoomService/{method}", json=body, timeout=5,
                   headers={"Authorization": f"Bearer {_admin_token(rm, create)}", "Content-Type": "application/json"})
    if r.status_code >= 400:
        raise Refused(f"The video server refused ({r.status_code}): {r.text[:200]}")
    return r.json() if r.content else {}


def server_up() -> bool:
    try:
        return httpx.get(internal() + "/", timeout=2).status_code < 500
    except httpx.HTTPError:
        return False


def ensure_room(db: Session, m: Meeting) -> None:
    _rpc("CreateRoom", {"name": room(m), "empty_timeout": 300, "departure_timeout": 60, "max_participants": int(cfg(db)["max_participants"])}, create=True)


def live_people(m: Meeting) -> list[dict]:
    out = []
    for p in _rpc("ListParticipants", {"room": room(m)}, room(m)).get("participants", []):
        out.append({"identity": p.get("identity"), "name": p.get("name"),
                    "tracks": [{"sid": t.get("sid"), "source": t.get("source", ""), "muted": bool(t.get("muted"))} for t in p.get("tracks", [])]})
    return out


def mute(m: Meeting, ident: str) -> int:
    n = 0
    for p in live_people(m):
        if p["identity"] != ident:
            continue
        for t in p["tracks"]:
            if str(t["source"]).upper() in ("MICROPHONE", "1") and not t["muted"]:
                _rpc("MutePublishedTrack", {"room": room(m), "identity": ident, "track_sid": t["sid"], "muted": True}, room(m))
                n += 1
    return n


def remove(m: Meeting, ident: str) -> None:
    try:
        _rpc("RemoveParticipant", {"room": room(m), "identity": ident}, room(m))
    except Refused:
        pass                    # not connected at the moment: the refusal of new passes is what counts


def close_room(m: Meeting) -> None:
    try:
        _rpc("DeleteRoom", {"room": room(m)}, room(m))
    except (Refused, httpx.HTTPError):
        pass


# ---------------------------------------------------------------- TURN (coturn, shared-secret credentials)
def turn_servers(user: User) -> list[dict]:
    """Short-lived relay credentials (RFC 8489 long-term credentials, the "TURN REST API" scheme coturn understands)."""
    sec, urls = _sv.secret("meet/turn-secret", "meetings"), [u.strip() for u in os.environ.get("CC_TURN_URLS", "").split(",") if u.strip()]
    if not sec or not urls:
        return []
    hours = max(1, min(48, int(os.environ.get("CC_TURN_HOURS", "12") or 12)))
    name = f"{int(time.time()) + hours * 3600}:{identity(user)}"
    cred = base64.b64encode(hmac.new(sec.encode(), name.encode(), hashlib.sha1).digest()).decode()
    return [{"urls": urls, "username": name, "credential": cred}]


# ---------------------------------------------------------------- meetings
def allowed(db: Session, u: User) -> tuple[bool, bool]:
    """(may use video calls and meetings, may use the camera and share the screen) from the person's extension."""
    from . import extmgr
    if not u.active:
        return False, False
    e = extmgr.for_user(db, u, create=False)
    if e is None:
        return True, True
    s = extmgr.effective(e)[0]
    return bool(s.get("meetings", True)) and extmgr.active(e), bool(s.get("meetings", True))


def part(db: Session, m: Meeting, u: User) -> MeetingParticipant | None:
    return db.scalar(select(MeetingParticipant).where(MeetingParticipant.meeting_id == m.id, MeetingParticipant.user_id == u.id))


def is_mod(p: MeetingParticipant | None) -> bool:
    return p is not None and p.role in ("host", "moderator")


def create(db: Session, host: User, kind: str, title: str, people: list[User], when: datetime | None = None, minutes: int | None = None,
           waiting_room: bool | None = None, moderators: list[int] | None = None, agenda: str | None = None) -> Meeting:
    c = cfg(db)
    if not c.get("enabled", True):
        raise Refused("Video calls and meetings are switched off (System settings)")
    if not allowed(db, host)[0]:
        raise Refused("Video calls and meetings are switched off for your extension")
    title = (title or "").strip()
    if not 2 <= len(title) <= 120:
        raise Refused("Title: 2-120 characters")
    minutes = int(minutes or c["default_minutes"])
    if not 5 <= minutes <= int(c["max_minutes"]):
        raise Refused(f"Length: 5-{c['max_minutes']} minutes")
    if when is not None and when < datetime.utcnow() - timedelta(minutes=5):
        raise Refused("That time has passed")
    people = list({p.id: p for p in people if p.id != host.id}.values())
    if len(people) + 1 > int(c["max_participants"]):
        raise Refused(f"Up to {c['max_participants']} people per meeting")
    for p in people:
        if not allowed(db, p)[0]:
            raise Refused(f"{p.full_name} can't use video calls and meetings (switched off for their extension)")
    m = Meeting(id=secrets.token_urlsafe(12), kind=kind, title=title, host_id=host.id, scheduled_for=when, minutes=minutes,
                waiting_room=(c["waiting_room"] if waiting_room is None else bool(waiting_room)) if kind == "meeting" else False,
                agenda=(agenda or "").strip()[:2000] or None)
    db.add(m)
    db.add(MeetingParticipant(meeting_id=m.id, user_id=host.id, role="host", state="admitted"))
    mods = set(moderators or [])
    for p in people:
        db.add(MeetingParticipant(meeting_id=m.id, user_id=p.id, role="moderator" if p.id in mods else "attendee",
                                  state="ringing" if kind == "call" else "invited", asked_at=datetime.utcnow() if kind == "call" else None))
    db.flush()
    return m


def join(db: Session, m: Meeting, u: User) -> dict:
    """{"state": "admitted", "token": …} or {"state": "waiting"} (a moderator lets them in) or a refusal."""
    c = cfg(db)
    if m.status in ("ended", "cancelled"):
        raise Refused("This meeting has ended" if m.status == "ended" else "This meeting was cancelled")
    ok, camera = allowed(db, u)
    if not ok:
        raise Refused("Video calls and meetings are switched off for your extension")
    if not configured():
        raise Refused("The video server isn't set up on this FastCC (CC_MEET_API_KEY). Ask the system administrator.")
    p = part(db, m, u)
    if p is not None and p.state in ("denied", "removed"):
        raise Refused("A moderator didn't let you in to this meeting")
    if m.kind == "call" and p is None:
        raise Refused("This video call is between two other people")
    if m.scheduled_for and datetime.utcnow() < m.scheduled_for - timedelta(minutes=int(c["join_early_minutes"])) and not is_mod(p):
        raise Refused(f"This meeting opens {c['join_early_minutes']} minutes before it starts")
    if p is None:
        if len(list(db.scalars(select(MeetingParticipant.id).where(MeetingParticipant.meeting_id == m.id)))) >= int(c["max_participants"]):
            raise Refused("This meeting is full")
        p = MeetingParticipant(meeting_id=m.id, user_id=u.id, role="attendee", state="invited")
        db.add(p)
    mod = is_mod(p)
    if not mod and m.waiting_room and p.state != "admitted":
        if p.state != "waiting":
            p.state, p.asked_at = "waiting", datetime.utcnow()
        return {"state": "waiting"}
    p.state = "admitted"
    ensure_room(db, m)
    if m.status == "scheduled":
        m.status, m.started_at = "live", datetime.utcnow()
    return {"state": "admitted", "token": token(m, u, mod, camera, bool(c.get("screen_share", True))), "moderator": mod, "camera": camera, "screen": camera and bool(c.get("screen_share", True)), "identity": identity(u)}


def admit(db: Session, m: Meeting, by: User, uid: int, yes: bool) -> None:
    if not is_mod(part(db, m, by)):
        raise Refused("Only the host and moderators let people in")
    p = db.scalar(select(MeetingParticipant).where(MeetingParticipant.meeting_id == m.id, MeetingParticipant.user_id == uid))
    if p is None or p.state != "waiting":
        raise Refused("That person isn't waiting")
    p.state = "admitted" if yes else "denied"


def end(db: Session, m: Meeting, by: User | None) -> None:
    if by is not None and not is_mod(part(db, m, by)):
        raise Refused("Only the host and moderators end the meeting for everyone")
    if m.status in ("ended", "cancelled"):
        return
    m.status = "cancelled" if m.status == "scheduled" else "ended"
    m.ended_at = datetime.utcnow()
    for p in db.scalars(select(MeetingParticipant).where(MeetingParticipant.meeting_id == m.id, MeetingParticipant.joined_at.is_not(None),
                                                         MeetingParticipant.left_at.is_(None))):
        _left(p, m.ended_at)
    if configured():
        close_room(m)


def _left(p: MeetingParticipant, at: datetime) -> None:
    if p.joined_at and (p.left_at is None or p.left_at < p.joined_at):
        p.seconds = (p.seconds or 0) + max(0, int((at - p.joined_at).total_seconds()))
        p.left_at = at


# ---------------------------------------------------------------- the video server's reports (webhooks)
def verify_event(body: bytes, auth: str | None) -> dict:
    """LiveKit signs each report: a token made with our secret whose sha256 claim is the body's hash."""
    if not configured() or not auth:
        raise Refused("unsigned")
    tok = auth.split(" ", 1)[1] if auth.lower().startswith("bearer ") else auth
    claims = jwt.decode(tok, _secret(), algorithms=["HS256"], options={"verify_aud": False}, leeway=30)
    if claims.get("iss") != key():
        raise Refused("wrong key")
    want = base64.b64encode(hashlib.sha256(body).digest()).decode()
    got = claims.get("sha256", "")
    if not hmac.compare_digest(want.rstrip("="), got.rstrip("=")):
        raise Refused("body changed")
    return json.loads(body)


def on_event(db: Session, ev: dict) -> str:
    name = ev.get("event", "")
    rm = (ev.get("room") or {}).get("name", "")
    mid = rm[len(ROOM_PREFIX):] if rm.startswith(ROOM_PREFIX) else ""
    m = db.get(Meeting, mid) if mid else None
    if m is None:
        return "ignored"
    at = datetime.utcfromtimestamp(int(ev.get("createdAt") or ev.get("created_at") or time.time()))
    if name == "room_finished":
        if m.status == "live":
            m.status, m.ended_at = "ended", at
        for p in db.scalars(select(MeetingParticipant).where(MeetingParticipant.meeting_id == m.id, MeetingParticipant.joined_at.is_not(None))):
            _left(p, at)
        return "ended"
    ident = (ev.get("participant") or {}).get("identity", "")
    if not ident.startswith("u") or not ident[1:].isdigit():
        return "ignored"
    p = db.scalar(select(MeetingParticipant).where(MeetingParticipant.meeting_id == m.id, MeetingParticipant.user_id == int(ident[1:])))
    if p is None:
        return "ignored"
    if name == "participant_joined":
        p.joined_at, p.left_at, p.joins = at, None, (p.joins or 0) + 1
        if m.status == "scheduled":
            m.status, m.started_at = "live", at
        return "joined"
    if name == "participant_left":
        _left(p, at)
        return "left"
    return "ignored"


def attendance(db: Session, m: Meeting) -> list[dict]:
    rows = []
    for p in db.scalars(select(MeetingParticipant).where(MeetingParticipant.meeting_id == m.id).order_by(MeetingParticipant.id)):
        u = db.get(User, p.user_id)
        secs = p.seconds or 0
        if p.joined_at and p.left_at is None and m.status == "live":
            secs += int((datetime.utcnow() - p.joined_at).total_seconds())
        rows.append({"user_id": p.user_id, "name": (u.full_name or u.username) if u else "?", "role": p.role, "state": p.state, "joins": p.joins or 0,
                     "minutes": round(secs / 60, 1), "first_joined": p.joined_at.isoformat(timespec="minutes") if p.joined_at else None,
                     "attended": (p.joins or 0) > 0, "here": bool(p.joined_at and p.left_at is None and m.status == "live")})
    return rows


def as_dict(db: Session, m: Meeting, me: User) -> dict:
    host = db.get(User, m.host_id)
    p = part(db, m, me)
    return {"id": m.id, "kind": m.kind, "title": m.title, "status": m.status, "host": (host.full_name or host.username) if host else "?",
            "scheduled_for": m.scheduled_for.isoformat(timespec="minutes") if m.scheduled_for else None, "minutes": m.minutes,
            "waiting_room": m.waiting_room, "agenda": m.agenda, "my_role": p.role if p else None, "my_state": p.state if p else None,
            "people": sum(1 for _ in db.scalars(select(MeetingParticipant.id).where(MeetingParticipant.meeting_id == m.id))),
            "started_at": m.started_at.isoformat(timespec="minutes") if m.started_at else None,
            "ended_at": m.ended_at.isoformat(timespec="minutes") if m.ended_at else None}


def tidy(db: Session) -> int:
    """Jobs: unanswered video calls stop ringing; meetings nobody is in close a while after their end time."""
    c, now, n = cfg(db), datetime.utcnow(), 0
    for p in db.scalars(select(MeetingParticipant).where(MeetingParticipant.state == "ringing")):
        if p.asked_at and now - p.asked_at > timedelta(seconds=int(c["ring_seconds"])):
            p.state, n = "invited", n + 1
    for m in db.scalars(select(Meeting).where(Meeting.status.in_(("live", "scheduled")))):
        start = m.started_at or m.scheduled_for or m.created_at
        here = db.scalar(select(MeetingParticipant.id).where(MeetingParticipant.meeting_id == m.id, MeetingParticipant.joined_at.is_not(None),
                                                            MeetingParticipant.left_at.is_(None)).limit(1))
        late = now > start + timedelta(minutes=m.minutes + 60)
        if (m.kind == "call" and m.status == "scheduled" and now - m.created_at > timedelta(hours=2)) or (late and not here):
            end(db, m, None)
            n += 1
    return n
