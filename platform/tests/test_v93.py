"""9.3: high availability as the platform sees it: the status the installer writes every minute becomes System issues
(other server unreachable, standby behind or not connected, file copies failing, a server that must rejoin) and the
Security page shows both servers. (The failover itself is tested on servers: see CHANGELOG 9.3.0.)"""
import json
import os
import tempfile
from datetime import datetime, timedelta

os.environ.setdefault("CC_DATABASE_URL", "sqlite:///./test_cc.db")
os.environ["CC_DEMO_PASSWORD"] = "Test#Pass1"
os.environ["CC_ADAPTER_URL"] = "http://adapter.test"
os.environ.setdefault("CC_TELEPHONY_TOKEN", "tel-token-for-tests-0123456789")
STATUS = os.path.join(tempfile.mkdtemp(), "ha-status.json")
os.environ["CC_HA_STATUS"] = STATUS

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app import db as dbm, secmon  # noqa: E402
from app.main import app  # noqa: E402
from app.models import SystemIssue  # noqa: E402

H = {"X-Requested-With": "cc-web"}


@pytest.fixture(scope="module", autouse=True)
def started():
    with TestClient(app):
        pass
    yield
    if os.path.exists(STATUS):
        os.remove(STATUS)
    with dbm.system_session() as db:
        for i in db.scalars(select(SystemIssue).where(SystemIssue.code.like("HA-%"))):
            db.delete(i)
        db.commit()


def write(**kw):
    s = {"enabled": True, "host": "cc1", "role": "active", "database": "primary", "peer": "10.0.0.12", "peer_reachable": True, "vip": "10.0.0.100/24",
         "standby_lag_s": None, "replication": [{"client": "10.0.0.12/32", "state": "streaming", "sync": "async", "lag_bytes": 0, "replay_lag_s": 0.2}],
         "last_sync": {"at": datetime.utcnow().isoformat() + "Z", "ok": True, "seconds": 3}, "rejoin_needed": False, "synchronous": "no",
         "max_lag_s": 30, "sync_every_s": 60, "at": datetime.utcnow().isoformat(timespec="seconds") + "Z"}
    s.update(kw)
    with open(STATUS, "w") as f:
        json.dump(s, f)


def open_codes(db):
    return {i.code for i in db.scalars(select(SystemIssue).where(SystemIssue.code.like("HA-%"), SystemIssue.status == "open"))}


def test_single_server_has_no_ha_issues():
    if os.path.exists(STATUS):
        os.remove(STATUS)
    with dbm.system_session() as db:
        assert secmon.ha_check(db, datetime.utcnow()) is None and open_codes(db) == set()


def test_healthy_pair_then_each_problem_and_recovery():
    with dbm.system_session() as db:
        write()
        assert secmon.ha_check(db, datetime.utcnow()) == "active"
        db.commit()
        assert open_codes(db) == set()
        write(peer_reachable=False, replication=[], last_sync={"at": "2026-12-30T10:00:00Z", "ok": False, "seconds": 60}, rejoin_needed=True)
        secmon.ha_check(db, datetime.utcnow())
        db.commit()
        assert open_codes(db) == {"HA-PEER-DOWN", "HA-STANDBY-LAG", "HA-SYNC-FAILED", "HA-REJOIN"}
        write(replication=[{"client": "x", "state": "streaming", "sync": "async", "lag_bytes": 9e9, "replay_lag_s": 120}])
        secmon.ha_check(db, datetime.utcnow())
        db.commit()
        assert open_codes(db) == {"HA-STANDBY-LAG"}                     # the others are resolved by themselves
        write()
        secmon.ha_check(db, datetime.utcnow())
        db.commit()
        assert open_codes(db) == set()


def test_standby_and_stale_status_raise_nothing():
    with dbm.system_session() as db:
        write(role="standby", database="standby", peer_reachable=False)
        assert secmon.ha_check(db, datetime.utcnow()) == "standby"
        write(peer_reachable=False, at=(datetime.utcnow() - timedelta(hours=1)).isoformat() + "Z")
        secmon.ha_check(db, datetime.utcnow())
        db.commit()
        assert "HA-PEER-DOWN" not in open_codes(db)


def test_security_page_shows_servers():
    write()
    c = TestClient(app, raise_server_exceptions=False)
    r = c.post("/login", data={"username": "admin", "password": "Test#Pass1"}, headers=H, follow_redirects=False)
    c.headers.update(H)
    o = c.get("/api/security").json()
    assert o["ha"]["vip"] == "10.0.0.100/24" and o["ha"]["role"] == "active"


def test_every_page_script_parses(tmp_path):
    """9.3 fix: System settings' main script had a literal </script> inside a string and a variable declared twice (since 9.2.0),
    so the browser dropped the whole script. Every inline script on every page must parse as the browser cuts it."""
    import re
    import shutil
    import subprocess
    from pathlib import Path
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    bad = []
    for page in sorted((Path(__file__).resolve().parent.parent / "web").glob("*.html")):
        for i, code in enumerate(re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", page.read_text(), re.S | re.I)):
            f = tmp_path / f"{page.stem}-{i}.js"
            f.write_text(code)
            r = subprocess.run([node, "--check", str(f)], capture_output=True, text=True)
            if r.returncode:
                bad.append(f"{page.name} script {i}: " + next((x for x in r.stderr.splitlines() if "Error" in x), r.stderr[:200]))
    assert not bad, "\n".join(bad)
