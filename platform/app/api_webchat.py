"""9.2: website chat (public, from the allowed website addresses only) and app chat (the app's server, with the app key)."""
from __future__ import annotations

import json
from datetime import datetime

from fastapi import APIRouter, Body, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from . import channels, db as dbm, settings_store, surveys, webchat

router = APIRouter()


def _cors(request: Request, db) -> dict:
    o = request.headers.get("origin")
    if o and webchat.origin_ok(db, o):
        return {"Access-Control-Allow-Origin": o, "Vary": "Origin", "Access-Control-Allow-Headers": "Content-Type, X-Chat-Token",
                "Access-Control-Allow-Methods": "GET, POST, OPTIONS", "Access-Control-Max-Age": "600"}
    return {}


def _reply(request: Request, db, body: dict, status: int = 200) -> JSONResponse:
    return JSONResponse(body, status, headers={**_cors(request, db), "Cache-Control": "no-store"})


def _guard(request: Request, db) -> None:
    """Only pages on FastPay's allowed website addresses (or no browser at all is refused too: the widget always sends Origin)."""
    if not webchat.origin_ok(db, request.headers.get("origin")):
        raise HTTPException(403, "This website may not use FastPay chat")


def _tenant(request: Request) -> str:
    return request.query_params.get("t") or settings_store.TENANT


@router.get("/chat/widget.js", include_in_schema=False)
def widget(request: Request):
    base = f"{request.headers.get('x-forwarded-proto', request.url.scheme)}://{request.headers.get('host')}"
    js = webchat.WIDGET.replace("%BASE_JSON%", json.dumps(base)).replace("%BASE%", base)
    return Response(js, media_type="application/javascript", headers={"Cache-Control": "max-age=300", "Cross-Origin-Resource-Policy": "cross-origin"})


@router.options("/api/public/chat/{rest:path}", include_in_schema=False)
def preflight(rest: str, request: Request):
    with dbm.system_session(_tenant(request)) as db:
        h = _cors(request, db)
    return Response(status_code=204 if h else 403, headers=h)


@router.get("/api/public/chat/config", include_in_schema=False)
def config(request: Request):
    with dbm.system_session(_tenant(request)) as db:
        c = channels.cfg(db)["webchat"]
        ok = webchat.origin_ok(db, request.headers.get("origin"))
        return _reply(request, db, {"enabled": ok, **({k: c[k] for k in ("title", "greeting", "color", "ask_contact", "privacy_note")} if ok else {})})


@router.post("/api/public/chat/start", include_in_schema=False)
def start(request: Request, name: str = Body(""), contact: str = Body(""), text: str = Body(...)):
    with dbm.system_session(_tenant(request)) as db:
        _guard(request, db)
        try:
            tok, m = webchat.start(db, name, contact, text)
        except webchat.Refused as e:
            return _reply(request, db, {"error": str(e)}, 422)
        db.commit()
        return _reply(request, db, {"token": tok})


@router.post("/api/public/chat/messages", include_in_schema=False)
def send(request: Request, text: str = Body(..., embed=True)):
    with dbm.system_session(_tenant(request)) as db:
        _guard(request, db)
        conv = webchat.conv_of(db, request.headers.get("x-chat-token", ""))
        if conv is None:
            return _reply(request, db, {"error": "Start a new chat"}, 401)
        try:
            webchat.say(db, "webchat", conv.contact_key, text)
        except webchat.Refused as e:
            return _reply(request, db, {"error": str(e)}, 422)
        db.commit()
        return _reply(request, db, {"ok": True})


@router.get("/api/public/chat/messages", include_in_schema=False)
def history(request: Request, after: str | None = None):
    with dbm.system_session(_tenant(request)) as db:
        _guard(request, db)
        conv = webchat.conv_of(db, request.headers.get("x-chat-token", ""))
        if conv is None:
            return _reply(request, db, {"error": "Start a new chat"}, 401)
        try:
            a = datetime.fromisoformat(after) if after else None
        except ValueError:
            a = None
        return _reply(request, db, {"messages": webchat.messages(db, "webchat", conv.contact_key, a), "status": conv.status})


# ---------------------------------------------------------------- the mobile app's server
def _app(request: Request, db) -> None:
    if not channels.cfg(db)["appchat"].get("enabled"):
        raise HTTPException(403, "App chat is switched off (System settings › Messaging channels)")
    if not surveys.app_key_ok(db, request.headers.get("x-app-key")):
        raise HTTPException(401, "Wrong or missing app key")


@router.post("/api/public/app/chat/messages", include_in_schema=False)
def app_send(request: Request, customer_id: str = Body(...), text: str = Body(...), tenant: str | None = Body(None),
             name: str | None = Body(None, max_length=120), phone: str | None = Body(None, max_length=30)):
    """9.3: name and phone are optional; they help agents when the customer is not yet in FastCC's records."""
    with dbm.system_session(tenant or settings_store.TENANT) as db:
        _app(request, db)
        try:
            m = webchat.app_message(db, customer_id, text, name=name, phone=phone)
        except webchat.Refused as e:
            raise HTTPException(403 if "closed" in str(e) else 422, str(e))
        db.commit()
        return {"ok": True, "id": m.id}


@router.get("/api/public/app/chat/messages", include_in_schema=False)
def app_history(request: Request, customer_id: str, after: str | None = None, tenant: str | None = None):
    with dbm.system_session(tenant or settings_store.TENANT) as db:
        _app(request, db)
        try:
            a = datetime.fromisoformat(after) if after else None
        except ValueError:
            raise HTTPException(422, "after: an ISO time")
        return {"messages": webchat.messages(db, "appchat", webchat.app_key(customer_id), a)}
