"""FastCC PBX settings and the Asterisk configuration generated from them.

Everything people change on the Phone system page lives in settings key "pbx" and in each user's phone_settings.
GET /api/telephony/pbx-config turns it into Asterisk files; FastCC fetches them every minute
(install-asterisk.sh --sync), checks them, writes them and reloads. Phone passwords and voicemail PINs are never
in these files: they carry placeholders that the PBX fills in from PHONE_SECRET.
Do-not-disturb and forwarding also take effect at once through ARI (global variables), without waiting for the sync.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import logging
import re
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import settings_store
from .models import User
from . import secrets_service as _sv

log = logging.getLogger("cc_pbx")

DEST_TYPES = ("ivr", "queue", "ring_group", "extension", "voicemail", "external", "message")
STRATEGIES = {"ringall": "Ring everyone at once", "hunt": "One after another", "memoryhunt": "One after another, adding each"}
QUEUE_STRATEGIES = {"ringall": "Ring all", "rrordered": "Round robin", "fewestcalls": "Least amount of calls", "random": "Random",
                    "rrmemory": "Round robin with memory", "leastrecent": "Longest idle first", "linear": "In the order listed"}
# 8.4.8: every queue option. Older saved queues get these defaults (queue_defaults).
QUEUE_DEFAULTS = {"join_announcement": "", "ring_instead": False, "music": "default", "periodic_announce": "queue-periodic-announce",
                  "announce_frequency": 60, "max_callers": 0, "weight": 0, "vip": True, "failover_enabled": False, "empty_failover": False,
                  "cid_prefix": "", "record": False, "service_level_seconds": 30, "agent_announce": ""}
MOH_CLASSES = {"default": "Default hold music", "fastpay": "FastCC calm (generated)"}
SOUND_RE = re.compile(r"^[a-z0-9_-]+(/[a-z0-9_-]+){0,3}$")
PAUSE_REASONS = ["Lunch", "Break", "Paperwork", "Training", "Meeting", "Coaching", "Technical problem"]
MESSAGES = {"ss-noservice": "Service not available", "fastpay/en/after_hours": "FastPay after-hours message (recording)",
            "vm-nobodyavail": "Nobody is available", "tt-allbusy": "All lines are busy"}
PERSONAL = {"dnd": False, "forward_always": "", "forward_busy": "", "forward_noanswer": "", "ring_seconds": 20,
            "follow_me": [], "follow_me_after": 10, "voicemail": True, "voicemail_email": "", "missed_call_email": False}
EXT_RE = re.compile(r"^1\d{3}$")
SHORT_RE = re.compile(r"^[2-6]\d{3}$")       # ring groups and queue numbers: 2000-6999
LANG_QUEUE = {"English": "CS-English", "Amharic": "CS-Amharic", "Afaan Oromo": "CS-Afaan", "Tigrinya": "CS-Tigrinya", "Arabic": "CS-Arabic", "French": "CS-French"}


def cfg(db: Session) -> dict:
    return settings_store.get(db, "pbx")


def departments(db: Session) -> list[dict]:
    """Team lines (queues with a number) and ring groups, for the dial pad's directory."""
    c = cfg(db)
    return [{"ext": q["number"], "name": q.get("label") or q["name"], "queue": q["name"]} for q in c["queues"] if q.get("number")] + \
           [{"ext": g["number"], "name": g["name"], "ring_group": True} for g in c["ring_groups"]]


def personal(user: User) -> dict:
    """Phone settings only (phone_settings also keeps the person's interface language, ui_language, since 8.4.7)."""
    return {**PERSONAL, **{k: v for k, v in (user.phone_settings or {}).items() if k in PERSONAL}}


def secret() -> str:
    return _sv.secret("pbx/phone-secret", "pbx")


def voicemail_pin(ext: str) -> str:
    """6 digits, derived like the phone password; the PBX computes the same (install-asterisk.sh)."""
    mac = hmac.new(secret().encode(), f"fastpay-vm:{ext}".encode(), hashlib.sha256).hexdigest()
    return str(int(mac[:12], 16) % 900000 + 100000)


def slug(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")[:30]


# ------------------------------------------------------------------ validation
class Invalid(ValueError):
    pass


def _external(db: Session, raw: str) -> str:
    from .telephony import normalise_number
    try:
        return normalise_number(raw, settings_store.get(db, "telephony"))
    except ValueError as e:
        raise Invalid(f"{raw}: {e}")


def extensions(db: Session) -> dict[str, User]:
    from .phone import extension, has_phone
    return {extension(db, u): u for u in db.scalars(select(User).where(User.active.is_(True))) if has_phone(u)}


def target_ok(db: Session, t: str, allow_external=True) -> str:
    """A forwarding / follow-me / member target: a staff extension or (if allowed) a US/Canada number. Returns it normalised."""
    t = (t or "").strip()
    if EXT_RE.match(t):
        if t not in extensions(db):
            raise Invalid(f"Extension {t} doesn't exist (or has no phone).")
        return t
    if not allow_external:
        raise Invalid(f"{t}: only extensions are allowed here.")
    return _external(db, t)


def check_personal(db: Session, ext: str, v: dict) -> dict:
    out = {**PERSONAL}
    for k in v:
        if k not in PERSONAL:
            raise Invalid(f"Unknown setting {k}")
    out.update({k: v[k] for k in v})
    out["dnd"] = bool(out["dnd"])
    out["voicemail"] = bool(out["voicemail"])
    out["missed_call_email"] = bool(out.get("missed_call_email"))
    for k in ("forward_always", "forward_busy", "forward_noanswer"):
        out[k] = target_ok(db, out[k]) if out[k] else ""
        if out[k] == ext:
            raise Invalid("A phone can't forward to itself.")
    out["follow_me"] = [_external(db, x) if not EXT_RE.match(str(x).strip()) else target_ok(db, x) for x in (out["follow_me"] or []) if str(x).strip()][:3]
    for k, lo, hi in (("ring_seconds", 5, 120), ("follow_me_after", 0, 60)):
        if not isinstance(out[k], int) or not lo <= out[k] <= hi:
            raise Invalid(f"{k} must be {lo}-{hi} seconds")
    e = (out["voicemail_email"] or "").strip()
    if e and not re.match(r"^[^@\s,|]+@[^@\s,|]+\.[a-z]{2,}$", e, re.I):
        raise Invalid("voicemail_email isn't an email address")
    out["voicemail_email"] = e
    return out


def check_dest(db: Session, d: dict, c: dict) -> dict:
    if not isinstance(d, dict) or d.get("type") not in DEST_TYPES:
        raise Invalid("destination type must be one of: " + ", ".join(DEST_TYPES))
    t, target = d["type"], str(d.get("target") or "").strip()
    if t == "ivr":
        return {"type": "ivr"}
    if t == "queue" and target not in {q["name"] for q in c["queues"]}:
        raise Invalid(f"No queue called {target}")
    if t == "ring_group" and target not in {g["number"] for g in c["ring_groups"]}:
        raise Invalid(f"No ring group {target}")
    if t == "extension" and target not in extensions(db):
        raise Invalid(f"Extension {target} doesn't exist")
    if t == "voicemail" and not (target == "9000" or target in extensions(db) or target in {g["number"] for g in c["ring_groups"]}):
        raise Invalid(f"No voicemail box {target} (9000 = customers' call-backs, or a staff extension or ring group)")
    if t == "external":
        target = _external(db, target)
    if t == "message" and target not in MESSAGES:
        raise Invalid("message must be one of: " + ", ".join(MESSAGES))
    return {"type": t, "target": target}


def _number_owner(db: Session, number: str) -> str | None:
    """Another tenant on this phone server that already has this number (8.6.3). None when it's free."""
    from . import db as dbm
    from .models import Setting
    me = dbm.tenant_of(db)
    if not me:
        return None
    with dbm.system_session() as sdb:
        for row in sdb.scalars(select(Setting).where(Setting.key == "pbx", Setting.tenant_id != me)):
            if any(dialing_did_safe(x.get("number")) == number for x in (row.value or {}).get("numbers") or []):
                return row.tenant_id
    return None


def dialing_did_safe(n):
    from . import dialing
    try:
        return dialing.did(n)
    except (ValueError, TypeError):
        return n


def check(db: Session, c: dict) -> dict:
    """Validate the whole PBX configuration; raises Invalid with a reason a person can act on."""
    exts = extensions(db)
    used: dict[str, str] = {e: "a staff extension" for e in exts}
    qnames = set()
    for q in c["queues"]:
        if not re.match(r"^[A-Za-z][A-Za-z0-9-]{1,29}$", q["name"]):
            raise Invalid(f"Queue name {q['name']}: letters, digits and - only")
        if q["name"] in qnames:
            raise Invalid(f"Two queues called {q['name']}")
        qnames.add(q["name"])
        if q.get("strategy") not in QUEUE_STRATEGIES:
            raise Invalid(f"{q['name']}: strategy must be one of " + ", ".join(QUEUE_STRATEGIES))
        for k, lo, hi in (("ring_seconds", 5, 120), ("wrapup_seconds", 0, 300), ("max_wait_seconds", 30, 3600), ("periodic_seconds", 0, 600)):
            if not isinstance(q.get(k), int) or not lo <= q[k] <= hi:
                raise Invalid(f"{q['name']}: {k} must be {lo}-{hi}")
        queue_defaults(q)
        for k, lo, hi in (("announce_frequency", 0, 600), ("max_callers", 0, 500), ("weight", 0, 10), ("service_level_seconds", 5, 600)):
            if not isinstance(q.get(k), int) or not lo <= q[k] <= hi:
                raise Invalid(f"{q['name']}: {k} must be {lo}-{hi}")
        for k in ("join_announcement", "periodic_announce", "agent_announce"):
            q[k] = str(q.get(k) or "").strip()
            if q[k] and (not SOUND_RE.match(q[k]) or ".." in q[k]):
                raise Invalid(f"{q['name']}: {k} must be a sound name such as fastpay/en/please_hold")
        if q["music"] not in MOH_CLASSES:
            raise Invalid(f"{q['name']}: hold music must be one of " + ", ".join(MOH_CLASSES))
        q["cid_prefix"] = re.sub(r"[^A-Za-z0-9 :#/-]", "", str(q.get("cid_prefix") or ""))[:12]
        for k in ("ring_instead", "vip", "failover_enabled", "empty_failover", "record"):
            q[k] = bool(q.get(k))
        if q.get("number"):
            if not SHORT_RE.match(q["number"]) or q["number"] in used:
                raise Invalid(f"{q['name']}: number {q['number']} must be 2000-6999 and not used elsewhere")
            used[q["number"]] = f"queue {q['name']}"
        q["timeout_destination"] = check_dest(db, q.get("timeout_destination") or {"type": "voicemail", "target": "9000"}, c)
    for g in c["ring_groups"]:
        if not SHORT_RE.match(g.get("number", "")) or g["number"] in used:
            raise Invalid(f"Ring group number {g.get('number')} must be 2000-6999 and not used elsewhere ({used.get(g.get('number'), '')})")
        used[g["number"]] = f"ring group {g.get('name')}"
        if not (g.get("name") or "").strip():
            raise Invalid(f"Ring group {g['number']} needs a name")
        if g.get("strategy") not in STRATEGIES:
            raise Invalid(f"Ring group {g['number']}: strategy must be one of " + ", ".join(STRATEGIES))
        if not isinstance(g.get("ring_seconds"), int) or not 5 <= g["ring_seconds"] <= 120:
            raise Invalid(f"Ring group {g['number']}: ring_seconds must be 5-120")
        g["members"] = [target_ok(db, m) for m in g.get("members") or []]
        if not g["members"]:
            raise Invalid(f"Ring group {g['number']} has nobody in it")
        g["overflow"] = check_dest(db, g.get("overflow") or {"type": "voicemail", "target": g["number"]}, c)
    for k, members in (c.get("queue_members") or {}).items():
        if k not in qnames:
            raise Invalid(f"queue_members: no queue {k}")
        for e, p in members.items():
            if e not in exts:
                raise Invalid(f"queue_members {k}: extension {e} doesn't exist")
            if p != "off" and not (isinstance(p, int) and 0 <= p <= 9):
                raise Invalid(f"queue_members {k} {e}: skill level must be 0 (first) to 9, or off")
    nums = set()
    from . import dialing
    for n in c["numbers"]:
        try:
            n["number"] = dialing.did(n["number"])
        except ValueError as e:
            raise Invalid(str(e))
        n["service"] = re.sub(r"[^A-Za-z0-9 &/().,'-]", "", str(n.get("service") or ""))[:40]
        n["language"] = n.get("language") if n.get("language") in LANG_QUEUE else ""
        co = dialing.country_of(n["number"])
        n["country"] = co[0] if co else ""
        if n["number"] in nums:
            raise Invalid(f"Number {n['number']} is listed twice")
        nums.add(n["number"])
        other = _number_owner(db, n["number"])
        if other:
            raise Invalid(f"Number {n['number']} already belongs to another organisation on this phone server ({other}). "
                          "One number can ring in one place only: remove it there first, or check the number with your carrier.")
        n["open"], n["closed"] = check_dest(db, n.get("open") or {"type": "ivr"}, c), check_dest(db, n.get("closed") or {"type": "ivr"}, c)
    def _bl(x):
        try:
            return dialing.did(x)
        except ValueError as e:
            raise Invalid(f"Blocklist: {e}")
    vips = []
    for v in c.get("vip") or []:
        try:
            num = dialing.did(str(v.get("number", "")))
        except ValueError as e:
            raise Invalid(f"VIP customers: {e}")
        if num not in {x["number"] for x in vips}:
            vips.append({"number": num, "name": re.sub(r"[^\w .,&'-]", "", str(v.get("name") or ""))[:60]})
    c["vip"] = vips
    c["blocklist"] = [{"number": _bl(b["number"]) if b["number"].startswith("+") or b["number"].isdigit() else b["number"], "note": str(b.get("note", ""))[:80]}
                      for b in c["blocklist"]]
    codes = set()
    for s in c["speed_dials"]:
        if not re.match(r"^\*0\d{2}$", s.get("code", "")) or s["code"] in codes:
            raise Invalid(f"Speed dial code {s.get('code')} must be *000-*099 and used once")
        codes.add(s["code"])
        s["number"] = target_ok(db, s["number"])
        s["name"] = str(s.get("name") or "")[:40]
    f = c["features"]
    for k in ("pickup_code", "intercom_prefix", "voicemail_code", "park_prefix"):
        if not re.match(r"^\*\d{1,3}$", str(f.get(k, ""))):
            raise Invalid(f"{k} must be * and 1-3 digits")
    if not isinstance(f.get("park_slots"), int) or not 1 <= f["park_slots"] <= 50:
        raise Invalid("park_slots must be 1-50")
    for pg in f.get("paging_groups") or []:
        if not re.match(r"^\*\d{2,3}$", pg.get("code", "")):
            raise Invalid("Paging group code must be * and 2-3 digits")
        pg["members"] = [target_ok(db, m, allow_external=False) for m in pg.get("members") or []]
    return c


# ------------------------------------------------------------------ queues and their members (ACD with skills)
def queue_members(db: Session, c: dict) -> dict[str, dict[str, int]]:
    """Who answers each queue, and in which order (skill level 0 first). From languages and roles, then the explicit changes."""
    from .phone import extension
    out: dict[str, dict[str, int]] = {q["name"]: {} for q in c["queues"]}
    for u in db.scalars(select(User).where(User.active.is_(True))):
        ext = extension(db, u)
        if u.role == "agent":
            for i, lang in enumerate([x.strip() for x in (u.languages or "English").split(",") if x.strip()]):
                if LANG_QUEUE.get(lang) in out:
                    out[LANG_QUEUE[lang]][ext] = min(i, 9)
        elif u.role == "supervisor" and "SUPERVISORS" in out:
            out["SUPERVISORS"][ext] = 0
        elif u.role == "compliance" and "COMPLIANCE" in out:
            out["COMPLIANCE"][ext] = 0
    valid = extensions(db)
    for q, members in (c.get("queue_members") or {}).items():
        for e, p in members.items():
            if q in out and e in valid:
                if p == "off":
                    out[q].pop(e, None)
                else:
                    out[q][e] = p
    for q in out:
        out[q] = {e: p for e, p in out[q].items() if e in valid}
    return out


# ------------------------------------------------------------------ calendar -> Asterisk time conditions
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]


from .sla import zone_name as sla_zone  # noqa: E402


def _hours_lines(cal: dict, tz: str = "UTC") -> list[str]:
    """CC_OPEN for the working calendar in its zone. A shift that ends at or before it starts runs past midnight: the part after
    midnight belongs to the day it started (that day's holiday closes it, the next day's doesn't)."""
    def minus1(hm):
        h, m = map(int, hm.split(":"))
        t = (h * 60 + m - 1) % (24 * 60)
        return f"{t // 60:02d}:{t % 60:02d}"
    start, end = cal.get("start", "08:00"), cal.get("end", "17:00")
    overnight = tuple(map(int, end.split(":"))) <= tuple(map(int, start.split(":")))
    lines = ["exten => s,1,Set(CC_OPEN=0)"]
    for h in cal.get("holidays") or []:
        try:
            d = date.fromisoformat(h)
        except ValueError:
            continue
        if overnight:
            n = d + timedelta(days=1)
            lines.append(f" same => n,GotoIfTime({start}-23:59,*,{d.day},{MONTHS[d.month - 1]},{tz}?closed)       ; holiday {h}")
            if end != "00:00":
                lines.append(f" same => n,GotoIfTime(00:00-{minus1(end)},*,{n.day},{MONTHS[n.month - 1]},{tz}?closed)       ; holiday {h} (night shift)")
        else:
            lines.append(f" same => n,GotoIfTime(*,*,{d.day},{MONTHS[d.month - 1]},{tz}?closed)       ; holiday {h}")
    days = cal.get("workdays", [1, 1, 1, 1, 1, 0, 0])
    for i, on in enumerate(days):
        if not on:
            continue
        if overnight:
            lines.append(f" same => n,GotoIfTime({start}-23:59,{DAYS[i]},*,*,{tz}?open)")
            if end != "00:00":
                lines.append(f" same => n,GotoIfTime(00:00-{minus1(end)},{DAYS[(i + 1) % 7]},*,*,{tz}?open)   ; {DAYS[i]} night shift")
        else:
            lines.append(f" same => n,GotoIfTime({start}-{minus1(end)},{DAYS[i]},*,*,{tz}?open)")
    lines += [" same => n(closed),Set(CC_OPEN=0)", " same => n,Return()", " same => n(open),Set(CC_OPEN=1)", " same => n,Return()"]
    return lines


# ------------------------------------------------------------------ generator
# ---- tenants on one phone system (8.4.7). The default tenant keeps the original names; every other tenant's contexts,
# queues, mailboxes, pickup groups and parking lot carry its id, so nothing of one tenant can be reached from another.
from contextvars import ContextVar  # noqa: E402

_NS: ContextVar[dict] = ContextVar("cc_pbx_ns", default={"t": "fastpay", "sfx": "", "q": "", "vm": "fastpay", "grp": "", "k": 0})


def ns() -> dict:
    return _NS.get()


def ns_for(tenant: str, k: int) -> dict:
    from .models import TENANT
    if tenant == TENANT:
        return {"t": tenant, "sfx": "", "q": "", "vm": "fastpay", "grp": "", "k": 0}
    return {"t": tenant, "sfx": f"-{tenant}", "q": f"{tenant}--", "vm": f"t-{tenant}", "grp": f"{tenant}-", "k": k}


def sound_choices() -> dict[str, str]:
    """Sounds an administrator can pick for queue announcements: the system prompts (our own wording, generated on the phone
    server, or your studio recordings with the same name) and the IVR's recorded messages."""
    import json
    from pathlib import Path
    out = {}
    try:
        p = json.loads((Path(__file__).resolve().parents[2] / "infra" / "asterisk" / "prompts" / "system_en.json").read_text())["prompts"]
        for k, t in p.items():
            if k.startswith(("cc-queue", "cc-agent", "queue-")) or k in ("vm-nobodyavail", "tt-allbusy", "pls-hold-while-try", "please-try-again"):
                out[k] = t[:70] + ("…" if len(t) > 70 else "")
    except (OSError, ValueError, KeyError):
        pass
    return out | {k: v for k, v in MESSAGES.items() if "/" in k}


def queue_defaults(q: dict) -> dict:
    for k, v in QUEUE_DEFAULTS.items():
        q.setdefault(k, v)
    if q.get("strategy") == "roundrobin":
        q["strategy"] = "rrordered"
    return q


def queue_conf(q: dict, qn: str, keep_place: bool = False) -> list[str]:
    """queues.conf lines for one queue (8.4.8: every option on the Phone system page; 8.5: press 1 to keep your place)."""
    q = queue_defaults(dict(q))
    out = [f"[{qn}](queue-template)", f"strategy = {q['strategy']}", f"timeout = {q['ring_seconds']}", f"wrapuptime = {q['wrapup_seconds']}",
           f"announce-position = {'yes' if q.get('announce_position', True) else 'no'}",
           f"announce-holdtime = {'once' if q.get('announce_holdtime', True) else 'no'}",
           f"announce-frequency = {q['announce_frequency']}",
           f"periodic-announce-frequency = {q['periodic_seconds']}", f"musicclass = {q.get('music') or 'default'}",
           f"maxlen = {q['max_callers']}", f"weight = {q['weight']}", f"servicelevel = {q['service_level_seconds']}"]
    if keep_place:      # 8.5: a waiting caller presses 1 to be called back without losing their turn ([cc-qexit])
        out.append("context = cc-qexit")
    ann = [x for x in (q["periodic_announce"], "cc-queue-callback" if keep_place else "") if x]
    if ann:
        out.append(f"periodic-announce = {','.join(ann)}")
    if q["agent_announce"]:
        out.append(f"announce = {q['agent_announce']}")
    if q["empty_failover"]:                 # nobody can answer: don't wait, go to the failover destination at once
        out += ["joinempty = paused,unavailable,invalid,unknown", "leavewhenempty = paused,unavailable,invalid,unknown"]
    return out


def qopts_lines(q: dict, qn: str, sfx: str) -> list[str]:
    """[cc-qopts] entry: what happens as a caller joins this queue, whichever way they came (IVR, number, transfer)."""
    q = queue_defaults(dict(q))
    out = [f"exten => {qn},1,Set(CC_QOPT=tc{'r' if q['ring_instead'] else ''})"]
    if q["cid_prefix"]:
        out.append(f' same => n,ExecIf($["${{CC_QPFX}}" = ""]?Set(CALLERID(name)={q["cid_prefix"]} ${{CALLERID(name)}}))')
        out.append(" same => n,Set(CC_QPFX=1)")
    if q["vip"]:
        out.append(f" same => n,ExecIf(${{DIALPLAN_EXISTS(cc-vip{sfx},${{CALLERID(num)}},1)}}?Set(QUEUE_PRIO=${{IF($[0${{QUEUE_PRIO}} < 5]?5:${{QUEUE_PRIO}})}}))")
    if q["record"]:
        out.append(' same => n,GosubIf($["${CC_REC}" = ""]?cc-record,s,1)')
    if q["failover_enabled"]:
        out += [f" same => n,Set(CC_QWAIT={q['max_wait_seconds']})", " same => n,Set(CC_QFAIL=1)"]
    if q["join_announcement"]:
        out += [" same => n,Answer()", f" same => n,Playback({q['join_announcement']})"]
    return out + [" same => n,Return()"]


def qname(name: str, tenant: str | None = None) -> str:
    """The queue's name inside Asterisk (other tenants' queues are prefixed with the tenant id)."""
    from .models import TENANT
    if tenant is None:
        return ns()["q"] + name
    return name if tenant == TENANT else f"{tenant}--{name}"


def _dial_target(t: str) -> str:
    return f"PJSIP/{t}" if EXT_RE.match(t) else f"Local/{t}@cc-external"


def _dest(d: dict, c: dict) -> list[str]:
    t, x = d["type"], d.get("target", "")
    return {
        "ivr": ["Goto(cc-ivr,s,1)"],
        "queue": [f"Goto(cc-queue-in,{qname(x)},1)"],
        "ring_group": [f"Goto(cc-staff{ns()['sfx']},{x},1)"],
        "extension": [f"Gosub(cc-dial-ext,s,1({x}))", "Hangup()"],
        "voicemail": [f"VoiceMail({x}@{ns()['vm']},u)", "Hangup()"],
        "external": [f"Dial(Local/{x}@cc-external,60,tT)", "Hangup()"],
        "message": ["Answer()", f"Playback({x})", "Hangup()"],
    }[t]


def generate(db: Session) -> dict[str, str]:
    """The whole phone-system configuration for every active tenant (see bundle)."""
    from . import db as dbm
    from . import tenants
    keep = db.info.get("tenant")
    try:
        ids = tenants.active_ids(db) or ["fastpay"]
        parts = []
        for k, t in enumerate(ids):
            dbm.scope(db, t)
            tok = _NS.set(ns_for(t, k))
            try:
                parts.append(_tenant_files(db))
            finally:
                _NS.reset(tok)
        dbm.scope(db, dbm.ALL)
        return _merge(db, parts)
    finally:
        db.info["tenant"] = keep


def _tenant_files(db: Session) -> dict[str, list[str]]:
    from .phone import extension, has_phone
    N = ns()
    sfx = N["sfx"]
    c = cfg(db)
    tel = settings_store.get(db, "telephony")
    from .regional import tz_name
    cal = settings_store.get(db, "sla")["calendar"]
    from . import extmgr
    users, xrec = [], {}
    for u in db.scalars(select(User).where(User.active.is_(True)).order_by(User.id)):
        if not has_phone(u):
            continue
        e = extmgr.for_user(db, u, create=False)          # 8.10: the extension's own switches and limits
        if not extmgr.active(e):
            continue
        s, lim, params = extmgr.effective(e)
        kind = "browser_phone" if (u.phone_type or "browser") == "browser" else "desk_phone"
        if not (s["voice_internal"] and s[kind]):
            continue
        users.append(u)
        xrec[u.id] = (e, s, lim, params)
    head = "; Generated by the FastPay platform (Phone system page). Do not edit: changes are overwritten within a minute.\n"
    from . import emergency
    emc = emergency.cfg(db)
    em_on = bool(emc.get("enabled") and emc.get("locations"))
    em_loc = {}
    if em_on:
        for u in users:
            loc = emergency.location_of(emc, u.username)
            if loc:
                em_loc[u.username] = f"{N['k']}_{loc['id'].replace('-', '_')}"

    # --- staff phones (passwords and PINs are placeholders the PBX fills in)
    pj = [head]
    for u in users:
        ext = extension(db, u)
        browser = (u.phone_type or "browser") == "browser"
        lead = u.role in ("supervisor", "manager")
        tpl = ("browser-supervisor-template" if lead else "browser-template") if browser else ("supervisor-template" if lead else "agent-template")
        name = re.sub(r"[^A-Za-z0-9 .'-]", "", u.full_name)[:40] or u.username
        team = N["grp"] + (slug(u.team) or "staff")
        loc = em_loc.get(u.username)
        e, s, lim, params = xrec[u.id]
        pj += [f"[{ext}]({tpl})", f"auth = {ext}", f"aors = {ext}", f'callerid = "{name}" <{ext}>', f"mailboxes = {ext}@{N['vm']}",
               f"named_call_group = {team}", f"set_var = __CC_TENANT={N['t']}", f"set_var = __CC_TSFX={sfx}"]
        if s["call_pickup"]:
            pj.append(f"named_pickup_group = {team}")
        if loc:
            pj.append(f"set_var = __CC_LOC={loc}")
        if sfx:
            pj.append(f"context = from-agents{sfx}")
        # 8.10: the extension's switches, limits and extra parameters
        if not s["presence"]:
            pj.append("allow_subscribe = no")
        if not s["recording"]:
            pj.append("set_var = __CC_NOREC=1")
        if not s["intercom"]:
            pj.append("set_var = CC_NOICM=1")
        if s["video"]:
            pj += ["allow = vp8,h264", "max_video_streams = 1"]
        if lim["encryption"] == "optional" and not browser:
            pj.append("media_encryption_optimistic = yes")
        if lim["allowed_networks"] and not browser:
            pj.append("deny = 0.0.0.0/0.0.0.0")
            pj += [f"permit = {n}" for n in lim["allowed_networks"] if ":" not in n]
        pj += [f"{k} = {v}" for k, v in sorted(params.items()) if k in extmgr.PARAMS]
        cv = (e.cred_version or 0) if e else 0
        pj += [f"[{ext}](agent-auth-template)", f"username = {ext}", f"password = @@PW:{ext}{':' + str(cv) if cv else ''}@@", f"[{ext}](agent-aor-template)"]
        if int(lim["max_devices"]) != 1:
            pj.append(f"max_contacts = {int(lim['max_devices'])}")
        pj.append("")

    # --- SIP trunks are shared configuration (bundle); WhatsApp calls are per tenant
    from . import trunks
    from . import channels
    acl_extra = channels.acl_lines(db)
    pj += [_ns_names(x) for x in channels.pjsip_lines(db)]

    # --- per-phone settings as globals (also pushed at once through ARI)
    gl = [head.replace("\n", "") + " Included inside [globals] of extensions.conf."]
    for u in users:
        _, s, _, _ = xrec[u.id]
        p = personal(u)
        if not s["voicemail"]:
            p = {**p, "voicemail": False}
        if not s["call_forwarding"]:
            p = {**p, "forward_always": "", "forward_busy": "", "forward_noanswer": "", "follow_me": []}
        for k, v in globals_for(extension(db, u), p).items():
            gl.append(f"{k}={v}")

    # --- queues with members and skill levels
    members = queue_members(db, c)
    qs = [head] if not sfx else []
    kp = bool(settings_store.get(db, "callbacks").get("enabled", True) and settings_store.get(db, "callbacks").get("keep_place", True))
    for q in c["queues"]:
        qs += queue_conf(q, qname(q["name"]), kp)
        names = {extension(db, u): re.sub(r"[^A-Za-z0-9 .'-]", "", u.full_name)[:40] for u in users}
        for e, p in sorted(members[q["name"]].items(), key=lambda x: (x[1], x[0])):
            qs.append(f"member => PJSIP/{e},{p},{names.get(e, e)},PJSIP/{e}")
        qs.append("")

    # --- dialplan
    dp = [head] if not sfx else []
    dp += [f"[cc-hours{sfx}]", "; Open or closed now (working calendar on the SLA page: days, hours, holidays). Sets CC_OPEN."] + _hours_lines(cal, sla_zone(db)) + [""]
    dp += ["[cc-numbers]", "; Which FastPay phone number goes where, open and closed. Unknown numbers go to the IVR."]
    for i, n in enumerate(c["numbers"]):
        dp += [f"exten => {n['number']},1,NoOp({_safe(n.get('name', ''))})", f" same => n,Set(__CC_SERVICE={_safe(n.get('service') or n.get('name', ''))[:40]})",
               f" same => n,Set(__CC_TENANT={N['t']})", f" same => n,Set(__CC_TSFX={sfx})",
               f" same => n,GotoIf(${{DIALPLAN_EXISTS(cc-blocked{sfx},${{CALLERID(num)}},1)}}?cc-blocked{sfx},${{CALLERID(num)}},1)",
               f" same => n,Gosub(cc-hours{sfx},s,1)"]
        if n.get("language"):
            dp.append(f" same => n,Set(__CC_NUMBER_LANG={n['language'].split()[0]})")
        dp.append(f' same => n,GotoIf($["${{CC_OPEN}}"="1"]?cc-num{sfx}-{i}-open,s,1:cc-num{sfx}-{i}-closed,s,1)')
    if not sfx:
        dp += ["exten => _[+0-9].,1,Goto(cc-ivr,s,1)"]
    dp.append("")
    for i, n in enumerate(c["numbers"]):
        for when in ("open", "closed"):
            lines = _dest(n[when], c)
            dp += [f"[cc-num{sfx}-{i}-{when}]", f"exten => s,1,{lines[0]}"] + [f" same => n,{x}" for x in lines[1:]] + [""]
    dp += ["[cc-qopts]", "; Per-queue options as a caller joins (cc-queued): ring or music, caller ID prefix, VIP priority, recording, failover, announcement."]
    for q in c["queues"]:
        dp += qopts_lines(q, qname(q["name"]), sfx)
    dp += ["", "[cc-qfail]", "; Failover destinations: callers who waited the queue's longest wait (or found nobody to answer) go here."]
    for q in c["queues"]:
        dp += [f"exten => {qname(q['name'])},1,NoOp(Failover from {qname(q['name'])})"] + [f" same => n,{x}" for x in _dest(q["timeout_destination"], c)] + [" same => n,Hangup()"]
    dp += ["", f"[cc-vip{sfx}]", "; VIP customers (Phone system > Blocklist, VIP & speed dials): they move ahead in queues that honour VIPs."]
    for v in c.get("vip") or []:
        dp.append(f"exten => {v['number']},1,NoOp(VIP {re.sub(r'[^A-Za-z0-9 .-]', '', v.get('name', ''))})")
    dp.append("")
    dp += ["[cc-queue-in]", "; Callers sent straight to a queue (not through the IVR). On time-out: the queue's time-out destination."]
    for q in c["queues"]:
        lines = _dest(q["timeout_destination"], c)
        qn = qname(q["name"])
        dp += [f"exten => {qn},1,Set(CC_QSTART=${{EPOCH}})", f" same => n,Set(CC_QUEUE={qn})", " same => n,Gosub(cc-queued,s,1)",
               f" same => n,Queue({qn},${{CC_QOPT}}b(cc-pop^s^1),,,{q['max_wait_seconds']},${{ANSWERED}})",
               ' same => n,GotoIf($["${QUEUESTATUS}"="CONTINUE"]?done)'] + [f" same => n,{x}" for x in lines] + [" same => n(done),Hangup()"]
    dp.append("")
    dp += [f"[cc-staff{sfx}]", "; Staff extensions, ring groups and queue numbers: dialled by staff and used as destinations."]
    for u in users:
        e = extension(db, u)
        dp += [f"exten => {e},1,Gosub(cc-dial-ext,s,1({e}))", " same => n,Hangup()"]
    dp += _shared_lines(db, N)                                  # 8.10: department, reception, conference and virtual numbers
    for q in c["queues"]:
        if q.get("number"):
            dp += [f"exten => {q['number']},1,Set(CC_QUEUE={qname(q['name'])})", " same => n,Set(CC_QSTART=${EPOCH})", " same => n,Gosub(cc-queued,s,1)",
                   f" same => n,Queue({qname(q['name'])},${{CC_QOPT}}Tb(cc-pop^s^1),,,{q['max_wait_seconds']},${{ANSWERED}})",
                   ' same => n,GotoIf($["${QUEUESTATUS}"="CONTINUE"]?done)'] + [f" same => n,{x}" for x in _dest(q["timeout_destination"], c)] + [" same => n(done),Hangup()"]
    for g in c["ring_groups"]:
        dp += _ring_group(g, c)
    dp.append("")
    f = c["features"]
    slots = f["park_slots"]
    lot = "default" if not sfx else f"t-{N['t']}"
    pv = "PARKED" if not sfx else f"PARKED{N['k']}"
    dp += [f"[cc-features{sfx}]", "; Feature codes for staff phones (Phone system page > Features)."]
    dp += [f"exten => {f['pickup_code']},1,Pickup()", " same => n,Hangup()",
           f"exten => _**1XXX,1,GotoIf($[\"${{TENANT_${{EXTEN:2}}}}\" != \"{N['t']}\"]?cc-refuse,s,1)",
           " same => n,Pickup(${EXTEN:2}@PICKUPMARK)", " same => n,Hangup()",
           f"exten => _{_pat(f['park_prefix'])}XX,1,GotoIf($[${{EXTEN:{len(f['park_prefix'])}}} < 1 | ${{EXTEN:{len(f['park_prefix'])}}} > {slots}]?bad)",
           f" same => n,Set(SLOT=${{MATH(700+${{EXTEN:{len(f['park_prefix'])}}},int)}})",
           f" same => n,Set(GLOBAL({pv}_${{SLOT}})=${{CC_CALL}})",
           " same => n,AGI(${CALL_EVENT},event=parked,slot=${SLOT})",
           " same => n,Set(PARKINGEXTEN=${SLOT})", f" same => n,Park({lot})", " same => n,Hangup()",
           " same => n(bad),Playback(ss-noservice)", " same => n,Hangup()"]
    dp += [f"exten => {700 + s},1,AGI(${{CALL_EVENT}},event=answered,uniqueid=${{{pv}_{700 + s}}},agent_ext=${{CHANNEL(endpoint)}})\n same => n,ParkedCall({lot},{700 + s})\n same => n,Hangup()"
           for s in range(1, slots + 1)]
    ip = len(f['intercom_prefix'])
    dp += [f"exten => _{_pat(f['intercom_prefix'])}1XXX,1,GotoIf($[\"${{TENANT_${{EXTEN:{ip}}}}}\" != \"{N['t']}\"]?cc-refuse,s,1)",
           ' same => n,GotoIf($["${CC_NOICM}"="1"]?cc-refuse,s,1)                ; 8.10: intercom switched off for this extension',
           f" same => n,Page(PJSIP/${{EXTEN:{ip}}},iqb(cc-autoanswer^s^1),30)", " same => n,Hangup()"]
    for pg in f.get("paging_groups") or []:
        if pg["members"]:
            dp += [f"exten => {pg['code']},1,Page({'&'.join('PJSIP/' + m for m in pg['members'])},iqb(cc-autoanswer^s^1),30)   ; {_safe(pg.get('name', ''))}", " same => n,Hangup()"]
    dp += [f"exten => {f['voicemail_code']},1,VoiceMailMain(${{CHANNEL(endpoint)}}@{N['vm']},s)", " same => n,Hangup()"]
    if f.get("staff_self_service"):
        dp += ["exten => *78,1,Set(GLOBAL(DND_${CHANNEL(endpoint)})=1)", " same => n,Playback(beep)", " same => n,Hangup()",
               "exten => *79,1,Set(GLOBAL(DND_${CHANNEL(endpoint)})=0)", " same => n,Playback(beep&beep)", " same => n,Hangup()"]
    for s in c["speed_dials"]:
        tgt = s["number"]
        dp += [f"exten => {s['code']},1,Goto({('cc-staff' if EXT_RE.match(tgt) else 'from-agents') + sfx},{tgt},1)   ; {_safe(s['name'])}"]
    dp += [""] + trunks.tenant_dialplan(db, sfx)
    dp += [""] + [_ns_names(x) for x in channels.dialplan_lines(db)]
    dp += [""] + emergency.tenant_context(sfx, emc)
    if sfx:
        dp += [f"[from-agents{sfx}]", f"; Staff phones of tenant {N['t']}: emergency first, then this tenant's extensions, codes and calls.",
               f"include => cc-emergency{sfx}", f"include => cc-staff{sfx}", f"include => cc-features{sfx}", f"include => cc-whatsapp-out{sfx}",
               "include => from-agents-shared", ""]
    dp += ["", f"[cc-blocked{sfx}]", "; Callers the FastPay team blocked. They hear nothing and the call is refused."]
    for b in c["blocklist"]:
        dp += [f"exten => {b['number']},1,Hangup(21)   ; {re.sub(r'[^A-Za-z0-9 .-]', '', b.get('note', ''))}"]
    dp.append("")

    # --- voicemail boxes (PIN placeholders). Email: Asterisk hands the message to the platform (fastpay-vm-mail.sh),
    # which sends its own branded email with the recording (System settings > Email); only if voicemail-by-email is on.
    vm = [head] if not sfx else [f"[{N['vm']}]"]
    vm_mail = bool(c["voicemail_email"].get("enabled"))
    for u in users:
        e, p = extension(db, u), personal(u)
        name = re.sub(r"[^A-Za-z0-9 .'-]", "", u.full_name)[:40]
        to = (p["voicemail_email"] or getattr(u, "email", None) or "") if vm_mail else ""
        vm.append(f"{e} => @@PIN:{e}@@,{name},{to},,attach={'yes' if to else 'no'}|delete={'yes' if to and c['voicemail_email'].get('delete_after_email') else 'no'}")
    for g in c["ring_groups"]:
        gm = g.get("voicemail_email", "") if vm_mail else ""
        vm.append(f"{g['number']} => @@PIN:{g['number']}@@,{re.sub(r'[^A-Za-z0-9 .-]', '', g['name'])[:40]},{gm},,attach={'yes' if gm else 'no'}")

    park = ([head, "[general]", ""] if not sfx else []) + [f"[{lot}]", f"parkpos => 701-{700 + slots}", f"context = parkedcalls{sfx}",
                                                        f"parkingtime => {f.get('park_timeout_seconds', 90)}",
                                                        "comebacktoorigin = yes", "findslot = next", "parkedmusicclass = default", ""]
    gl += [f"TENANT_{extension(db, u)}={N['t']}" for u in users]
    em = []
    if em_on:
        eps = {t["id"]: trunks.endpoint(t) for t in trunks.active(db)}
        for loc in emc["locations"]:
            key = f"{N['k']}_{loc['id'].replace('-', '_')}"
            gl += emergency.globals_lines(key, {**loc, "record": emc.get("record", True)}, [eps[x] for x in loc.get("trunks") or [] if x in eps])
            em.append((key, loc))
    return {"pj": pj, "gl": gl, "qs": qs, "dp": dp, "vm": vm, "park": park, "acl": acl_extra, "geo": em,
            "out_trunks": [trunks.endpoint(t) for t in trunks.active(db) if t["outbound"]]}


def _ns_names(line: str) -> str:
    """Per-tenant names in the WhatsApp call configuration (default tenant unchanged)."""
    sfx = ns()["sfx"]
    if not sfx:
        return line
    for a in ("cc-whatsapp-out", "from-whatsapp", "whatsapp_auth"):
        line = re.sub(rf"\b{a}\b", a + sfx, line)
    return line


def _merge(db: Session, parts: list[dict]) -> dict[str, str]:
    """One file set from every tenant: shared contexts ([cc-numbers], [cc-queue-in]) are joined, the rest appended."""
    from . import emergency, trunks
    head = "; Generated by the FastPay platform (Phone system page). Do not edit: changes are overwritten within a minute.\n"
    pj = [head] + trunks.pjsip(db)                # every tenant's carriers (session scoped to all tenants)
    extra = [x for p in parts for x in p["acl"]]
    if extra:
        i = pj.index("deny = 0.0.0.0/0.0.0.0", pj.index("[acl-sip]"))
        pj[i + 1:i + 1] = extra
    for p in parts:
        pj += p["pj"][1:] if p["pj"] and p["pj"][0] == head else p["pj"]
    chunks: dict[str, list[str]] = {}
    order: list[str] = []
    pre: list[str] = []
    for p in parts:
        cur = None
        for line in "\n".join(p["dp"]).split("\n"):
            m = re.match(r"^\[([A-Za-z0-9_.+-]+)\]", line)
            if m:
                cur = m.group(1)
                if cur not in chunks:
                    chunks[cur] = [line]
                    order.append(cur)
                continue
            if cur is None:
                pre.append(line)
            else:
                chunks[cur].append(line)
    if "cc-numbers" in chunks:                   # 8.6.3: one number rings in one place; a clash is reported, not silently lost
        seen, keep, skip = set(), [], False
        for line in chunks["cc-numbers"]:
            m = re.match(r"^exten => ([+0-9]+),1,", line)
            if m:
                skip = m.group(1) in seen
                seen.add(m.group(1))
                if skip:
                    log.warning("Number %s is set up in more than one organisation: only the first is used", m.group(1))
                    from . import problems
                    problems.record(db, "PBX-NUMBER-CLASH", f"{m.group(1)} is in more than one organisation's Phone system › Numbers", key=m.group(1))
            elif not line.startswith(" same =>"):
                skip = False
            if not skip:
                keep.append(line)
        chunks["cc-numbers"] = keep
    dp = pre + [x for c in order for x in chunks[c]]
    any_trunks = sorted({e for p in parts for e in p["out_trunks"]})
    dp += [""] + trunks.global_dialplan(db) + [""] + emergency.call_context(any_trunks)
    geo = [g for p in parts for g in p["geo"]]
    vm_default = parts[0]["vm"]
    vm_rest = [x for p in parts[1:] for x in p["vm"] + [""]]
    rec = settings_store.get(db, "recordings")                # 8.7: the recording notice for callers (Calls & recordings > Settings)
    notice = [f"RECORD_NOTICE={'yes' if rec.get('notice', True) else 'no'}"]
    return {"fastpay_pjsip.conf": "\n".join(pj) + "\n", "fastpay_globals.conf": "\n".join(notice + [x for p in parts for x in p["gl"]]) + "\n",
            "fastpay_queues.conf": "\n".join(x for p in parts for x in p["qs"]) + "\n", "fastpay_dialplan.conf": "\n".join(dp) + "\n",
            "fastpay_voicemail.conf": "\n".join(vm_default) + "\n", "fastpay_voicemail_tenants.conf": head + "\n".join(vm_rest) + "\n",
            "res_parking.conf": "\n".join(x for p in parts for x in p["park"]) + "\n", "fastpay_geolocation.conf": emergency.geolocation_conf(geo)}


def _safe(s: str) -> str:
    """Text that is safe inside a dialplan argument or comment."""
    return re.sub(r"[^A-Za-z0-9 ./'-]", "", s or "")[:60]


def _pat(prefix: str) -> str:
    return prefix  # * and digits are literal in Asterisk patterns


def _ring_group(g: dict, c: dict) -> list[str]:
    n, rt = g["number"], g["ring_seconds"]
    out = [f"exten => {n},1,NoOp(Ring group {_safe(g['name'])} - {STRATEGIES[g['strategy']]})"]
    dnd = lambda m: f'$["${{DND_{m}}}"!="1"]' if EXT_RE.match(m) else "1"
    if g["strategy"] == "ringall":
        out.append(" same => n,Set(D=)")
        for m in g["members"]:
            out.append(f" same => n,ExecIf({dnd(m)}?Set(D=${{D}}&{_dial_target(m)}))")
        out += [' same => n,GotoIf($["${D}"=""]?over)', f" same => n,Dial(${{D:1}},{rt},tTb(cc-pop^s^1))"]
    else:
        out.append(" same => n,Set(D=)")
        for i, m in enumerate(g["members"]):
            if g["strategy"] == "memoryhunt":
                out.append(f" same => n,ExecIf({dnd(m)}?Set(D=${{D}}&{_dial_target(m)}))")
                out += [f' same => n,GotoIf($["${{D}}"=""]?m{i})', f" same => n,Dial(${{D:1}},{rt},tTb(cc-pop^s^1))"]
            else:
                out += [f" same => n,GotoIf($[!{dnd(m)}]?m{i})" if EXT_RE.match(m) else " same => n,NoOp()",
                        f" same => n,Dial({_dial_target(m)},{rt},tTb(cc-pop^s^1))"]
            out += [' same => n,GotoIf($["${DIALSTATUS}"="ANSWER"]?end)', f" same => n(m{i}),NoOp()"]
    out += [' same => n,GotoIf($["${DIALSTATUS}"="ANSWER"]?end)', " same => n(over),NoOp(Nobody answered: overflow)"]
    out += [f" same => n,{x}" for x in _dest(g["overflow"], c)]
    out.append(" same => n(end),Hangup()")
    return out


def _shared_lines(db: Session, N: dict) -> list[str]:
    """8.10: numbers that aren't a person's phone: department and reception lines ring several extensions together,
    a conference room opens a room, a virtual number forwards. Switched-off ones aren't written."""
    from . import extmgr
    from .models import Extension
    out = []
    for e in db.scalars(select(Extension).where(Extension.user_id.is_(None)).order_by(Extension.number)):
        if not extmgr.active(e):
            continue
        n, label = e.number, _safe(e.name)[:40]
        if e.category == "conference_room":
            out += [f"exten => {n},1,NoOp(Conference room {label})", " same => n,Answer()", f" same => n,ConfBridge({N['t']}-room-{n},fastpay_bridge,fastpay_user)",
                    " same => n,Hangup()"]
        elif e.category == "virtual" and e.targets:
            t = e.targets[0]
            out += [f"exten => {n},1,NoOp(Virtual number {label} -> {t})"]
            out += [f" same => n,Goto({t},1)"] if re.fullmatch(r"\d{3,6}", t) else [f" same => n,Dial({_dial_target(t)},30)"]
            out.append(" same => n,Hangup()")
        elif e.category in ("department", "reception") and e.targets:
            dial = "&".join(f"PJSIP/{t}" for t in e.targets if EXT_RE.match(t))
            if dial:
                out += [f"exten => {n},1,NoOp({e.category.title()} line {label})", f" same => n,Set(CALLERID(name)={label[:20]}: ${{CALLERID(name)}})",
                        f" same => n,Dial({dial},30,tT)", " same => n,Playback(cc-line-no-answer)", " same => n,Hangup()"]
    return out


def globals_for(ext: str, p: dict) -> dict[str, str]:
    fm = "&".join(_dial_target(x) for x in p.get("follow_me") or [])
    return {f"DND_{ext}": "1" if p["dnd"] else "0", f"CFA_{ext}": p["forward_always"], f"CFB_{ext}": p["forward_busy"], f"CFN_{ext}": p["forward_noanswer"],
            f"RT_{ext}": str(p["ring_seconds"]), f"FM_{ext}": fm, f"FMA_{ext}": str(p["follow_me_after"]), f"VM_{ext}": "1" if p["voicemail"] else "0"}


async def push_now(ext: str, p: dict) -> bool:
    """Apply do-not-disturb and forwarding at once (ARI global variables); the next sync writes the same values to file."""
    import httpx
    url = os.environ.get("CC_ARI_URL", "").rstrip("/")
    if not url:
        return False
    auth = (os.environ.get("CC_ARI_USER", ""), _sv.secret("pbx/ari-password", "pbx"))
    try:
        async with httpx.AsyncClient(timeout=5) as c:
            for k, v in globals_for(ext, p).items():
                await c.post(f"{url}/ari/asterisk/variable", params={"variable": k, "value": v}, auth=auth)
        return True
    except httpx.HTTPError:
        return False


def bundle(db: Session) -> dict:
    files = generate(db)
    version = hashlib.sha256("".join(f"{k}\n{v}" for k, v in sorted(files.items())).encode()).hexdigest()[:16]
    # a marker the PBX looks for after reloading, to know this exact version is live
    files["fastpay_dialplan.conf"] += f"\n[cc-version]\nexten => s,1,NoOp(fastpay-config-{version})\n"
    from . import trunks
    from . import channels
    return {"version": version, "files": files, "firewall": {**trunks.firewall_ips(db), "whatsapp_calls": channels.calls_on(channels.cfg(db)),
                                                                "trunks": len(trunks.stored(db))}}
