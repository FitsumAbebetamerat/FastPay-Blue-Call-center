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
    yield {"prov": prov, "box": box, "imap_port": ip, "relay": relay, "smtp_port": sp, "ca": str(d / "c.pem")}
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
    assert st["config"]["whatsapp"]["secrets_set"] == {"access_token": True, "app_secret": True, "sip_password": False}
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


# ------------------------------------------------------------------ 8.4.5: voice messages, files, WhatsApp calls
def _recording(kind="webm", seconds=3) -> bytes:
    """What a browser hands over: Chrome/Edge record WebM/Opus, Firefox Ogg/Opus, Safari MP4/AAC."""
    import shutil
    codec = {"webm": ["-c:a", "libopus"], "ogg": ["-c:a", "libopus"], "m4a": ["-c:a", "aac"]}[kind]
    with tempfile.TemporaryDirectory() as d:
        out = os.path.join(d, "r." + kind)
        subprocess.run([shutil.which("ffmpeg"), "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
                        "-ac", "2", *codec, out], check=True)
        return open(out, "rb").read()


def _probe(data: bytes) -> dict:
    import shutil
    with tempfile.NamedTemporaryFile(suffix=".ogg") as f:
        f.write(data)
        f.flush()
        r = subprocess.run([shutil.which("ffprobe"), "-v", "error", "-show_entries", "stream=codec_name,channels,sample_rate:format=format_name,duration",
                            "-of", "json", f.name], capture_output=True, text=True, check=True)
    j = json.loads(r.stdout)
    return {"codec": j["streams"][0]["codec_name"], "channels": j["streams"][0]["channels"], "format": j["format"]["format_name"],
            "seconds": float(j["format"]["duration"])}


needs_ffmpeg = pytest.mark.skipif(not __import__("shutil").which("ffmpeg"), reason="ffmpeg not installed")


@needs_ffmpeg
def test_voice_messages_in_and_out_whatsapp_and_telegram(env):
    setup_all(env)
    prov, c = env["prov"], TestClient(app)
    ogg = channels.to_voice(_recording("webm", 4))
    # customer sends a WhatsApp voice note
    prov.blobs["voiceA"] = ("audio/ogg; codecs=opus", ogg)
    m = wa_msg("15557770001", "", "wamid.V1", name="Voice Customer", type="audio", audio={"id": "voiceA", "mime_type": "audio/ogg; codecs=opus", "voice": True})
    del m["entry"][0]["changes"][0]["value"]["messages"][0]["text"]
    assert wa_post(c, m).json()["messages"] == 1
    agent = login("agent")
    conv = next(i for i in agent.get("/api/inbox?view=unassigned&channel=whatsapp").json()["items"] if i["name"] == "Voice Customer")
    assert conv["preview"] == "🎤 Voice message"
    f = agent.get(f"/api/inbox/{conv['id']}").json()["messages"][0]["files"][0]
    assert f["voice"] and f["type"] == "audio/ogg" and f["seconds"] == 4
    # agent answers with a recorded voice message (Chrome's WebM, Firefox's Ogg and Safari's MP4 all work)
    for kind in ("webm", "ogg", "m4a"):
        r = agent.post(f"/api/inbox/{conv['id']}/media", files={"file": ("recording." + kind, _recording(kind, 3), "audio/" + kind)},
                       data={"voice": "true"}, headers=H)
        assert r.status_code == 200 and r.json()["status"] == "sent", r.text
        sent = prov.wa_sent[-1]
        assert sent["type"] == "audio" and sent["audio"]["voice"] is True
        typ, data = prov.wa_media[sent["audio"]["id"]]
        assert typ == "audio/ogg"
        p = _probe(data)
        assert p["codec"] == "opus" and p["channels"] == 1 and p["format"] == "ogg" and 2.5 < p["seconds"] < 3.6     # what WhatsApp needs
    msgs = agent.get(f"/api/inbox/{conv['id']}").json()["messages"]
    assert msgs[-1]["files"][0]["voice"] and msgs[-1]["files"][0]["seconds"] == 3
    bad = agent.post(f"/api/inbox/{conv['id']}/media", files={"file": ("x.webm", b"not audio at all", "audio/webm")}, data={"voice": "true"}, headers=H)
    assert bad.status_code == 422 and "Record it again" in bad.json()["error"]
    # Telegram: customer voice in, agent voice out with sendVoice
    prov.blobs["tgvoice1"] = ("audio/ogg", ogg)
    prov.tg_message(6161, "", first="Tsion", last="Haile", username="tsion_h", voice={"file_id": "tgvoice1", "duration": 4, "mime_type": "audio/ogg"})
    with dbm._Session() as db:
        channels.telegram_poll(db)
    tconv = next(i for i in agent.get("/api/inbox?view=unassigned&channel=telegram").json()["items"] if i["handle"] == "@tsion_h")
    tf = agent.get(f"/api/inbox/{tconv['id']}").json()["messages"][0]["files"][0]
    assert tf["voice"] and tf["seconds"] == 4
    first = agent.get(f"/api/inbox/{tconv['id']}").json()["messages"][0]
    assert agent.get(f"/api/inbox/files/{first['id']}/{tf['name']}").content[:4] == b"OggS"
    r = agent.post(f"/api/inbox/{tconv['id']}/media", files={"file": ("recording.webm", _recording("webm", 2), "audio/webm")}, data={"voice": "true"}, headers=H)
    assert r.json()["status"] == "sent"
    tv = prov.tg_files[-1]
    assert tv["method"] == "sendVoice" and tv["chat_id"] == 6161 and tv["_file"]["field"] == "voice" and tv["_file"]["data"][:4] == b"OggS"
    assert tv["duration"] == "2"


def test_files_out_on_every_channel(env):
    setup_all(env)
    prov, relay = env["prov"], env["relay"]
    from .channel_fakes import PNG
    prov.tg_message(4343, "send me the form", username="formguy")
    with dbm._Session() as db:
        channels.telegram_poll(db)
    agent = login("agent")
    tc = next(i for i in agent.get("/api/inbox?view=unassigned&channel=telegram").json()["items"] if i["handle"] == "@formguy")
    r = agent.post(f"/api/inbox/{tc['id']}/media", files={"file": ("form.pdf", b"%PDF-1.4 form", "application/pdf")}, data={"caption": "Here is the form"}, headers=H)
    assert r.json()["status"] == "sent"
    assert prov.tg_files[-1]["method"] == "sendDocument" and prov.tg_files[-1]["caption"] == "Here is the form"
    r = agent.post(f"/api/inbox/{tc['id']}/media", files={"file": ("photo.png", PNG, "image/png")}, headers=H)
    assert prov.tg_files[-1]["method"] == "sendPhoto"
    # WhatsApp: image with caption, document with file name
    c = TestClient(app)
    wa_post(c, wa_msg("15557770002", "Need the receipt", "wamid.F1", name="File Customer"))
    wc = next(i for i in agent.get("/api/inbox?view=unassigned&channel=whatsapp").json()["items"] if i["name"] == "File Customer")
    agent.post(f"/api/inbox/{wc['id']}/media", files={"file": ("receipt.png", PNG, "image/png")}, data={"caption": "Your receipt"}, headers=H)
    assert prov.wa_sent[-1]["type"] == "image" and prov.wa_sent[-1]["image"]["caption"] == "Your receipt"
    agent.post(f"/api/inbox/{wc['id']}/media", files={"file": ("statement.pdf", b"%PDF-1.4 x", "application/pdf")}, headers=H)
    assert prov.wa_sent[-1]["type"] == "document" and prov.wa_sent[-1]["document"]["filename"] == "statement.pdf"
    msgs = agent.get(f"/api/inbox/{wc['id']}").json()["messages"]
    assert msgs[-1]["files"][0]["name"] == "statement.pdf" and agent.get(f"/api/inbox/files/{msgs[-1]['id']}/statement.pdf").content == b"%PDF-1.4 x"
    big = agent.post(f"/api/inbox/{wc['id']}/media", files={"file": ("big.bin", b"0" * (16 * 1024 * 1024 + 1), "application/octet-stream")}, headers=H)
    assert big.status_code == 413
    # email: the file is attached to the reply
    r = agent.post("/api/inbox/new", json={"channel": "email", "to": "files@example.com", "subject": "Documents", "text": "Hello"}, headers=H)
    assert r.status_code == 200, r.text
    eid = r.json()["id"]
    assert agent.get(f"/api/inbox/{eid}").json()["subject"] == "Documents"          # the answer names the new conversation
    r = agent.post(f"/api/inbox/{eid}/media", files={"file": ("contract.pdf", b"%PDF-1.4 c", "application/pdf")}, data={"caption": "Attached."}, headers=H)
    assert r.status_code == 200 and r.json()["status"] == "sent", r.text
    sent = message_from_bytes(relay.mail[-1][1], policy=policy.default)
    att = [p for p in sent.iter_attachments()]
    assert att[0].get_filename() == "contract.pdf" and att[0].get_content() == b"%PDF-1.4 c"


def test_whatsapp_calls_setup_pbx_and_call_log(env, tmp_path):
    import ssl
    import threading
    adm, _ = setup_all(env)
    prov = env["prov"]
    # incomplete: refused with a sentence
    r = adm.post("/api/system/channels", json={"value": {"whatsapp": {"enabled": True, "calls": True}}}, headers=H)
    assert r.status_code == 422 and "business number" in r.json()["error"]
    r = adm.post("/api/system/channels", json={"value": {"whatsapp": {"enabled": True, "business_number": "+1 202 555 0100", "sip_host": "localhost"}}}, headers=H)
    assert r.status_code == 422 and "host name" in r.json()["error"]          # "localhost" isn't a public name
    r = adm.post("/api/system/channels", json={"value": {"whatsapp": {"enabled": True, "business_number": "+1 202 555 0100", "sip_host": "pbx.fastpay.example"}}}, headers=H)
    assert r.status_code == 200
    # turn on at Meta: SIP to our host, SDES, G.711; the password is fetched and sealed for the PBX
    r = adm.post("/api/system/channels/whatsapp-calls/on", headers=H)
    assert r.status_code == 200, r.text
    cl = prov.wa_settings["calling"]
    assert cl["status"] == "ENABLED" and cl["srtp_key_exchange_protocol"] == "SDES" and cl["audio"]["additional_codecs"] == ["PCMU", "PCMA"]
    assert cl["sip"] == {"status": "ENABLED", "servers": [{"hostname": "pbx.fastpay.example", "port": 5061}]}
    st = r.json()["config"]["whatsapp"]
    assert st["secrets_set"]["sip_password"] and "Meta-SIP-pass" not in json.dumps(r.json())
    adm.post("/api/system/channels", json={"value": {"whatsapp": {"enabled": True, "calls": True}}}, headers=H)
    from app import pbx, trunks
    with dbm._Session() as db:
        w = channels.cfg(db)["whatsapp"]
        assert trunks.unseal(w["secrets"]["sip_password"][3:]) == "Meta-SIP-pass;7"
        b = pbx.bundle(db)
    pj, dp = b["files"]["fastpay_pjsip.conf"], b["files"]["fastpay_dialplan.conf"]
    assert b["firewall"]["whatsapp_calls"] is True
    assert "[12025550100]" in pj and "aors = 12025550100" in pj and "identify_by = auth_username" in pj and "username = 12025550100" in pj and "media_encryption = sdes" in pj
    assert "from_domain = pbx.fastpay.example" in pj and "contact = sip:wa.meta.vc:5061\\;transport=tls" in pj and "@@SECRET:" in pj
    assert "Meta-SIP-pass" not in pj                                           # only the sealed value travels
    acl = pj[pj.index("[acl-sip]"):]
    assert acl.index("@@META_PERMITS@@") < acl.index("permit")                # Meta's ranges go into the SIP access list
    assert "[from-whatsapp]" in dp and "Goto(from-trunk,${EXTEN},1)" in dp and "_*95XXXXXXXX" in dp and "PJSIP/${CC_WA_TO}@12025550100" in dp
    # an agent's call: a one-use code for that agent's phone only; the number never reaches the page
    agent = login("agent")
    c = TestClient(app)
    wa_post(c, wa_msg("15557770003", "Please call me", "wamid.C1", name="Call Customer"))
    cid = next(i for i in agent.get("/api/inbox?view=unassigned&channel=whatsapp").json()["items"] if i["name"] == "Call Customer")["id"]
    conv = agent.get(f"/api/inbox/{cid}").json()
    assert conv["wa_calls"] is True
    d = agent.post(f"/api/inbox/{cid}/call", headers=H).json()
    assert d["dial"].startswith("*95") and len(d["dial"]) == 11 and "15557770003" not in json.dumps(d)
    with dbm._Session() as db:
        from app.models import User
        from app.phone import extension
        ext = extension(db, db.scalar(select(User).where(User.username == "agent")))
        assert channels.dial_lookup(db, d["dial"][3:], "9999") == ""         # another phone: nothing (and the code is used up)
    d = agent.post(f"/api/inbox/{cid}/call", headers=H).json()
    with dbm._Session() as db:
        assert channels.dial_lookup(db, d["dial"][3:], ext) == "+15557770003"
        assert channels.dial_lookup(db, d["dial"][3:], ext) == ""             # one use
    # ask permission to call; the customer's answer shows in the thread
    r = agent.post(f"/api/inbox/{cid}/call-permission", json={}, headers=H)
    assert r.json()["status"] == "sent" and prov.wa_sent[-1]["interactive"]["type"] == "call_permission_request"
    rep = wa_msg("15557770003", "", "wamid.C2", name="Call Customer", type="interactive",
                 interactive={"type": "call_permission_reply", "call_permission_reply": {"response": "accept", "expiration_timestamp": int(time.time()) + 7 * 86400}})
    del rep["entry"][0]["changes"][0]["value"]["messages"][0]["text"]
    wa_post(c, rep)
    assert agent.get(f"/api/inbox/{cid}").json()["messages"][-1]["body"].startswith("The customer allowed WhatsApp calls until")
    # the PBX reports calls: a missed call from the customer and an answered call show in the conversation
    from app.fastagi import _call_end
    now = int(time.time())
    with dbm._Session() as db:
        _call_end(db, {"uniqueid": "wa-1", "direction": "in", "via": "whatsapp", "caller": "+15557770003", "t0": str(now - 60), "end": str(now - 50),
                       "queue": "CS-English", "member": "", "qstart": str(now - 58), "holdtime": "8"})
        _call_end(db, {"uniqueid": "wa-2", "direction": "in", "via": "whatsapp", "caller": "+15557770003", "t0": str(now - 200), "end": str(now),
                       "queue": "CS-English", "member": f"PJSIP/{ext}", "qstart": str(now - 190), "holdtime": "10"})
        _call_end(db, {"uniqueid": "wa-3", "direction": "out", "via": "whatsapp", "wa_to": "+15557770003", "agent_ext": ext, "t0": str(now), "end": str(now + 75),
                       "answered": "70"})
        db.commit()
    msgs = agent.get(f"/api/inbox/{cid}").json()["messages"]
    calls = [m for m in msgs if m["status"] == "call"]
    assert [m["body"] for m in calls] == ["WhatsApp call from the customer · 3:00 · answered by Agent Demo", "Missed WhatsApp call from the customer",
                                          "WhatsApp call to the customer · 1:10 · by Agent Demo"]          # in the order they happened
    with dbm._Session() as db:
        assert channels.call_logged(db, {"uniqueid": "wa-2", "direction": "in", "via": "whatsapp", "caller": "+15557770003"}) is None   # reported once
    # TLS check: the same test Meta does (certificate must match the host name)
    d = tmp_path
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=localhost",
                    "-addext", "subjectAltName=DNS:localhost", "-keyout", d / "k.pem", "-out", d / "c.pem"], check=True, capture_output=True)
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.load_cert_chain(d / "c.pem", d / "k.pem")
    import socket as so
    srv = so.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    port = srv.getsockname()[1]

    def serve():
        for _ in range(2):
            try:
                cn, _ = srv.accept()
                ctx.wrap_socket(cn, server_side=True).close()
            except OSError:
                pass
    threading.Thread(target=serve, daemon=True).start()
    os.environ["CC_SMTP_TEST_CA"] = str(d / "c.pem")
    ok = channels.tls_check("localhost", port)
    assert ok["ok"] and "valid certificate" in ok["detail"]
    os.environ["CC_SMTP_TEST_CA"] = env.get("ca", os.environ["CC_SMTP_TEST_CA"])
    srv.close()
    assert not channels.tls_check("localhost", 9)["ok"]
    # switching off at Meta
    assert adm.post("/api/system/channels/whatsapp-calls/off", headers=H).status_code == 200 and prov.wa_settings["calling"]["status"] == "DISABLED"
    adm.post("/api/system/channels", json={"value": {"whatsapp": {"enabled": True, "calls": False}}}, headers=H)
    with dbm._Session() as db:
        dp = pbx.bundle(db)["files"]["fastpay_dialplan.conf"]
    assert "exten => _*95X.,1,Playback(ss-noservice)" in dp and "PJSIP/${CC_WA_TO}@" not in dp


def test_call_straight_to_a_person_counts_as_answered(env):
    """A WhatsApp number routed straight to an extension (no queue): Dial() answers, the PBX reports peer + talk time."""
    from app.fastagi import _call_end
    from app.models import Call, User
    from app.phone import extension
    setup_all(env)
    now = int(time.time())
    with dbm._Session() as db:
        ext = extension(db, db.scalar(select(User).where(User.username == "agent")))
        _call_end(db, {"uniqueid": "wa-direct-1", "direction": "in", "via": "whatsapp", "caller": "+15557770009", "t0": str(now - 30), "end": str(now),
                       "member": "", "peer": f"PJSIP/{ext}-0000000a", "talk": "24"})
        _call_end(db, {"uniqueid": "wa-direct-2", "direction": "in", "via": "whatsapp", "caller": "+15557770009", "t0": str(now - 20), "end": str(now),
                       "member": "", "peer": f"PJSIP/{ext}-0000000b", "talk": ""})                    # rang, nobody answered
        db.commit()
        rows = {m.external_id: m.body for m in db.scalars(select(ChannelMessage).where(ChannelMessage.external_id.in_(["call:wa-direct-1", "call:wa-direct-2"])))}
        assert rows == {"call:wa-direct-1": "WhatsApp call from the customer · 0:24 · answered by Agent Demo",
                        "call:wa-direct-2": "Missed WhatsApp call from the customer"}
        call = db.scalar(select(Call).where(Call.external_id == "wa-direct-1"))
        assert call.handled_by == "human" and call.agent_id and call.handle_s == 24                       # reports count it too


def test_v93_readiness_template_sync_and_new_channel_tests(env):
    """9.3: fetch approved templates from Meta, test SMS / website / app chat, and one readiness list per channel."""
    adm, _ = setup_all(env)
    r = adm.post("/api/system/channels/whatsapp/templates/sync", headers=H)
    assert r.status_code == 422 and "Business Account ID" in r.json()["error"]
    adm.post("/api/system/channels", json={"value": {"whatsapp": {"enabled": True, "business_account_id": "404404"}}}, headers=H)
    r = adm.post("/api/system/channels/whatsapp/templates/sync", headers=H)
    assert r.status_code == 422 and "does not exist" in r.json()["error"], r.text
    adm.post("/api/system/channels", json={"value": {"whatsapp": {"enabled": True, "business_account_id": "2233445566"}}}, headers=H)
    r = adm.post("/api/system/channels/whatsapp/templates/sync", headers=H)
    assert r.status_code == 200, r.text
    j = r.json()
    names = [(t["name"], t["params"]) for t in j["config"]["whatsapp"]["templates"]]
    assert names == [("transfer_update", 2), ("callback_offer", 1)], names                # both pages read; only APPROVED kept
    assert "kyc_reminder (am): pending" in j["detail"] and "wa-token-1" not in r.text
    with dbm._Session() as db:
        assert db.scalar(select(AuditLog).where(AuditLog.action == "channel_templates_sync")) is not None

    t = adm.post("/api/system/channels/test/sms", headers=H).json()
    assert t["ok"] is False and "switched off" in t["detail"]
    t = adm.post("/api/system/channels/test/webchat", headers=H).json()
    assert not t["ok"] and "switched off" in t["detail"]
    assert adm.post("/api/system/channels", json={"value": {"webchat": {"enabled": True, "allowed_origins": []}}}, headers=H).status_code == 422
    adm.post("/api/system/channels", json={"value": {"appchat": {"enabled": True}}}, headers=H)
    adm.post("/api/system/channels", json={"value": {"webchat": {"enabled": True, "allowed_origins": ["https://www.fastpay.example"]}}}, headers=H)
    t = adm.post("/api/system/channels/test/webchat", headers=H).json()
    assert t["ok"] and "1 address" in t["detail"], t
    t = adm.post("/api/system/channels/test/appchat", headers=H).json()
    assert ("mobile-app key" in t["detail"]) != t["ok"]

    rd = adm.get("/api/system/channels/readiness", headers=H)
    assert rd.status_code == 200, rd.text
    rd = rd.json()
    assert set(rd["channels"]) == {"whatsapp", "telegram", "email", "sms", "webchat", "appchat"}
    assert rd["public"]["ok"] is False and "http" in rd["public"]["detail"]                 # the test client is plain http://testserver
    wa = rd["channels"]["whatsapp"]
    assert wa["steps"][0]["done"] and wa["steps"][4]["done"] and wa["state"] in ("started", "live")
    assert not rd["channels"]["sms"]["steps"][0]["done"] and rd["channels"]["sms"]["steps"][0]["fix"]
    assert rd["addresses"]["sms_inbound"].startswith("http://testserver/api/channels/sms/inbound?token=")
    assert 'chat/widget.js' in rd["addresses"]["webchat_snippet"]
    assert all(s["fix"] == "" for ch in rd["channels"].values() for s in ch["steps"] if s["done"])
    assert login("supervisor").get("/api/system/channels/readiness").status_code == 403


def test_v93_public_address_rules():
    assert channels._public("https://cc.fastpay.example")[0]
    assert not channels._public("http://cc.fastpay.example")[0]
    assert not channels._public("https://192.168.1.20")[0] and "private" in channels._public("https://192.168.1.20")[1]
    assert not channels._public("https://localhost:8443")[0]
    assert not channels._public("https://41.0.0.5")[0]
