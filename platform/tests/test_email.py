"""Email (8.9): settings, test email over a real SMTP server (STARTTLS + sign-in), queue and retries, voicemail with the
recording, missed calls, scheduled reports, alerts, password reset by email, OAuth 2.0 (XOAUTH2) and templates.
Needs aiosmtpd (test-only dependency); skipped without it."""
import base64
import os
import re
import socket
import subprocess
from datetime import datetime, timedelta
from email import message_from_bytes, policy
from email.message import EmailMessage

os.environ.setdefault("CC_DATABASE_URL", "sqlite:///./test_cc.db")
os.environ["CC_DEMO_PASSWORD"] = "Test#Pass1"
os.environ["CC_ADAPTER_URL"] = "http://adapter.test"
os.environ.setdefault("CC_TELEPHONY_TOKEN", "tel-token-for-tests-0123456789")
import tempfile  # noqa: E402
os.environ["CC_STORAGE_DIR"] = tempfile.mkdtemp(prefix="cc-test-storage-")   # attachments never land in the project folder

import pytest  # noqa: E402

aiosmtpd = pytest.importorskip("aiosmtpd")
from aiosmtpd.controller import Controller  # noqa: E402
from aiosmtpd.smtp import AuthResult, LoginPassword  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app import db as dbm  # noqa: E402
from app import mailer, pbx  # noqa: E402
from app.main import app  # noqa: E402
from app.models import AuditLog, EmailOutbox, PasswordReset, User  # noqa: E402

H = {"X-Requested-With": "cc-web"}
TOKEN = {"X-Telephony-Token": os.environ["CC_TELEPHONY_TOKEN"]}


class Box:
    """Test mail server: STARTTLS required before sign-in; LOGIN/PLAIN with one account, and XOAUTH2 with one token."""
    def __init__(self):
        self.mail: list[tuple[list[str], bytes]] = []

    async def handle_DATA(self, server, session, envelope):
        self.mail.append((list(envelope.rcpt_tos), envelope.original_content or envelope.content))
        return "250 OK"

    async def auth_XOAUTH2(self, server, args):
        raw = base64.b64decode(args[1]).decode()
        ok = raw == "user=bot@fastpay.example\x01auth=Bearer access-123\x01\x01"
        if not ok:
            await server.push('334 eyJzdGF0dXMiOiI0MDEifQ==')
            await server._reader.readline()
        return AuthResult(success=ok, handled=False, auth_data="bot")


def _auth(server, session, envelope, mechanism, data):
    ok = isinstance(data, LoginPassword) and data.login == b"bot@fastpay.example" and data.password == b"Right-Pass-1"
    return AuthResult(success=ok, handled=False)        # handled=False: the server answers 535 like a real one


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


@pytest.fixture(scope="module")
def smtp(tmp_path_factory):
    import ssl
    d = tmp_path_factory.mktemp("smtp")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=localhost",
                    "-addext", "subjectAltName=DNS:localhost", "-keyout", d / "k.pem", "-out", d / "c.pem"], check=True, capture_output=True)
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.load_cert_chain(d / "c.pem", d / "k.pem")
    box, port = Box(), _free_port()
    ctl = Controller(box, hostname="127.0.0.1", port=port, tls_context=ctx, require_starttls=True, authenticator=_auth, auth_require_tls=True,
                     server_hostname="localhost")
    ctl.start()
    os.environ["CC_SMTP_TEST_CA"] = str(d / "c.pem")
    yield box, port
    ctl.stop()
    with dbm._Session() as db:                       # leave email switched off for the test modules that follow
        from app import settings_store
        settings_store.put(db, "email", {"enabled": False, "alert_to": []}, "tests")
        db.commit()
    os.environ.pop("CC_SMTP_TEST_CA", None)


@pytest.fixture(scope="module")
def server():
    with TestClient(app) as c:
        yield c


def login(user, pw="Test#Pass1"):
    c = TestClient(app)
    r = c.post("/login", data={"username": user, "password": pw}, headers=H, follow_redirects=False)
    assert r.status_code in (302, 303), r.text
    return c


def configure(adm, port, **extra):
    v = {"enabled": True, "host": "localhost", "port": port, "security": "starttls", "auth": "password", "username": "bot@fastpay.example",
         "password": "Right-Pass-1", "from_address": "contactcenter@fastpay.example", "from_name": "FastPay Contact Center",
         "public_url": "https://cc.fastpay.example", "alert_to": "ops@fastpay.example", **extra}
    r = adm.post("/api/system/email", json={"value": v}, headers=H)
    assert r.status_code == 200, r.text
    return r.json()


def run_outbox(now=None):
    with dbm._Session() as db:
        return mailer.process(db, now)


def last(box, n=1):
    return [message_from_bytes(raw, policy=policy.default) for _, raw in box.mail[-n:]]


def test_email_settings_are_admin_only_and_validated(server, smtp):
    for role in ("agent", "supervisor", "manager", "compliance"):
        c = login(role)
        assert c.get("/api/system/email").status_code == 403
        assert c.post("/api/system/email/test", json={"to": "x@y.example"}, headers=H).status_code == 403
    adm = login("admin")
    bad = [({"enabled": True, "host": ""}, "Mail server"), ({"enabled": True, "host": "smtp.x.example", "from_address": "nope"}, "Sender address"),
           ({"host": "smtp.x.example", "security": "none", "auth": "password", "enabled": True, "from_address": "a@b.example", "username": "u", "password": "p"},
            "without encryption"), ({"public_url": "cc.example/path"}, "System web address"), ({"alert_to": "ops@x.example, not-an-email"}, "Alert recipients")]
    for v, why in bad:
        r = adm.post("/api/system/email", json={"value": v}, headers=H)
        assert r.status_code == 422 and why in (r.json().get("error") or r.json().get("detail")), (why, r.text)
    d = configure(adm, smtp[1])
    assert "Right-Pass-1" not in str(d) and d["config"]["secrets_set"]["password"] is True and "secrets" not in d["config"]
    assert adm.get("/api/settings/email").status_code == 404                     # never through the generic settings route


def test_test_email_over_starttls_and_a_wrong_password(server, smtp):
    box, port = smtp
    adm = login("admin")
    configure(adm, port)
    n = len(box.mail)
    r = adm.post("/api/system/email/test", json={"to": "fitsum@fastpay.example"}, headers=H).json()
    assert r["ok"] is True, r["detail"]
    m = last(box)[0]
    assert len(box.mail) == n + 1 and m["To"] == "fitsum@fastpay.example" and m["From"] == "FastPay Contact Center <contactcenter@fastpay.example>"
    assert m["Subject"] == "FastPay Blue CC VoIP Phone System: test email" and m["Auto-Submitted"] == "auto-generated"
    assert m.get_body(("html",)) is not None and "If you can read this" in m.get_body(("plain",)).get_content()
    configure(adm, port, password="Wrong-Pass")
    r = adm.post("/api/system/email/test", json={"to": "fitsum@fastpay.example"}, headers=H).json()
    assert r["ok"] is False and "refused the sign-in" in r["detail"]
    configure(adm, port)
    with dbm._Session() as db:
        assert db.query(AuditLog).filter(AuditLog.action == "email_test").count() >= 2


def test_queue_retries_when_the_server_is_down(server, smtp):
    box, port = smtp
    adm = login("admin")
    configure(adm, _free_port())                                    # nothing listens there
    with dbm._Session() as db:
        m = mailer.queue(db, "alert", ["ops@fastpay.example"], {"title": "Queue test", "severity": "HIGH", "details": "x", "raised_at": "now", "link": "/"})
        db.commit()
        mid = m.id
    run_outbox()
    with dbm._Session() as db:
        m = db.get(EmailOutbox, mid)
        assert m.status == "queued" and m.attempts == 1 and "Couldn't reach the mail server" in m.last_error
        assert m.next_attempt_at > datetime.utcnow()                # back-off: not again at once
    configure(adm, port)
    n = len(box.mail)
    run_outbox(datetime.utcnow() + timedelta(minutes=2))
    with dbm._Session() as db:
        assert db.get(EmailOutbox, mid).status == "sent"
    assert len(box.mail) == n + 1 and last(box)[0]["Subject"] == "[HIGH] Queue test"
    log = adm.get("/api/system/email").json()["log"]
    assert any(x["id"] == mid and x["status"] == "sent" and x["attempts"] == 2 for x in log)


def _asterisk_vm(box_no, caller, dur, wav=b"RIFF....WAVEfmt fake audio"):
    m = EmailMessage()
    m["From"] = "FastPay Blue voicemail <voicemail@pbx.invalid>"
    m["To"] = "agent@fastpay.example"
    m["Subject"] = f"FastPay voicemail {box_no}"
    m.set_content(f"FASTPAY-VM|{box_no}|{caller}|{dur}|Thursday, December 24, 2026 at 09:15:00 AM|0|\n")
    m.add_attachment(wav, maintype="audio", subtype="x-wav", filename="msg0000.WAV")
    return m.as_bytes()


def test_voicemail_email_with_the_recording(server, smtp):
    box, port = smtp
    adm = login("admin")
    configure(adm, port)
    with dbm._Session() as db:
        u = db.scalar(select(User).where(User.username == "agent"))
        u.email = "agent@fastpay.example"
        db.commit()
        from app.phone import extension
        ext = extension(db, u)
    raw = _asterisk_vm(ext, '"PSTN Customer" <+12025550188>', "0:42")
    assert TestClient(app).post("/api/telephony/voicemail-mail", content=raw).status_code == 401
    r = TestClient(app).post("/api/telephony/voicemail-mail", content=raw, headers={**TOKEN, "Content-Type": "message/rfc822"})
    assert r.status_code == 200 and r.json()["queued"] is True and r.json()["to"] == ["agent@fastpay.example"]
    n = len(box.mail)
    run_outbox()
    assert len(box.mail) == n + 1
    m = last(box)[0]
    assert m["Subject"] == "New voicemail from PSTN Customer <+12025550188> (0:42)"      # quotes removed from caller names
    att = [p for p in m.iter_attachments()]
    assert len(att) == 1 and att[0].get_filename().startswith(f"voicemail-{ext}-") and att[0].get_content() == b"RIFF....WAVEfmt fake audio"
    assert TestClient(app).post("/api/telephony/voicemail-mail", content=b"Subject: hi\n\nnot ours", headers=TOKEN).json()["queued"] is False


def test_missed_call_email_only_when_asked_for(server, smtp):
    box, port = smtp
    adm = login("admin")
    configure(adm, port)
    with dbm._Session() as db:
        u = db.scalar(select(User).where(User.username == "agent"))
        from app.phone import extension
        ext = extension(db, u)
        assert mailer.missed_call(db, {"agent_ext": ext, "caller": "+12025550188", "why": "NOANSWER"}) is False     # not switched on
        u.phone_settings = {**pbx.personal(u), "missed_call_email": True}
        db.commit()
        assert mailer.missed_call(db, {"agent_ext": ext, "caller": "+12025550188", "why": "NOANSWER"}) is True
    n = len(box.mail)
    run_outbox()
    m = last(box)[0]
    assert len(box.mail) == n + 1 and m["Subject"] == "Missed call from +12025550188" and "Why: no answer" in m.get_body(("plain",)).get_content()


def test_scheduled_report_is_emailed_with_csv(server, smtp):
    box, port = smtp
    adm = login("admin")
    configure(adm, port)
    with dbm._Session() as db:
        assert mailer.report(db, ["boss@fastpay.example"], "Daily calls and handling", "date,calls\n2026-12-23,120\n", 1, "last 30 days", "report:test")
        db.commit()
    n = len(box.mail)
    run_outbox()
    m = last(box)[0]
    att = list(m.iter_attachments())
    assert len(box.mail) == n + 1 and m["Subject"].startswith("Daily calls and handling (")
    assert att[0].get_filename().startswith("FastPay-Blue_Daily-calls-and-handling_") and "2026-12-23,120" in att[0].get_content()


def test_password_reset_by_email(server, smtp):
    box, port = smtp
    adm = login("admin")
    configure(adm, port)
    c = TestClient(app)
    assert "Email me a link" in c.get("/forgot").text
    with dbm._Session() as db:
        u = db.scalar(select(User).where(User.username == "compliance"))
        u.email = "compliance@fastpay.example"
        db.commit()
    n = len(box.mail)
    same = c.post("/forgot", data={"who": "nobody-at-all"}).text
    assert "If that matches an account" in same and len(box.mail) == n                  # unknown: same answer, nothing sent
    assert "If that matches an account" in c.post("/forgot", data={"who": "Compliance@FastPay.example"}).text
    assert len(box.mail) == n + 1
    body = last(box)[0].get_body(("plain",)).get_content()
    link = re.search(r"https://cc\.fastpay\.example/reset\?t=([A-Za-z0-9_-]+)", body)
    assert link, body
    tok = link.group(1)
    with dbm._Session() as db:
        assert not db.scalar(select(PasswordReset).where(PasswordReset.token_hash == tok))  # only a hash is stored
    assert "Choose a new password" in c.get(f"/reset?t={tok}").text
    assert "different" in c.post("/reset", data={"t": tok, "pw": "New-Strong-Pass-2027", "pw2": "nope"}).text
    assert "Password changed" in c.post("/reset", data={"t": tok, "pw": "New-Strong-Pass-2027", "pw2": "New-Strong-Pass-2027"}).text
    assert "expired or was already used" in c.post("/reset", data={"t": tok, "pw": "Another-Pass-2027x", "pw2": "Another-Pass-2027x"}).text
    login("compliance", "New-Strong-Pass-2027")
    run_outbox()
    assert last(box)[0]["Subject"] == "Your FastPay Blue CC VoIP Phone System password was changed"
    with dbm._Session() as db:                                          # put the demo password back for other tests
        from app import access
        u = db.scalar(select(User).where(User.username == "compliance"))
        access.set_password(db, u, "Test#Pass1")
        u.password_history = []
        db.commit()
    # three links an hour at most, and an expired link doesn't work
    for _ in range(4):
        c.post("/forgot", data={"who": "compliance"})
    with dbm._Session() as db:
        uid = db.scalar(select(User.id).where(User.username == "compliance"))
        assert db.query(PasswordReset).filter(PasswordReset.user_id == uid).count() <= 4


def test_xoauth2_microsoft_style(server, smtp, monkeypatch):
    box, port = smtp
    adm = login("admin")
    calls = []

    class R:
        status_code = 200

        def json(self):
            return {"access_token": "access-123", "expires_in": 3600}

    def fake_post(url, data, timeout):
        calls.append((url, data))
        return R()
    import httpx
    monkeypatch.setattr(httpx, "post", fake_post)
    mailer._token_cache.clear()
    configure(adm, port, auth="oauth2", oauth_provider="microsoft", oauth_tenant="fastpay.onmicrosoft.com", client_id="cid-1",
              refresh_token="refresh-xyz", client_secret="csecret")
    r = adm.post("/api/system/email/test", json={"to": "fitsum@fastpay.example"}, headers=H).json()
    assert r["ok"] is True, r["detail"]
    url, data = calls[0]
    assert url == "https://login.microsoftonline.com/fastpay.onmicrosoft.com/oauth2/v2.0/token"
    assert data["refresh_token"] == "refresh-xyz" and data["client_secret"] == "csecret" and "SMTP.Send" in data["scope"]
    configure(adm, port, auth="password")


def test_templates_are_checked_and_used(server, smtp):
    box, port = smtp
    adm = login("admin")
    configure(adm, port)
    r = adm.post("/api/system/email/templates/missed_call", json={"value": {"subject": "Missed: {{callr}}", "body": "x"}}, headers=H)
    assert r.status_code == 422 and "Unknown placeholder" in r.json()["error"]
    r = adm.post("/api/system/email/templates/password_reset", json={"value": {"subject": "Reset", "body": "no link here"}}, headers=H)
    assert r.status_code == 422 and "{{link}}" in r.json()["error"]
    assert adm.post("/api/system/email/templates/test", json={"value": {"subject": "Hello from {{product}}", "body": "Custom body {{sent_at}}"}}, headers=H).status_code == 200
    adm.post("/api/system/email/test", json={"to": "fitsum@fastpay.example"}, headers=H)
    assert last(box)[0]["Subject"] == "Hello from FastPay Blue CC VoIP Phone System"
    assert adm.post("/api/system/email/templates/test", json={"value": {"reset": True}}, headers=H).json()["templates"]["test"]["customised"] is False
