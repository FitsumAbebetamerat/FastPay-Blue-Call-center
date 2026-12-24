"""Messaging channels (8.4.4): WhatsApp, Telegram and an email inbox, against stand-in provider servers (tests/channel_fakes.py).
Covers setup and secrets, the signed WhatsApp webhook, the 24-hour window and templates, Telegram reading and replying, IMAP reading,
threaded email replies, delivery statuses, retries, who sees what in the Inbox, customer links and cases."""
import hashlib
import hmac
import json
import os
import subprocess
import tempfile
import time
from email import message_from_bytes, policy
from email.message import EmailMessage

os.environ.setdefault("CC_DATABASE_URL", "sqlite:///./test_cc.db")
os.environ["CC_DEMO_PASSWORD"] = "Test#Pass1"
os.environ["CC_ADAPTER_URL"] = "http://adapter.test"
os.environ.setdefault("CC_TELEPHONY_TOKEN", "tel-token-for-tests-0123456789")
os.environ["CC_STORAGE_DIR"] = tempfile.mkdtemp(prefix="cc-test-storage-")

import pytest  # noqa: E402

aiosmtpd = pytest.importorskip("aiosmtpd")
from aiosmtpd.controller import Controller  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app import channels, settings_store  # noqa: E402
from app import db as dbm  # noqa: E402
from app.main import app  # noqa: E402
from app.models import AuditLog, ChannelMessage, Conversation, Customer  # noqa: E402

from .channel_fakes import TG_TOKEN, Mailbox, Provider, free_port, serve_http, serve_imap  # noqa: E402

H = {"X-Requested-With": "cc-web"}
APP_SECRET = "meta-app-secret-123"


class Relay:
    def __init__(self):
        self.mail = []

    async def handle_DATA(self, server, session, envelope):
        self.mail.append((list(envelope.rcpt_tos), envelope.original_content or envelope.content))
        return "250 OK"


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    d = tmp_path_factory.mktemp("ch")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=localhost",
                    "-addext", "subjectAltName=DNS:localhost", "-keyout", d / "k.pem", "-out", d / "c.pem"], check=True, capture_output=True)
    os.environ["CC_SMTP_TEST_CA"] = str(d / "c.pem")
    prov, hp = Provider(), free_port()
    srv = serve_http(prov, hp)
    os.environ["CC_WHATSAPP_API_BASE"] = f"http://127.0.0.1:{hp}/graph"
    os.environ["CC_TELEGRAM_API_BASE"] = f"http://127.0.0.1:{hp}"
    box, ip = Mailbox(), free_port()
    loop = serve_imap(box, ip, str(d / "c.pem"), str(d / "k.pem"))
    relay, sp = Relay(), free_port()
    ctl = Controller(relay, hostname="127.0.0.1", port=sp)
    ctl.start()
    with TestClient(app):
        pass
    yield {"prov": prov, "box": box, "imap_port": ip, "relay": relay, "smtp_port": sp}
    ctl.stop()
    srv.should_exit = True
    loop.call_soon_threadsafe(loop.stop)
    with dbm._Session() as db:
        settings_store.put(db, "channels", settings_store.DEFAULTS["channels"], "tests")
        settings_store.put(db, "email", {"enabled": False}, "tests")
        db.commit()
    for k in ("CC_SMTP_TEST_CA", "CC_WHATSAPP_API_BASE", "CC_TELEGRAM_API_BASE"):
        os.environ.pop(k, None)


def login(user, pw="Test#Pass1"):
    c = TestClient(app)
    r = c.post("/login", data={"username": user, "password": pw}, headers=H, follow_redirects=False)
    assert r.status_code in (302, 303), r.text
    return c


def setup_all(env):
    adm = login("admin")
    r = adm.post("/api/system/email", json={"value": {"enabled": True, "host": "127.0.0.1", "port": env["smtp_port"], "security": "none", "auth": "none",
                                                      "from_address": "contactcenter@fastpay.example"}}, headers=H)
    assert r.status_code == 200, r.text
    v = {"whatsapp": {"enabled": True, "phone_number_id": "1098765432", "display_number": "+1 202 555 0100", "access_token": "wa-token-1", "app_secret": APP_SECRET,
                      "templates": [{"name": "transfer_update", "language": "en_US", "body": "Hello {{1}}, about your transfer {{2}}: please reply here."}]},
         "telegram": {"enabled": True, "bot_token": TG_TOKEN},
         "email": {"enabled": True, "address": "support@fastpay.example", "name": "FastPay Support", "imap_host": "localhost", "imap_port": env["imap_port"],
                   "imap_security": "tls", "auth": "password", "username": "support@fastpay.example", "password": "Box-Pass-1"},
         "general": {"auto_reply": False, "quick_replies": [{"title": "Hi", "text": "Hello!"}]}}
    r = adm.post("/api/system/channels", json={"value": v}, headers=H)
    assert r.status_code == 200, r.text
    return adm, r.json()


def wa_post(client, payload, secret=APP_SECRET):
    raw = json.dumps(payload).encode()
    sig = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return client.post("/api/channels/whatsapp/webhook", content=raw, headers={"X-Hub-Signature-256": sig, "Content-Type": "application/json"})


def wa_msg(frm, text, mid, name="Bilal Tesfaye", **extra):
    m = {"from": frm, "id": mid, "timestamp": str(int(time.time())), "type": "text", "text": {"body": text}} | extra
    return {"object": "whatsapp_business_account", "entry": [{"id": "1", "changes": [{"field": "messages", "value": {
        "messaging_product": "whatsapp", "metadata": {"phone_number_id": "1098765432"},
        "contacts": [{"wa_id": frm, "profile": {"name": name}}], "messages": [m]}}]}]}


def test_setup_secrets_hidden_and_tests(env):
    adm, st = setup_all(env)
    raw = json.dumps(st)
    assert "wa-token-1" not in raw and APP_SECRET not in raw and TG_TOKEN not in raw and "Box-Pass-1" not in raw
    assert st["config"]["whatsapp"]["secrets_set"] == {"access_token": True, "app_secret": True}
    assert len(st["config"]["whatsapp"]["verify_token"]) >= 16 and st["webhook_url"].endswith("/api/channels/whatsapp/webhook")
    with dbm._Session() as db:
        stored = json.dumps(settings_store.get(db, "channels"))
        assert "wa-token-1" not in stored and "Box-Pass-1" not in stored       # sealed at rest
    # saving again without secrets keeps them
    r = adm.post("/api/system/channels", json={"value": {"telegram": {"enabled": True}}}, headers=H)
    assert r.json()["config"]["telegram"]["secrets_set"]["bot_token"]
    for ch, word in (("whatsapp", "+1 202-555-0100"), ("telegram", "@FastPaySupportBot"), ("email", "Signed in to localhost")):
        t = adm.post(f"/api/system/channels/test/{ch}", headers=H).json()
        assert t["ok"] and word in t["detail"], t
    bad = adm.post("/api/system/channels", json={"value": {"telegram": {"enabled": True, "bot_token": "nonsense"}}}, headers=H)
    assert bad.status_code == 422 and "BotFather" in bad.json()["error"]
    assert login("supervisor").get("/api/system/channels").status_code == 403
    assert login("compliance").get("/api/inbox").status_code == 403


def test_whatsapp_webhook_window_template_and_statuses(env):
    setup_all(env)
    c = TestClient(app)
    tok = c.get("/api/system/channels")  # unauthenticated
    assert tok.status_code == 401
    with dbm._Session() as db:
        vt = channels.cfg(db)["whatsapp"]["verify_token"]
        cust = db.scalar(select(Customer).limit(1))
        frm = channels.digits(cust.phone)
    assert c.get("/api/channels/whatsapp/webhook", params={"hub.mode": "subscribe", "hub.verify_token": vt, "hub.challenge": "42"}).text == "42"
    assert c.get("/api/channels/whatsapp/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "wrong", "hub.challenge": "42"}).status_code == 403
    assert wa_post(c, wa_msg(frm, "hi", "wamid.A"), secret="forged").status_code == 401        # unsigned / forged
    r = wa_post(c, wa_msg(frm, "Where is my transfer FP123?", "wamid.IN1"))
    assert r.json() == {"messages": 1, "statuses": 0}
    assert wa_post(c, wa_msg(frm, "Where is my transfer FP123?", "wamid.IN1")).json()["messages"] == 0     # Meta retries: stored once
    img = wa_msg(frm, "", "wamid.IN2", type="image", image={"id": "media77", "mime_type": "image/png", "caption": "receipt"})
    del img["entry"][0]["changes"][0]["value"]["messages"][0]["text"]
    assert wa_post(c, img).json()["messages"] == 1
    agent = login("agent")
    box = agent.get("/api/inbox?view=unassigned&channel=whatsapp").json()
    conv = next(i for i in box["items"] if i["customer_id"] == cust.id)        # matched to the customer by phone number
    assert conv["unread"] == 2 and conv["name"] == "Bilal Tesfaye" and "***" in conv["handle"]    # agents see a masked number
    full = agent.get(f"/api/inbox/{conv['id']}").json()
    assert full["messages"][1]["files"][0]["type"] == "image/png" and full["messages"][1]["body"] == "receipt"
    f = agent.get(f"/api/inbox/files/{full['messages'][1]['id']}/{full['messages'][1]['files'][0]['name']}")
    assert f.status_code == 200 and f.content.startswith(b"\x89PNG")
    # reply: the agent takes it automatically
    r = agent.post(f"/api/inbox/{conv['id']}/reply", json={"text": "Hello, I'm checking FP123 now."}, headers=H)
    assert r.json()["status"] == "sent", r.text
    sent = env["prov"].wa_sent[-1]
    assert sent["to"] == frm and sent["text"]["body"] == "Hello, I'm checking FP123 now."
    with dbm._Session() as db:
        cv = db.get(Conversation, conv["id"])
        assert cv.assigned_to == "agent" and cv.status == "pending"
        out = db.scalar(select(ChannelMessage).where(ChannelMessage.conversation_id == cv.id, ChannelMessage.direction == "out"))
        wamid = out.external_id[3:]
    # delivery statuses from Meta
    st = {"entry": [{"changes": [{"value": {"metadata": {"phone_number_id": "1098765432"}, "statuses": [{"id": wamid, "status": "delivered"}, {"id": wamid, "status": "read"}]}}]}]}
    assert wa_post(c, st).json()["statuses"] == 2
    assert agent.get(f"/api/inbox/{conv['id']}").json()["messages"][-1]["status"] == "read"
    # another agent can't read or answer it
    assert login("agent02").get(f"/api/inbox/{conv['id']}").status_code == 403
    # after 24 hours: free text refused, template allowed
    with dbm._Session() as db:
        from datetime import datetime, timedelta
        db.get(Conversation, conv["id"]).last_inbound_at = datetime.utcnow() - timedelta(hours=25)
        db.commit()
    r = agent.post(f"/api/inbox/{conv['id']}/reply", json={"text": "Any news?"}, headers=H)
    assert r.status_code == 422 and "template" in r.json()["error"]
    r = agent.post(f"/api/inbox/{conv['id']}/reply", json={"template": "transfer_update", "params": ["Bilal"]}, headers=H)
    assert r.status_code == 422                                              # both values needed
    r = agent.post(f"/api/inbox/{conv['id']}/reply", json={"template": "transfer_update", "params": ["Bilal", "FP123"]}, headers=H)
    assert r.json()["status"] == "sent"
    t = env["prov"].wa_sent[-1]["template"]
    assert t["name"] == "transfer_update" and [p["text"] for p in t["components"][0]["parameters"]] == ["Bilal", "FP123"]
    # an undeliverable number: a sentence the agent understands, no endless retries
    sup = login("supervisor")
    r = sup.post("/api/inbox/new", json={"channel": "whatsapp", "to": "+1 555 000 0000", "template": "transfer_update", "params": ["A", "B"]}, headers=H)
    assert r.json()["status"] == "failed" and "couldn't deliver" in r.json()["error"]


def test_telegram_in_out_and_blocked(env):
    setup_all(env)
    prov = env["prov"]
    prov.tg_message(4242, "/start")
    prov.tg_message(4242, "Hello, my refund?")
    prov.tg_message(4242, "", photo=[{"file_id": "small", "file_size": 10}, {"file_id": "big", "file_size": 70}], caption="screenshot")
    with dbm._Session() as db:
        assert channels.telegram_poll(db)["messages"] == 3
        assert channels.telegram_poll(db)["messages"] == 0                    # offset remembered
    agent = login("agent")
    conv = next(i for i in agent.get("/api/inbox?view=unassigned&channel=telegram").json()["items"] if i["handle"] == "@abebe_k")
    assert conv["name"] == "Abebe Kebede" and conv["unread"] == 3
    assert agent.post(f"/api/inbox/{conv['id']}/assign", json={"username": "agent"}, headers=H).json()["assigned_to"] == "agent"
    assert login("agent02").post(f"/api/inbox/{conv['id']}/assign", json={"username": "agent02"}, headers=H).status_code == 403
    r = agent.post(f"/api/inbox/{conv['id']}/reply", json={"text": "Your refund was approved today."}, headers=H)
    assert r.json()["status"] == "sent" and prov.tg_sent[-1] == {"chat_id": 4242, "text": "Your refund was approved today."}
    agent.post(f"/api/inbox/{conv['id']}/note", json={"text": "Refund REQ-1 approved by finance"}, headers=H)
    msgs = agent.get(f"/api/inbox/{conv['id']}").json()["messages"]
    assert [m["dir"] for m in msgs] == ["in", "in", "in", "out", "note"] and msgs[2]["files"][0]["name"]
    # a customer who blocked the bot
    prov.tg_message(999, "hi", first="Blocked", username="blk")
    with dbm._Session() as db:
        channels.telegram_poll(db)
    cid = next(i for i in agent.get("/api/inbox?view=unassigned&channel=telegram").json()["items"] if i["handle"] == "@blk")["id"]
    r = agent.post(f"/api/inbox/{cid}/reply", json={"text": "hello"}, headers=H).json()
    assert r["status"] == "failed" and "blocked the bot" in r["error"]
    # close; a new message starts a new conversation
    agent.post(f"/api/inbox/{conv['id']}/status", json={"status": "closed"}, headers=H)
    prov.tg_message(4242, "One more question")
    with dbm._Session() as db:
        channels.telegram_poll(db)
        convs = db.scalars(select(Conversation).where(Conversation.contact_key == "4242")).all()
        assert len(convs) == 2 and {c.status for c in convs} == {"closed", "open"}
        assert all(c.assigned_to == "agent" for c in convs)                    # comes back to the same agent within 7 days


def test_email_inbox_threading_and_reply(env):
    setup_all(env)
    box, relay = env["box"], env["relay"]
    m = EmailMessage()
    m["From"] = "Hana Bekele <hana.b@example.com>"
    m["To"] = "support@fastpay.example"
    m["Subject"] = "Wrong beneficiary name"
    m["Message-ID"] = "<abc123@example.com>"
    m.set_content("Hello,\nI typed the wrong name on my transfer FP777.\nPlease help.")
    m.add_attachment(b"%PDF-1.4 test", maintype="application", subtype="pdf", filename="receipt.pdf")
    box.deliver(bytes(m))
    auto = EmailMessage()
    auto["From"] = "Mailer-Daemon@example.com"
    auto["To"] = "support@fastpay.example"
    auto["Subject"] = "Undeliverable"
    auto["Auto-Submitted"] = "auto-replied"
    auto.set_content("bounce")
    box.deliver(bytes(auto))
    with dbm._Session() as db:
        out = channels.email_poll(db)
    assert out == {"messages": 1, "skipped": 1} and all(x["seen"] for x in box.msgs)
    sup = login("supervisor")
    conv = next(i for i in sup.get("/api/inbox?view=unassigned&channel=email").json()["items"] if i["name"] == "Hana Bekele")
    assert conv["subject"] == "Wrong beneficiary name"
    full = sup.get(f"/api/inbox/{conv['id']}").json()
    assert "wrong name" in full["messages"][0]["body"] and full["messages"][0]["files"][0]["name"] == "receipt.pdf"
    sup.post(f"/api/inbox/{conv['id']}/assign", json={"username": "agent02"}, headers=H)
    a2 = login("agent02")
    r = a2.post(f"/api/inbox/{conv['id']}/reply", json={"text": "Dear Hana, we can correct the name. Please confirm the full name."}, headers=H)
    assert r.json()["status"] == "sent", r.text
    to, raw = relay.mail[-1]
    sent = message_from_bytes(raw, policy=policy.default)
    assert to == ["hana.b@example.com"] and sent["From"] == "FastPay Support <support@fastpay.example>"
    assert sent["In-Reply-To"] == "<abc123@example.com>" and sent["Subject"] == f"Re: Wrong beneficiary name [#{conv['id'][:8]}]"
    # the customer answers: threaded into the same conversation, quoted text removed
    rep = EmailMessage()
    rep["From"] = "hana.b@example.com"
    rep["To"] = "support@fastpay.example"
    rep["Subject"] = sent["Subject"]
    rep["In-Reply-To"] = sent["Message-ID"]
    rep["Message-ID"] = "<def456@example.com>"
    rep.set_content("The full name is Hana Tesfaye Bekele.\n\nOn Tue, 24 Dec 2026 at 10:00, FastPay Support wrote:\n> Dear Hana, we can correct the name.")
    box.deliver(bytes(rep))
    with dbm._Session() as db:
        channels.email_poll(db)
    msgs = a2.get(f"/api/inbox/{conv['id']}").json()["messages"]
    assert len(msgs) == 3 and msgs[-1]["body"] == "The full name is Hana Tesfaye Bekele."
    # link to a customer and open a case from the conversation
    with dbm._Session() as db:
        cust = db.scalar(select(Customer).limit(1))
    assert a2.post(f"/api/inbox/{conv['id']}/customer", json={"customer_id": cust.id}, headers=H).status_code == 200
    r = a2.post(f"/api/inbox/{conv['id']}/case", json={"category": "Beneficiary disputes", "description": "Correct beneficiary name on FP777"}, headers=H)
    assert r.status_code == 200, r.text
    full = a2.get(f"/api/inbox/{conv['id']}").json()
    assert full["customer"]["id"] == cust.id and full["case"]["id"] == r.json()["id"]
    with dbm._Session() as db:
        assert db.scalar(select(AuditLog).where(AuditLog.action == "message_sent", AuditLog.target == conv["id"]))
    # start a new email conversation
    r = a2.post("/api/inbox/new", json={"channel": "email", "to": "new.customer@example.com", "subject": "Your transfer", "text": "Hello, following up."}, headers=H)
    assert r.json()["status"] == "sent" and relay.mail[-1][0] == ["new.customer@example.com"]


def test_retry_when_provider_down_and_auto_reply(env):
    adm, _ = setup_all(env)
    adm.post("/api/system/channels", json={"value": {"general": {"auto_reply": True, "auto_reply_text": "Thanks, an agent will answer shortly."}}}, headers=H)
    prov = env["prov"]
    prov.tg_message(7777, "Hi there", username="newone")
    with dbm._Session() as db:
        channels.telegram_poll(db)
    assert prov.tg_sent[-1] == {"chat_id": 7777, "text": "Thanks, an agent will answer shortly."}
    agent = login("agent")
    cid = next(i for i in agent.get("/api/inbox?view=unassigned&channel=telegram").json()["items"] if i["handle"] == "@newone")["id"]
    os.environ["CC_TELEGRAM_API_BASE"] = "http://127.0.0.1:9"                 # nothing listens: provider unreachable
    try:
        r = agent.post(f"/api/inbox/{cid}/reply", json={"text": "Hello!"}, headers=H).json()
        assert r["status"] == "queued" and "Couldn't reach Telegram" in r["error"]
    finally:
        os.environ["CC_TELEGRAM_API_BASE"] = os.environ["CC_WHATSAPP_API_BASE"].rsplit("/graph", 1)[0]
    from datetime import datetime, timedelta
    with dbm._Session() as db:
        assert channels.process(db)["sent"] == 0                               # not due yet (1 minute back-off)
        assert channels.process(db, datetime.utcnow() + timedelta(minutes=2))["sent"] == 1
    assert prov.tg_sent[-1] == {"chat_id": 7777, "text": "Hello!"}
    page = agent.get("/inbox")
    assert page.status_code == 200 and "Inbox" in page.text
    assert '"/inbox"' in page.text and "Messaging channels" in login("admin").get("/settings").text
