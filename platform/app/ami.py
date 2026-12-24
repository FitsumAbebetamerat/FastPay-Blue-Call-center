"""The Asterisk management interface (AMI), used for one thing: moving a call (Redirect) from the Workspace, which ARI can't do
for calls that aren't in a Stasis application. The AMI user can only do call actions and is reachable only from the app server
(infra/asterisk/manager.conf)."""
from __future__ import annotations

import asyncio
import os
import re
from urllib.parse import urlparse


class AmiError(RuntimeError):
    pass


def configured() -> bool:
    return bool(os.environ.get("CC_AMI_PASSWORD"))


def _host() -> str:
    h = os.environ.get("CC_AMI_HOST", "")
    if h:
        return h
    return urlparse(os.environ.get("CC_ARI_URL", "")).hostname or "127.0.0.1"


async def _read(reader: asyncio.StreamReader) -> dict:
    out: dict[str, str] = {}
    while True:
        line = (await asyncio.wait_for(reader.readline(), 5)).decode(errors="replace").rstrip("\r\n")
        if not line:
            if out:
                return out
            continue
        k, _, v = line.partition(":")
        out[k.strip()] = v.strip()


def _safe(v: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_+./@;*#-]{1,80}", v or ""):
        raise AmiError(f"unsafe value {v!r}")
    return v


async def action(fields: dict[str, str]) -> dict:
    if not configured():
        raise AmiError("The phone system's management interface isn't set up (CC_AMI_PASSWORD).")
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(_host(), int(os.environ.get("CC_AMI_PORT", "5038"))), 5)
    except (OSError, asyncio.TimeoutError) as e:
        raise AmiError(f"The phone system isn't answering ({type(e).__name__}).")
    try:
        await asyncio.wait_for(reader.readline(), 5)                       # banner
        writer.write(f"Action: Login\r\nUsername: {os.environ.get('CC_AMI_USER', 'cc')}\r\nSecret: {os.environ['CC_AMI_PASSWORD']}\r\nEvents: off\r\n\r\n".encode())
        await writer.drain()
        r = await _read(reader)
        if r.get("Response") != "Success":
            raise AmiError("The phone system refused the platform's sign-in (CC_AMI_PASSWORD differs from pbx.env).")
        writer.write(("".join(f"{k}: {_safe(v)}\r\n" for k, v in fields.items()) + "\r\n").encode())
        await writer.drain()
        r = await _read(reader)
        writer.write(b"Action: Logoff\r\n\r\n")
        await writer.drain()
        return r
    except asyncio.TimeoutError:
        raise AmiError("The phone system didn't answer in time.")
    finally:
        writer.close()


async def redirect(channel: str, context: str, exten: str) -> None:
    r = await action({"Action": "Redirect", "Channel": channel, "Context": context, "Exten": exten, "Priority": "1"})
    if r.get("Response") != "Success":
        raise AmiError(r.get("Message") or "The phone system couldn't move the call.")
