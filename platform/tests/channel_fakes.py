"""Stand-ins for Meta's WhatsApp Cloud API, the Telegram Bot API and an IMAP mailbox, for tests and demos.
Run alone to keep them up for a demo:  python -m tests.channel_fakes <http-port> <imap-port> <cert.pem> <key.pem>"""
from __future__ import annotations

import asyncio
import re
import socket
import ssl
import threading
import time

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

def _png(w=180, h=110, rgb=(29, 78, 216)) -> bytes:
    """A small, valid PNG (a plain blue card) for pretend photos."""
    import struct
    import zlib
    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


PNG = _png()
TG_TOKEN = "123456789:AAH-test-token-for-fastpay-blue-abcdefgh"


class Provider:
    def __init__(self):
        self.wa_sent: list[dict] = []
        self.wa_media: dict[str, tuple[str, bytes]] = {}   # uploaded by the business: id -> (type, bytes)
        self.wa_settings: dict = {"calling": {"status": "DISABLED", "sip": {"status": "DISABLED", "servers": []}}}
        self.sip_password = "Meta-SIP-pass;7"
        self.tg_files: list[dict] = []
        self.blobs: dict[str, tuple[str, bytes]] = {}     # media the customer "sent": id -> (type, bytes); others are a PNG
        self.tg_sent: list[dict] = []
        self.tg_updates: list[dict] = []
        self.next_update = 1
        self.app = self._app()

    def tg_message(self, chat_id: int, text: str = "", first="Abebe", last="Kebede", username="abebe_k", **extra):
        u = {"update_id": self.next_update, "message": {"message_id": 100 + self.next_update, "date": int(time.time()),
                                                         "chat": {"id": chat_id, "type": "private"},
                                                         "from": {"id": chat_id, "first_name": first, "last_name": last, "username": username}, **extra}}
        if text:
            u["message"]["text"] = text
        self.next_update += 1
        self.tg_updates.append(u)

    def _app(self) -> FastAPI:
        app, me = FastAPI(), self

        @app.post("/graph/{pnid}/messages")
        async def wa_send(pnid: str, request: Request):
            if request.headers.get("authorization") != "Bearer wa-token-1":
                return JSONResponse({"error": {"code": 190, "message": "Invalid OAuth access token"}}, 401)
            body = await request.json()
            if body["to"] == "15550000000":
                return JSONResponse({"error": {"code": 131026, "message": "Message undeliverable"}}, 400)
            me.wa_sent.append(body)
            return {"messaging_product": "whatsapp", "messages": [{"id": f"wamid.out{len(me.wa_sent)}"}]}

        @app.post("/graph/{pnid}/media")
        async def wa_upload(pnid: str, request: Request):
            if request.headers.get("authorization") != "Bearer wa-token-1":
                return JSONResponse({"error": {"code": 190, "message": "Invalid OAuth access token"}}, 401)
            form = await request.form()
            f = form["file"]
            mid = f"up{len(me.wa_media) + 1}"
            me.wa_media[mid] = (form["type"], await f.read())
            return {"id": mid}

        @app.post("/graph/{pnid}/settings")
        async def wa_settings_set(pnid: str, request: Request):
            body = await request.json()
            cl = me.wa_settings["calling"]
            new = body.get("calling", {})
            cl.update({k: v for k, v in new.items() if k != "sip"})
            if "sip" in new:
                cl["sip"] = {"status": new["sip"].get("status"), "servers": [dict(x) for x in new["sip"].get("servers", [])]}
            return {"success": True}

        @app.get("/graph/{pnid}/settings")
        async def wa_settings_get(pnid: str, request: Request, include_sip_credentials: str = ""):
            import copy
            out = copy.deepcopy(me.wa_settings)
            for x in out["calling"]["sip"]["servers"]:
                x["sip_user_password"] = me.sip_password if include_sip_credentials == "true" else "[REDACTED]"
            return out

        @app.get("/graph/{waba}/message_templates")
        async def wa_templates(waba: str, request: Request, after: str = ""):
            if request.headers.get("authorization") != "Bearer wa-token-1":
                return JSONResponse({"error": {"code": 190, "message": "Invalid OAuth access token"}}, 401)
            if waba == "404404":
                return JSONResponse({"error": {"code": 100, "message": "Unsupported get request. Object with ID '404404' does not exist"}}, 400)
            page1 = [{"name": "transfer_update", "language": "en_US", "status": "APPROVED",
                      "components": [{"type": "HEADER", "format": "TEXT", "text": "FastPay"}, {"type": "BODY", "text": "Hello {{1}}, about your transfer {{2}}: please reply here."}]},
                     {"name": "kyc_reminder", "language": "am", "status": "PENDING", "components": [{"type": "BODY", "text": "Selam {{1}}"}]}]
            page2 = [{"name": "callback_offer", "language": "en_US", "status": "APPROVED", "components": [{"type": "BODY", "text": "We tried to call you, {{1}}."}]},
                     {"name": "promo_x", "language": "en_US", "status": "REJECTED", "components": [{"type": "BODY", "text": "Win!"}]}]
            if after == "p2":
                return {"data": page2, "paging": {"cursors": {"before": "p2", "after": "end"}}}
            return {"data": page1, "paging": {"cursors": {"after": "p2"}, "next": str(request.base_url) + f"graph/{waba}/message_templates?after=p2"}}

        @app.get("/graph/media/{name}")
        async def wa_media_bytes(name: str, request: Request):
            if name in me.blobs:
                return Response(me.blobs[name][1], media_type=me.blobs[name][0])
            return Response(PNG, media_type="image/png")

        @app.get("/graph/{oid}")
        async def wa_get(oid: str, request: Request):
            if request.headers.get("authorization") != "Bearer wa-token-1":
                return JSONResponse({"error": {"code": 190, "message": "Invalid OAuth access token"}}, 401)
            if oid in me.blobs:
                return {"url": str(request.base_url) + "graph/media/" + oid, "mime_type": me.blobs[oid][0], "file_size": len(me.blobs[oid][1]), "id": oid}
            if oid.startswith("media"):
                return {"url": str(request.base_url) + "graph/media/" + oid, "mime_type": "image/png", "file_size": len(PNG), "id": oid}
            return {"display_phone_number": "+1 202-555-0100", "verified_name": "FastPay", "quality_rating": "GREEN", "id": oid}

        @app.post("/bot{token}/{method}")
        async def tg(token: str, method: str, request: Request):
            if token != TG_TOKEN:
                return JSONResponse({"ok": False, "error_code": 401, "description": "Unauthorized"}, 401)
            ctype = request.headers.get("content-type", "")
            if ctype.startswith("multipart/"):
                form = await request.form()
                p = {k: v for k, v in form.items() if isinstance(v, str)}
                for k, v in form.items():
                    if not isinstance(v, str):
                        p["_file"] = {"field": k, "name": v.filename, "type": v.content_type, "data": await v.read()}
                if p.get("chat_id", "").lstrip("-").isdigit():
                    p["chat_id"] = int(p["chat_id"])
            else:
                p = await request.json() if (await request.body()) else {}
            if method == "getMe":
                return {"ok": True, "result": {"id": 123456789, "is_bot": True, "first_name": "FastPay Support", "username": "FastPaySupportBot"}}
            if method == "getWebhookInfo":
                return {"ok": True, "result": {"url": ""}}
            if method == "getUpdates":
                off = int(p.get("offset") or 0)
                return {"ok": True, "result": [u for u in me.tg_updates if u["update_id"] >= off]}
            if method == "sendMessage":
                if p["chat_id"] == 999:
                    return JSONResponse({"ok": False, "error_code": 403, "description": "Forbidden: bot was blocked by the user"}, 403)
                me.tg_sent.append(p)
                return {"ok": True, "result": {"message_id": 5000 + len(me.tg_sent), "chat": {"id": p["chat_id"]}}}
            if method in ("sendVoice", "sendPhoto", "sendDocument", "sendAudio", "sendVideo"):
                if p["chat_id"] == 999:
                    return JSONResponse({"ok": False, "error_code": 403, "description": "Forbidden: bot was blocked by the user"}, 403)
                me.tg_files.append({"method": method, **p})
                return {"ok": True, "result": {"message_id": 7000 + len(me.tg_files), "chat": {"id": p["chat_id"]}}}
            if method == "getFile":
                b = me.blobs.get(p["file_id"], ("image/png", PNG))[1]
                return {"ok": True, "result": {"file_id": p["file_id"], "file_size": len(b), "file_path": "files/" + p["file_id"]}}
            return JSONResponse({"ok": False, "description": "unknown method"}, 404)

        @app.get("/file/bot{token}/{path:path}")
        async def tg_file(token: str, path: str):
            fid = path.rsplit("/", 1)[-1]
            t, b = me.blobs.get(fid, ("image/png", PNG))
            return Response(b, media_type=t)
        return app


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def serve_http(prov: Provider, port: int):
    srv = uvicorn.Server(uvicorn.Config(prov.app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    return srv


class Mailbox:
    """A tiny IMAP4rev1 server over TLS: one account, one folder, enough for LOGIN, SELECT/EXAMINE, SEARCH UNSEEN, FETCH, STORE."""
    def __init__(self, user="support@fastpay.example", password="Box-Pass-1"):
        self.user, self.password = user, password
        self.msgs: list[dict] = []         # {"uid", "raw", "seen"}

    def deliver(self, raw: bytes):
        self.msgs.append({"uid": len(self.msgs) + 1, "raw": raw, "seen": False})

    async def handle(self, reader, writer):
        def out(s: str):
            writer.write(s.encode() + b"\r\n")
        out("* OK test IMAP ready")
        authed, selected = False, False
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                parts = line.decode(errors="replace").rstrip("\r\n").split(" ")
                tag, cmd, args = parts[0], (parts[1].upper() if len(parts) > 1 else ""), parts[2:]
                uid = False
                if cmd == "UID":
                    uid, cmd, args = True, args[0].upper(), args[1:]
                if cmd == "CAPABILITY":
                    out("* CAPABILITY IMAP4rev1 AUTH=PLAIN")
                    out(f"{tag} OK done")
                elif cmd == "LOGIN":
                    u, p = (a.strip('"') for a in args[:2])
                    if u == self.user and p == self.password:
                        authed = True
                        out(f"{tag} OK logged in")
                    else:
                        out(f"{tag} NO [AUTHENTICATIONFAILED] Invalid credentials")
                elif cmd in ("SELECT", "EXAMINE"):
                    if not authed:
                        out(f"{tag} NO login first")
                        continue
                    if " ".join(args).strip('"').upper() != "INBOX":
                        out(f"{tag} NO no such folder")
                        continue
                    selected = True
                    out(f"* {len(self.msgs)} EXISTS")
                    out("* 0 RECENT")
                    out(f"{tag} OK [READ-WRITE] selected")
                elif cmd == "SEARCH" and selected:
                    ids = [str(m["uid"] if uid else i + 1) for i, m in enumerate(self.msgs) if not m["seen"]]
                    out("* SEARCH " + " ".join(ids))
                    out(f"{tag} OK search done")
                elif cmd == "FETCH" and selected:
                    want = int(args[0])
                    for i, m in enumerate(self.msgs):
                        if (m["uid"] if uid else i + 1) == want:
                            writer.write(f"* {i + 1} FETCH (UID {m['uid']} BODY[] {{{len(m['raw'])}}}\r\n".encode() + m["raw"] + b")\r\n")
                    out(f"{tag} OK fetch done")
                elif cmd == "STORE" and selected:
                    want = int(args[0])
                    for i, m in enumerate(self.msgs):
                        if (m["uid"] if uid else i + 1) == want and "\\Seen" in " ".join(args):
                            m["seen"] = True
                            out(f"* {i + 1} FETCH (FLAGS (\\Seen))")
                    out(f"{tag} OK store done")
                elif cmd == "LOGOUT":
                    out("* BYE")
                    out(f"{tag} OK bye")
                    await writer.drain()
                    break
                else:
                    out(f"{tag} BAD unknown {cmd}")
                await writer.drain()
        finally:
            writer.close()


def serve_imap(box: Mailbox, port: int, cert: str, key: str):
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.load_cert_chain(cert, key)
    loop = asyncio.new_event_loop()

    def run():
        asyncio.set_event_loop(loop)
        loop.run_until_complete(asyncio.start_server(box.handle, "127.0.0.1", port, ssl=ctx))
        loop.run_forever()
    threading.Thread(target=run, daemon=True).start()
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), 0.2).close()
            break
        except OSError:
            time.sleep(0.05)
    return loop


if __name__ == "__main__":
    import sys
    p = Provider()
    serve_http(p, int(sys.argv[1]))
    serve_imap(Mailbox(), int(sys.argv[2]), sys.argv[3], sys.argv[4])
    print("fakes up", flush=True)
    while True:
        time.sleep(3600)
