"""FastAGI server: lets Asterisk run the IVR.

Dialplan:  same => n,AGI(agi://ivr:4573/fastpay)
For each call Asterisk opens a TCP connection, sends the agi_* variables, then follows the commands we send:
play prompts (STREAM FILE / SAY NUMBER), collect key presses (GET DATA), and finally set channel variables
(IVR_ROUTE, IVR_QUEUE, IVR_INTENT, IVR_LANG, IVR_PRIORITY, IVR_SESSION, IVR_CUSTOMER) that the dialplan
uses to queue the call or send it to the AI agent. Recordings live under sounds/fastpay/<lang>/<prompt>.

Run:  python -m app.fastagi   (port from CC_AGI_PORT, default 4573). Only reachable from the PBX network.
"""
from __future__ import annotations

import asyncio
from contextvars import ContextVar
import logging
import os
import re

from . import db as dbm
from . import ivr
from .models import IvrSession

log = logging.getLogger("cc_fastagi")
ESC = '"0123456789*#"'


class Hangup(Exception):
    pass


class Agi:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.r, self.w = reader, writer
        self.env: dict[str, str] = {}

    async def read_env(self):
        while True:
            line = (await self.r.readline()).decode(errors="ignore").rstrip("\r\n")
            if not line:
                break
            k, _, v = line.partition(":")
            self.env[k.strip()] = v.strip()

    async def cmd(self, command: str) -> tuple[int, str, str]:
        self.w.write((command + "\n").encode())
        await self.w.drain()
        line = (await self.r.readline()).decode(errors="ignore").strip()
        if not line or line.startswith("HANGUP") or line.startswith("511"):
            raise Hangup()
        m = re.match(r"(\d{3}) result=(-?[^\s]*)\s*(.*)", line)
        if not m:
            return 0, "", line
        code, res, rest = int(m.group(1)), m.group(2), m.group(3)
        if res == "-1":
            raise Hangup()
        return code, res, rest

    async def play(self, segments: list, interruptible: bool) -> str:
        """Plays prompts; returns the key the caller pressed to interrupt, if any."""
        for sgm in segments:
            if "number" in sgm:
                _, res, _ = await self.cmd(f'SAY NUMBER {int(sgm["number"])} {ESC if interruptible else chr(34) * 2}')
            elif "digits" in sgm:
                _, res, _ = await self.cmd(f'SAY DIGITS {sgm["digits"]} {ESC if interruptible else chr(34) * 2}')
            else:
                try:
                    _, res, _ = await self.cmd(f'STREAM FILE {sgm["audio"]} {ESC if interruptible else chr(34) * 2}')
                except Hangup:
                    # Asterisk also answers -1 when the recording doesn't exist. If the caller is still there, skip the
                    # prompt instead of dropping the call (record it: IVR page > Prompts & recordings).
                    await self.cmd("CHANNEL STATUS")  # raises Hangup again if the caller really hung up
                    log.warning("IVR prompt recording missing on the PBX: %s", sgm["audio"])
                    res = "0"
            if interruptible and res not in ("", "0") and res.isdigit():
                return chr(int(res))
        return ""

    async def collect(self, inst: dict) -> tuple[str, bool]:
        c = inst["collect"]
        first = await self.play(inst["say"], c.get("barge_in", True))
        if first and (c["max"] == 1 or first == c.get("terminator")):
            return ("" if first == c.get("terminator") else first), False
        _, res, rest = await self.cmd(f"GET DATA silence/1 {int(c['timeout_seconds'] * 1000)} {c['max'] - len(first)}")
        digits = first + (res if res.isdigit() or re.fullmatch(r"[0-9*#]+", res or "") else "")
        return digits, ("timeout" in rest and not digits)


AGI_TENANT: ContextVar[str | None] = ContextVar("cc_agi_tenant", default=None)
TENANT_RE = re.compile(r"^[a-z][a-z0-9-]{1,38}[a-z0-9]$")


def _run(fn, *a, **kw):
    """Run one engine call in its own DB session (engine is synchronous), scoped to the call's tenant (CC_TENANT on the
    channel: set on staff phones and by the number the caller dialled; the default tenant otherwise)."""
    from .models import TENANT
    dbm.engine()
    with dbm._Session() as db:
        t = AGI_TENANT.get()
        dbm.scope(db, t if t and TENANT_RE.match(t) else TENANT)
        out = fn(db, *a, **kw)
        db.commit()
        return out


def _start(db, call_id, caller):
    s, inst = ivr.start(db, call_id, caller)
    return s.id, inst


def _step(db, sid, digits, timeout, agents_free):
    return ivr.step(db, db.get(IvrSession, sid), digits=digits, timeout=timeout, agents_free=agents_free)


def _ai_session(db, sid):
    """Prepare the AI voice agent for this call; the dialplan passes the id to AudioSocket if the call goes to the AI."""
    from .voice_agent import create
    s = db.get(IvrSession, sid)
    v = create(db, s.language, customer_id=s.customer_id, intent=s.intent, ivr_session_id=s.id, call_id=s.call_external_id)
    st = dict(v.state)
    st["verified"] = bool(s.data.get("verified"))  # the caller may already have confirmed their birth date in the IVR
    v.state = st
    return v.id


def _ai_after(db, vid):
    from .models import VoiceSession
    v = db.get(VoiceSession, vid) if vid else None
    if not v or v.status == "handover" or v.outcome in (None, "not_available"):
        out = {"AI_ROUTE": "human", "AI_QUEUE": (v.queue if v and v.queue else "CS-English"), "AI_PRIORITY": (v.priority if v else 5)}
        if not v or v.outcome in (None, "not_available"):
            out["CC_AI_USED"] = ""        # 8.6.3: the AI couldn't take the call, so reports count it as handled by a person
        return out
    return {"AI_ROUTE": "end", "AI_QUEUE": "", "AI_PRIORITY": 0}


def _call_end(db, facts):
    from .phone import call_ended
    from .telephony import ingest_pbx_hangup
    if facts.get("direction") == "out" and facts.get("uniqueid"):
        from .dialing_policy import ended
        try:
            talk = int(float(facts.get("talk") or facts.get("answered") or 0))
        except ValueError:
            talk = 0
        oc = ended(db, facts["uniqueid"], talk, facts.get("peer", ""))     # the call's cost, against the budgets
        if oc and oc.number:
            facts = {**facts, "caller": oc.number}       # 8.6.3: the number called, so the call can be found later
    from .models import LiveCall
    lc = db.get(LiveCall, (facts.get("uniqueid") or "")[:80])
    if lc and lc.caller and not facts.get("caller"):
        facts = {**facts, "caller": lc.caller}
    ingest_pbx_hangup(db, facts)
    if facts.get("direction") != "out":
        from . import callbacks
        try:
            callbacks.from_hangup(db, facts)       # 8.5: nobody who gave up waiting is forgotten
        except Exception:  # noqa: BLE001
            log.exception("call-back from hang-up")
    call_ended(db, facts.get("uniqueid", ""))
    if facts.get("via") == "whatsapp":
        from .channels import call_logged
        call_logged(db, facts)                 # the call appears in the customer's WhatsApp conversation in the Inbox


def _call_event(db, facts):
    if facts.get("event") == "keep_place":
        from . import callbacks
        callbacks.keep_place(db, facts)
        return
    if facts.get("event") == "missed":
        from .mailer import missed_call
        missed_call(db, facts)
        return
    from .phone import call_event
    lc = call_event(db, facts)
    if lc is not None and facts.get("event") == "queued":
        from . import callbacks
        try:
            callbacks.queue_notice(db, lc)          # 8.5: place in line and expected wait by text message
        except Exception:  # noqa: BLE001
            log.exception("queue notice")


def _abandon(db, sid):
    s = db.get(IvrSession, sid)
    if s:
        ivr.end_abandoned(db, s)


async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    agi = Agi(reader, writer)
    sid = None
    try:
        await agi.read_env()
        _, _, rest = await agi.cmd("GET VARIABLE CC_TENANT")
        m = re.search(r"\((.*)\)", rest)
        AGI_TENANT.set(m.group(1) if m else None)
        if agi.env.get("agi_network_script", "").strip("/").startswith("fastpay-outbound"):
            # Every outside call: the platform decides (rules, limits, budgets, carriers). Missing answer = no call.
            args = dict(agi.env.get(f"agi_arg_{i}", "").partition("=")[::2] for i in (1, 2))
            num = re.sub(r"[^0-9+*#]", "", args.get("number", ""))[:24]
            ext = re.sub(r"[^A-Za-z0-9_-]", "", args.get("ext", ""))[:40]
            _, _, rest = await agi.cmd("GET VARIABLE CHANNEL")
            m = re.search(r"\((.*)\)", rest)
            from .dialing_policy import decide
            out = await asyncio.to_thread(_run, decide, ext, num, agi.env.get("agi_uniqueid", ""), m.group(1) if m else "")
            for k, v in out.items():
                await agi.cmd(f'SET VARIABLE {k} "{str(v).replace(chr(34), "").replace(chr(10), " ")}"')
            return
        if agi.env.get("agi_network_script", "").strip("/").endswith("fastpay-ai-after"):
            # After the AI voice agent: tell the dialplan whether a person should take the call.
            _, _, rest = await agi.cmd("GET VARIABLE IVR_AI_UUID")
            m = re.search(r"\((.*)\)", rest)
            for k, v in (await asyncio.to_thread(_run, _ai_after, m.group(1) if m else None)).items():
                await agi.cmd(f'SET VARIABLE {k} "{str(v).replace(chr(34), "")}"')
            return
        script = agi.env.get("agi_network_script", "").strip("/")
        if script.startswith("fastpay-call-event"):
            # Live call events for the supervisors' board and the agent's screen pop. Facts arrive as AGI arguments
            # (key=value) or, from Queue()'s AGI option, as a query string; the answering phone is read from the channel.
            facts = {}
            _, _, qs = script.partition("?")
            for part in [p for p in qs.split("&") if p] + [agi.env[k] for k in sorted(agi.env) if k.startswith("agi_arg_")]:
                k, _, v = part.partition("=")
                facts[k.strip()] = v.strip()
            facts.setdefault("uniqueid", agi.env.get("agi_uniqueid", ""))
            if facts.get("event") == "answered" and not facts.get("member"):
                _, _, rest = await agi.cmd("GET VARIABLE MEMBERINTERFACE")
                m = re.search(r"\((.*)\)", rest)
                facts["member"] = m.group(1) if m else ""
            await asyncio.to_thread(_run, _call_event, facts)
            return
        if agi.env.get("agi_network_script", "").strip("/").endswith("fastpay-wa-dial"):
            # An agent's WhatsApp call from the Inbox: turn the one-use code into the customer's number (or nothing).
            args = dict(agi.env.get(f"agi_arg_{i}", "").partition("=")[::2] for i in (1, 2))
            from .channels import dial_lookup
            to = await asyncio.to_thread(_run, dial_lookup, re.sub(r"\D", "", args.get("code", "")), re.sub(r"\D", "", args.get("ext", "")))
            await agi.cmd(f'SET VARIABLE CC_WA_TO "{to if re.fullmatch(r"[+][0-9]{8,15}", to or "") else ""}"')
            return
        if agi.env.get("agi_network_script", "").strip("/").endswith("fastpay-call-end"):
            # Hang-up report from the [cc-report] hangup handler: facts arrive as AGI arguments (key=value).
            facts = {}
            for i in range(1, 40):
                a = agi.env.get(f"agi_arg_{i}")
                if a is None:
                    break
                k, _, v = a.partition("=")
                facts[k.strip()] = v.strip()
            facts.setdefault("uniqueid", agi.env.get("agi_uniqueid", ""))
            await asyncio.to_thread(_run, _call_end, facts)
            return
        call_id, caller = agi.env.get("agi_uniqueid"), agi.env.get("agi_callerid")
        sid, inst = await asyncio.to_thread(_run, _start, call_id, caller)
        await agi.cmd("ANSWER")
        for _ in range(60):
            if inst["action"] == "collect":
                digits, timed_out = await agi.collect(inst)
                free = None
                if inst["node"] in ("main", "after_status", "after_info"):  # before a possible transfer, ask Asterisk how many agents are free
                    q = f"CS-{inst['language'].split()[0]}"
                    _, res, rest = await agi.cmd(f"GET FULL VARIABLE ${{QUEUE_MEMBER({q},free)}}")
                    m = re.search(r"\((\d+)\)", rest)
                    free = int(m.group(1)) if m else 0
                inst = await asyncio.to_thread(_run, _step, sid, digits, timed_out, free)
            elif inst["action"] == "transfer":
                await agi.play(inst["say"], False)
                t = inst["transfer"]
                for k, v in (("IVR_ROUTE", t["route"]), ("IVR_QUEUE", t["queue"]), ("IVR_INTENT", t["intent"]), ("IVR_LANG", inst["language"]),
                             ("IVR_LANG_CODE", inst.get("language_code", "en")), ("IVR_PRIORITY", t.get("priority", 1)), ("IVR_SESSION", sid),
                             ("IVR_CUSTOMER", t.get("customer_id") or ""), ("IVR_RING", t.get("ring_seconds", 15)), ("IVR_WAIT", t.get("queue_wait_seconds", 30))):
                    await agi.cmd(f'SET VARIABLE {k} "{str(v).replace(chr(34), "")}"')
                # Any routed call may reach the AI voice agent: directly, or when no person answers in time.
                vid = await asyncio.to_thread(_run, _ai_session, sid)
                await agi.cmd(f'SET VARIABLE IVR_AI_UUID "{vid}"')
                break
            else:  # hangup
                await agi.play(inst["say"], False)
                await agi.cmd("HANGUP")
                break
    except (Hangup, ConnectionError, asyncio.IncompleteReadError):
        if sid:
            await asyncio.to_thread(_run, _abandon, sid)
    except Exception:
        log.exception("IVR error")
        try:  # never strand a caller: send them to people
            for k, v in (("IVR_ROUTE", "human"), ("IVR_QUEUE", "CS-English"), ("IVR_INTENT", "Agent request")):
                await agi.cmd(f'SET VARIABLE {k} "{v}"')
        except Exception:
            pass
    finally:
        writer.close()


async def serve(host: str = "0.0.0.0", port: int | None = None):
    port = port or int(os.environ.get("CC_AGI_PORT", "4573"))
    server = await asyncio.start_server(handle, host, port)
    log.info("FastAGI IVR listening on %s:%s", host, port)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    asyncio.run(serve())
