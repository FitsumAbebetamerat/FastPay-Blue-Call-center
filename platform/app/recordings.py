"""Call recordings (8.6.3): find a call, play or download its recording, keep recordings only as long as the rule says.

Asterisk records with MixMonitor into <RECORDINGS_DIR>/YYYY/MM/DD/<call id>.wav and tells the platform the file name when the
call ends (app/telephony.py). The platform never takes a path from a person: only the name stored with the call, checked
against the pattern and resolved inside the recordings folder. Every play and download is in the audit log.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import settings_store
from .models import Call, User
from .telephony import REC_RE

log = logging.getLogger("cc_recordings")


def folder() -> Path:
    return Path(os.environ.get("CC_RECORDINGS_DIR") or "/var/spool/asterisk/monitor")


def path_of(call: Call) -> Path | None:
    """The recording file for this call, or None (no recording, deleted, or not on this server)."""
    if not call.recording or call.recording_purged_at or not REC_RE.match(call.recording):
        return None
    base = folder().resolve()
    p = (base / call.recording).resolve()
    if base not in p.parents or not p.is_file():
        return None
    return p


def state(call: Call) -> str:
    """none | ready | deleted | missing (stored name, but the file isn't here: another server, or removed by hand)."""
    if not call.recording:
        return "none"
    if call.recording_purged_at:
        return "deleted"
    return "ready" if path_of(call) else "missing"


def can_listen(db: Session, user: User, call: Call) -> bool:
    cfg = settings_store.get(db, "recordings")
    if user.role in cfg.get("listen_roles", []):
        return True
    return bool(cfg.get("agents_hear_own")) and user.role == "agent" and call.agent_id == user.id


def can_download(db: Session, user: User) -> bool:
    return user.role in settings_store.get(db, "recordings").get("download_roles", [])


def keep_days(db: Session) -> int:
    try:
        return max(0, int(settings_store.get(db, "telephony").get("recording_retention_days") or 0))
    except (TypeError, ValueError):
        return 0


def purge(db: Session, now: datetime | None = None) -> dict:
    """Delete recordings older than the keep rule (Phone system > Queues > Keep recordings). 0 days = keep for ever."""
    days = keep_days(db)
    if not days:
        return {"kept_for_ever": True}
    cutoff = (now or datetime.utcnow()) - timedelta(days=days)
    n = gone = 0
    for c in db.scalars(select(Call).where(Call.recording.is_not(None), Call.recording_purged_at.is_(None), Call.started_at < cutoff).limit(5000)):
        p = path_of(c)
        if p:
            try:
                p.unlink()
                n += 1
            except OSError as e:
                log.warning("could not delete recording %s: %s", c.recording, e)
                continue
        else:
            gone += 1
        c.recording_purged_at = datetime.utcnow()
    return {"deleted": n, "already_gone": gone, "older_than_days": days}
