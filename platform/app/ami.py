"""The Asterisk management interface (AMI): moving a call (Redirect) from the Workspace, which ARI can't do for calls that
aren't in a Stasis application, and (8.4.8) the switchboard: live queue status, adding, removing and pausing queue agents. The AMI user can only do call actions and is reachable only from the app server
(infra/asterisk/manager.conf)."""
from __future__ import annotations

import asyncio
import os
import re
from urllib.parse import urlparse
from . import secrets_service as _sv


class AmiError(RuntimeError):
    pass


def configured() -> bool:
    return bool(_sv.secret("pbx/ami-password", "ami"))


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
    if not re.fullmatch(r"[A-Za-z0-9_+./@;*#, ()-]{1,80}", v or ""):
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
        writer.write(f"Action: Login\r\nUsername: {os.environ.get('CC_AMI_USER', 'cc')}\r\nSecret: {_sv.secret('pbx/ami-password', 'ami')}\r\nEvents: off\r\n\r\n".encode())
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


async def action_list(fields: dict[str, str], most: int = 5000) -> list[dict]:
    """Actions that answer with a list of events (QueueStatus …): every event up to the one marked EventList: Complete."""
    if not configured():
        raise AmiError("The phone system's management interface isn't set up (CC_AMI_PASSWORD).")
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(_host(), int(os.environ.get("CC_AMI_PORT", "5038"))), 5)
    except (OSError, asyncio.TimeoutError) as e:
        raise AmiError(f"The phone system isn't answering ({type(e).__name__}).")
    try:
        await asyncio.wait_for(reader.readline(), 5)
        writer.write(f"Action: Login\r\nUsername: {os.environ.get('CC_AMI_USER', 'cc')}\r\nSecret: {_sv.secret('pbx/ami-password', 'ami')}\r\nEvents: off\r\n\r\n".encode())
        await writer.drain()
        if (await _read(reader)).get("Response") != "Success":
            raise AmiError("The phone system refused the platform's sign-in (CC_AMI_PASSWORD differs from pbx.env).")
        writer.write(("".join(f"{k}: {_safe(v)}\r\n" for k, v in fields.items()) + "ActionID: cc-list\r\n\r\n").encode())
        await writer.drain()
        first = await _read(reader)
        if first.get("Response") == "Error":
            raise AmiError(first.get("Message") or "The phone system refused the request.")
        out = []
        for _ in range(most):
            ev = await _read(reader)
            if ev.get("EventList", "").lower() == "complete":
                break
            out.append(ev)
        writer.write(b"Action: Logoff\r\n\r\n")
        await writer.drain()
        return out
    except asyncio.TimeoutError:
        raise AmiError("The phone system didn't answer in time.")
    finally:
        writer.close()


async def checked(fields: dict[str, str]) -> dict:
    r = await action(fields)
    if r.get("Response") != "Success":
        raise AmiError(r.get("Message") or "The phone system refused the request.")
    return r


async def redirect(channel: str, context: str, exten: str) -> None:
    r = await action({"Action": "Redirect", "Channel": channel, "Context": context, "Exten": exten, "Priority": "1"})
    if r.get("Response") != "Success":
        raise AmiError(r.get("Message") or "The phone system couldn't move the call.")
