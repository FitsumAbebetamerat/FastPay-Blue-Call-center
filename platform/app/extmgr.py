"""8.10: extension management.

Every staff member with a phone has an extension record (created the first time it is needed, keeping the number they
already have: base + user id). Other extensions are numbers of their own: a department or reception line (rings several
people), a conference room, a virtual number (an alias that forwards), or a temporary extension that switches itself off.

Each extension has separate switches (services), limits and extra phone-system parameters. Turning one service off never
removes the extension or the other services. Every change is a new version: any two versions can be compared and an
earlier one restored. Templates hold services, limits and parameters, and can be applied to many extensions at once.
The phone system (pbx.generate) reads all of this within a minute.
"""
from __future__ import annotations

import csv
import io
import ipaddress
import re
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import settings_store
from .models import Extension, ExtensionTemplate, ExtensionVersion, PhoneDevice, User

CATEGORIES = {"employee": "Employee", "agent": "Contact-centre agent", "supervisor": "Supervisor", "management": "Management",
              "department": "Department line", "reception": "Reception", "conference_room": "Conference room", "virtual": "Virtual number",
              "temporary": "Temporary"}
PERSONAL = ("employee", "agent", "supervisor", "management", "temporary")      # belong to one person
SHARED = ("department", "reception", "conference_room", "virtual")
SERVICES = {   # name: (default, what it does)
    "voice_internal": (True, "Call and be called by other extensions"),
    "voice_external": (True, "Call outside numbers (within the outbound dialling rules)"),
    "voicemail": (True, "Voicemail when nobody answers"),
    "call_forwarding": (True, "The person may forward calls and use follow-me"),
    "call_pickup": (True, "Pick up calls ringing for colleagues in the same team"),
    "intercom": (True, "Use the intercom code (calls that answer by themselves)"),
    "presence": (True, "Others see when this phone is busy"),
    "recording": (True, "Calls may be recorded (the recording settings still apply)"),
    "video": (False, "Video in calls (browser phones and video desk phones)"),
    "text": (True, "Staff messaging (internal chat)"),
    "meetings": (True, "Video calls and meetings in the browser (camera, screen sharing)"),
    "browser_phone": (True, "Phone in the browser"),
    "desk_phone": (True, "Desk phone or softphone app"),
}
LIMITS = {   # name: default
    "max_devices": 1,                 # phones signed in at the same time
    "outside_calls": "international",  # none | national | international (the outbound rules still apply)
    "allowed_networks": [],           # desk phones may only sign in from these addresses or ranges (empty: anywhere)
    "device_approval": False,         # a new browser must be approved before its phone works
    "encryption": "required",         # required | optional (optional: for old desk phones without SRTP)
}
# extra phone-system parameters an administrator may add one by one (PJSIP endpoint options), each checked
PARAMS = {
    "dtmf_mode": r"rfc4733|inband|info|auto|auto_info",
    "language": r"[a-z]{2}(_[A-Z]{2})?",
    "rtp_timeout": r"\d{1,4}",
    "rtp_timeout_hold": r"\d{1,4}",
    "tone_zone": r"[a-z]{2}",
    "callerid_privacy": r"allowed_not_screened|allowed_passed_screened|allowed_failed_screened|allowed|prohib_not_screened|prohib_passed_screened|prohib_failed_screened|prohib|unavailable",
    "send_pai": r"yes|no",
    "trust_id_outbound": r"yes|no",
    "inband_progress": r"yes|no",
    "timers": r"no|yes|required|always",
    "timers_sess_expires": r"\d{2,5}",
    "max_audio_streams": r"[1-4]",
    "max_video_streams": r"[0-2]",
    "allow_transfer": r"yes|no",
    "device_state_busy_at": r"\d{1,2}",
    "accountcode": r"[A-Za-z0-9_-]{1,40}",
}
DEPENDS = [   # (service on, needs, message)
    ("voice_external", "voice_internal", "Outside calls need internal calls on"),
    ("call_forwarding", "voice_internal", "Forwarding needs internal calls on"),
    ("intercom", "voice_internal", "Intercom needs internal calls on"),
    ("video", "voice_internal", "Video needs voice calls on"),
]


class Refused(Exception):
    pass


def defaults(category: str) -> tuple[dict, dict]:
    s = {k: v[0] for k, v in SERVICES.items()}
    lim = {k: (list(v) if isinstance(v, list) else v) for k, v in LIMITS.items()}
    if category in ("conference_room", "virtual"):
        s.update({"voice_external": False, "voicemail": False, "call_forwarding": False, "intercom": False, "browser_phone": False, "desk_phone": False,
                  "text": False, "meetings": False, "call_pickup": False, "presence": False})
    if category in ("department", "reception"):
        s.update({"browser_phone": False, "desk_phone": False, "text": False, "meetings": False, "intercom": False})
    if category == "management":
        lim["device_approval"] = True
    if category == "temporary":
        s["voice_external"] = False
        lim["outside_calls"] = "national"
    return s, lim


def base_number(db: Session) -> int:
    return int(settings_store.get(db, "telephony", tenant=settings_store.TENANT)["extension_base"])


def category_for(user: User) -> str:
    return {"agent": "agent", "supervisor": "supervisor", "manager": "management", "compliance": "employee", "office": "employee"}.get(user.role, "employee")


def for_user(db: Session, user: User, create: bool = True) -> Extension | None:
    """The staff member's extension record; created with defaults (and the number they already have) on first use."""
    from .phone import PHONE_ROLES
    e = db.scalar(select(Extension).where(Extension.user_id == user.id))
    if e is None and create and user.role in PHONE_ROLES:
        cat = category_for(user)
        s, lim = defaults(cat)
        e = Extension(tenant_id=user.tenant_id, number=str(base_number(db) + user.id), category=cat, user_id=user.id, name=(user.full_name or user.username)[:80],
                      department=(user.team or None), status="active", services=s, limits=lim, params={}, targets=[], cred_version=0, version=1,
                      updated_by="system")
        db.add(e)
        db.flush()
        _snapshot(db, e, "created with the defaults for " + CATEGORIES[cat], "system")
    return e


def ensure_all(db: Session) -> int:
    """Every active staff member with a phone gets a record (install and update run this once; the page does it too)."""
    from .phone import has_phone
    n = 0
    have = set(db.scalars(select(Extension.user_id).where(Extension.user_id.is_not(None))))
    for u in db.scalars(select(User).where(User.active.is_(True))):
        if u.id not in have and has_phone(u):
            for_user(db, u)
            n += 1
    return n


def effective(e: Extension | None) -> tuple[dict, dict, dict]:
    """Services, limits and parameters with defaults filled in (an older record may lack a newer switch)."""
    if e is None:
        s, lim = defaults("employee")
        return s, lim, {}
    s, lim = defaults(e.category)
    return {**s, **(e.services or {})}, {**lim, **(e.limits or {})}, dict(e.params or {})


def active(e: Extension | None) -> bool:
    if e is None:
        return True
    if e.status != "active":
        return False
    return not (e.valid_until and e.valid_until < datetime.utcnow())


# ------------------------------------------------------------------ checking a change
def check(db: Session, e: Extension, v: dict) -> dict:
    """The new values of one extension, checked. → the fields to set."""
    out = {}
    if "category" in v:
        if v["category"] not in CATEGORIES:
            raise Refused(f"Category: {', '.join(CATEGORIES)}")
        if (v["category"] in PERSONAL) != (e.user_id is not None) and v["category"] != "temporary":
            raise Refused("A staff member's extension stays a personal one; department, reception, room and virtual numbers have no person")
        out["category"] = v["category"]
    for k, n in (("name", 80), ("department", 60), ("designation", 60), ("location", 60), ("notes", 300)):
        if k in v:
            x = str(v[k] or "").strip()
            if k == "name" and not x:
                raise Refused("Name: needed")
            if len(x) > n or re.search(r"[\r\n<>]", x):
                raise Refused(f"{k.capitalize()}: up to {n} characters, one line")
            out[k] = x or None if k != "name" else x
    if "status" in v:
        if v["status"] not in ("active", "disabled"):
            raise Refused("Status: active or disabled")
        out["status"] = v["status"]
    if "valid_until" in v:
        x = v["valid_until"]
        if x:
            try:
                out["valid_until"] = datetime.fromisoformat(str(x)[:19])
            except ValueError:
                raise Refused("Valid until: a date and time, e.g. 2027-01-31T18:00")
        else:
            out["valid_until"] = None
    s, lim, params = effective(e)
    if "services" in v:
        for k, x in (v["services"] or {}).items():
            if k not in SERVICES:
                raise Refused(f"Unknown service {k}. Services: {', '.join(SERVICES)}")
            s[k] = bool(x)
        out["services"] = s
    if "limits" in v:
        for k, x in (v["limits"] or {}).items():
            if k not in LIMITS:
                raise Refused(f"Unknown limit {k}")
            lim[k] = x
        try:
            lim["max_devices"] = int(lim["max_devices"])
        except (TypeError, ValueError):
            raise Refused("Phones at the same time: a number")
        if not 1 <= lim["max_devices"] <= 5:
            raise Refused("Phones at the same time: 1 to 5")
        if lim["outside_calls"] not in ("none", "national", "international"):
            raise Refused("Outside calls: none, national or international")
        if lim["encryption"] not in ("required", "optional"):
            raise Refused("Encryption: required or optional")
        lim["device_approval"] = bool(lim["device_approval"])
        nets = lim["allowed_networks"]
        if isinstance(nets, str):
            nets = [x for x in re.split(r"[\s,]+", nets) if x]
        clean = []
        for n in nets[:20]:
            try:
                clean.append(str(ipaddress.ip_network(str(n).strip(), strict=False)))
            except ValueError:
                raise Refused(f"Allowed network {n}: an address or range, e.g. 10.20.0.0/16")
        lim["allowed_networks"] = clean
        out["limits"] = lim
    if "params" in v:
        new = dict(params)
        for k, x in (v["params"] or {}).items():
            if x is None or x == "":
                new.pop(k, None)                   # removing one parameter touches nothing else
                continue
            if k not in PARAMS:
                raise Refused(f"Parameter {k} isn't allowed here. Allowed: {', '.join(sorted(PARAMS))}")
            if not re.fullmatch(PARAMS[k], str(x)):
                raise Refused(f"{k}: not a valid value ({x})")
            new[k] = str(x)
        out["params"] = new
    if "targets" in v:
        out["targets"] = check_targets(db, e.category if "category" not in out else out["category"], v["targets"], e.number)
    # dependencies between switches
    s2 = out.get("services", s)
    for on, need, msg in DEPENDS:
        if s2.get(on) and not s2.get(need):
            raise Refused(msg)
    lim2 = out.get("limits", lim)
    if s2.get("voice_external") and lim2.get("outside_calls") == "none":
        raise Refused("Outside calls are switched on but limited to none: change one of them")
    if e.user_id and not (s2.get("browser_phone") or s2.get("desk_phone")) and s2.get("voice_internal"):
        raise Refused("A staff extension with calls needs a browser phone or a desk phone (or switch calls off)")
    if lim2.get("max_devices", 1) < count_devices(db, e.number) and "limits" in v:
        raise Refused(f"{count_devices(db, e.number)} phones are approved for this extension: revoke some first, or allow more")
    return out


def check_targets(db: Session, category: str, targets, own: str) -> list:
    from .pbx import target_ok, Invalid
    t = [str(x).strip() for x in (targets or []) if str(x).strip()][:20]
    if category in ("department", "reception") and not t:
        raise Refused("A department or reception line needs at least one extension to ring")
    if category == "virtual" and len(t) != 1:
        raise Refused("A virtual number forwards to exactly one extension or outside number")
    out = []
    for x in t:
        if x == own:
            raise Refused("A line can't ring itself")
        if re.fullmatch(r"\d{3,6}", x) and db.scalar(select(Extension).where(Extension.number == x, Extension.user_id.is_(None))):
            if category != "virtual":
                raise Refused(f"{x} is a shared number: a department or reception line rings people's extensions")
            out.append(x)                          # a virtual number may point to another shared number
            continue
        try:
            out.append(target_ok(db, x, allow_external=category == "virtual"))
        except Invalid as e:
            raise Refused(str(e))
    return out


def number_free(db: Session, number: str) -> None:
    from . import pbx
    if not re.fullmatch(r"[1-9]\d{2,5}", number or ""):
        raise Refused("Number: 3 to 6 digits, not starting with 0")
    if db.scalar(select(Extension).where(Extension.number == number)):
        raise Refused(f"{number} is already an extension")
    c = pbx.cfg(db)
    used = {str(q.get("number")) for q in c["queues"] if q.get("number")} | {str(g.get("number")) for g in c["ring_groups"]}
    if number in used:
        raise Refused(f"{number} is a team line or ring group")
    if 1000 <= int(number) <= 1999:
        raise Refused("1000-1999 are staff members' own phones: pick a number outside that range (e.g. 2000-2999)")
    if 3000 <= int(number) <= 3099 or 700 <= int(number) <= 799 or number in ("600", "911", "112", "999"):
        raise Refused(f"{number} is reserved (conference rooms 3000-3099, parking 700-799, tests and emergency numbers)")


# ------------------------------------------------------------------ changes, versions, templates
def snapshot_of(e: Extension) -> dict:
    return {"number": e.number, "category": e.category, "user_id": e.user_id, "name": e.name, "department": e.department, "designation": e.designation,
            "location": e.location, "status": e.status, "valid_until": e.valid_until.isoformat(timespec="minutes") if e.valid_until else None,
            "services": dict(e.services or {}), "limits": dict(e.limits or {}), "params": dict(e.params or {}), "targets": list(e.targets or []),
            "notes": e.notes}


def _snapshot(db: Session, e: Extension, reason: str, by: str) -> None:
    db.add(ExtensionVersion(tenant_id=e.tenant_id, extension_id=e.id, version=e.version, snapshot=snapshot_of(e), reason=(reason or "")[:200], by=by))


def apply(db: Session, e: Extension, v: dict, by: str, reason: str = "") -> list[str]:
    """Check and apply a change; a new version is kept. → what changed (field names)."""
    fields = check(db, e, v)
    before = snapshot_of(e)
    for k, x in fields.items():
        setattr(e, k, x)
    after = snapshot_of(e)
    changed = diff(before, after)
    if not changed:
        return []
    e.version = (e.version or 1) + 1
    e.updated_by, e.updated_at = by, datetime.utcnow()
    _snapshot(db, e, reason or "changed: " + ", ".join(changed)[:180], by)
    return changed


def diff(a: dict, b: dict) -> list[str]:
    out = []
    for k in sorted(set(a) | set(b)):
        x, y = a.get(k), b.get(k)
        if isinstance(x, dict) or isinstance(y, dict):
            for kk in sorted(set(x or {}) | set(y or {})):
                if (x or {}).get(kk) != (y or {}).get(kk):
                    out.append(f"{k}.{kk}")
        elif x != y:
            out.append(k)
    return out


def compare(a: dict, b: dict) -> list[dict]:
    rows = []
    for f in diff(a, b):
        if "." in f:
            k, kk = f.split(".", 1)
            rows.append({"field": f, "from": (a.get(k) or {}).get(kk), "to": (b.get(k) or {}).get(kk)})
        else:
            rows.append({"field": f, "from": a.get(f), "to": b.get(f)})
    return rows


def restore(db: Session, e: Extension, version: int, by: str) -> list[str]:
    row = db.scalar(select(ExtensionVersion).where(ExtensionVersion.extension_id == e.id, ExtensionVersion.version == version))
    if row is None:
        raise Refused("No such version")
    snap = row.snapshot
    v = {k: snap[k] for k in ("name", "department", "designation", "location", "status", "valid_until", "services", "limits", "params", "notes") if k in snap}
    if e.category in SHARED:
        v["targets"] = snap.get("targets") or []
    # parameters removed since then must go too: restore means exactly that version
    cur = dict(e.params or {})
    v["params"] = {**{k: None for k in cur if k not in (snap.get("params") or {})}, **(snap.get("params") or {})}
    return apply(db, e, v, by, f"restored version {version}")


def template_from(db: Session, e: Extension, name: str, by: str) -> ExtensionTemplate:
    if not 2 <= len(name.strip()) <= 60:
        raise Refused("Template name: 2-60 characters")
    s, lim, params = effective(e)
    lim = {k: x for k, x in lim.items() if k != "allowed_networks"} | {"allowed_networks": list(lim.get("allowed_networks") or [])}
    t = ExtensionTemplate(name=name.strip(), category=e.category, services=s, limits=lim, params=params, by=by)
    db.add(t)
    db.flush()
    return t


def apply_template(db: Session, t: ExtensionTemplate, exts: list[Extension], by: str, parts=("services", "limits", "params")) -> dict:
    """Apply to many; each extension is checked on its own, so one that can't take it doesn't stop the others."""
    done, refused = [], {}
    for e in exts:
        v = {}
        if "services" in parts:
            v["services"] = t.services
        if "limits" in parts:
            v["limits"] = t.limits
        if "params" in parts:
            v["params"] = t.params
        try:
            apply(db, e, v, by, f"template {t.name}")
            done.append(e.number)
        except Refused as err:
            refused[e.number] = str(err)
    return {"applied": done, "refused": refused}


# ------------------------------------------------------------------ import / export
CSV_COLS = ["number", "category", "name", "department", "designation", "location", "status"] + [f"service:{k}" for k in SERVICES] + \
           ["max_devices", "outside_calls", "allowed_networks", "device_approval", "encryption", "targets"]


def export_csv(rows: list[Extension]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(CSV_COLS)
    for e in rows:
        s, lim, _ = effective(e)
        w.writerow([e.number, e.category, e.name, e.department or "", e.designation or "", e.location or "", e.status] + ["yes" if s[k] else "no" for k in SERVICES]
                   + [lim["max_devices"], lim["outside_calls"], " ".join(lim["allowed_networks"]), "yes" if lim["device_approval"] else "no", lim["encryption"],
                      " ".join(e.targets or [])])
    return buf.getvalue()


def import_csv(db: Session, text: str, by: str, dry_run: bool = True) -> dict:
    """Update existing extensions (matched by number) and create shared ones. Staff extensions are never created from a file:
    add the person in Staff & access. Nothing is saved when dry_run, or when any row is wrong."""
    rows = list(csv.DictReader(io.StringIO(text)))
    if not rows or "number" not in rows[0]:
        raise Refused("The first line must be the column names, starting with number (export a file to see the layout)")
    plan, errors = [], {}
    for i, r in enumerate(rows, start=2):
        num = (r.get("number") or "").strip()
        e = db.scalar(select(Extension).where(Extension.number == num))
        v = {k: r[k].strip() for k in ("category", "name", "department", "designation", "location", "status") if r.get(k) not in (None, "")}
        svc = {k.split(":", 1)[1]: r[k].strip().lower() in ("yes", "true", "1", "on") for k in r if k and k.startswith("service:") and r[k] not in (None, "")}
        if svc:
            v["services"] = svc
        lim = {}
        for k in ("max_devices", "outside_calls", "encryption"):
            if r.get(k):
                lim[k] = r[k].strip()
        if r.get("allowed_networks") is not None and "allowed_networks" in r:
            lim["allowed_networks"] = r["allowed_networks"].strip()
        if r.get("device_approval"):
            lim["device_approval"] = r["device_approval"].strip().lower() in ("yes", "true", "1")
        if lim:
            v["limits"] = lim
        if r.get("targets"):
            v["targets"] = r["targets"].split()
        try:
            if e is None:
                cat = v.get("category", "")
                if cat not in SHARED:
                    raise Refused(f"{num} doesn't exist; only department, reception, conference room and virtual numbers can be created from a file")
                number_free(db, num)
                if cat in ("department", "reception", "virtual") and not v.get("targets"):
                    raise Refused("targets: who this line rings (or where a virtual number forwards)")
                s0, l0 = defaults(cat)
                check(db, Extension(number=num, category=cat, user_id=None, name=v.get("name") or num, services=s0, limits=l0, params={}, targets=[]),
                      {k: x for k, x in v.items() if k != "category"})
                plan.append(("create", num, v))
            else:
                v.pop("category", None) if v.get("category") == e.category else None
                check(db, e, v)
                plan.append(("update", num, v))
        except Refused as err:
            errors[f"line {i} ({num or '?'})"] = str(err)
    if errors or dry_run:
        return {"ok": not errors, "would_create": sum(1 for p in plan if p[0] == "create"), "would_update": sum(1 for p in plan if p[0] == "update"), "errors": errors}
    made = changed = 0
    for kind, num, v in plan:
        if kind == "create":
            create_shared(db, num, v["category"], v.get("name") or num, v, by)
            made += 1
        else:
            if apply(db, db.scalar(select(Extension).where(Extension.number == num)), v, by, "imported"):
                changed += 1
    return {"ok": True, "created": made, "updated": changed, "errors": {}}


def create_shared(db: Session, number: str, category: str, name: str, v: dict, by: str) -> Extension:
    if category not in SHARED and category != "temporary":
        raise Refused("New numbers here are department, reception, conference room, virtual or temporary lines")
    number_free(db, number)
    s, lim = defaults(category)
    e = Extension(number=number, category=category, user_id=None, name=name.strip()[:80] or number, status="active", services=s, limits=lim,
                  params={}, targets=[], cred_version=0, version=1, updated_by=by)
    db.add(e)
    db.flush()
    rest = {k: x for k, x in v.items() if k not in ("category",)}
    if rest:
        apply(db, e, rest, by, "created")
        e.version = 1
        db.execute(ExtensionVersion.__table__.delete().where(ExtensionVersion.extension_id == e.id))
    _snapshot(db, e, f"created ({CATEGORIES[category]})", by)
    return e


# ------------------------------------------------------------------ devices and credentials
def count_devices(db: Session, number: str) -> int:
    return len(list(db.scalars(select(PhoneDevice.id).where(PhoneDevice.extension == number, PhoneDevice.status == "approved"))))


def browser_device(db: Session, e: Extension | None, number: str, key: str, ip: str | None, agent: str) -> PhoneDevice:
    """A browser asking for its phone: known, new (approved or waiting), or revoked."""
    d = db.scalar(select(PhoneDevice).where(PhoneDevice.extension == number, PhoneDevice.device_key == key))
    _, lim, _ = effective(e)
    if d is None:
        approved_now = count_devices(db, number)
        status = "pending" if lim["device_approval"] else "approved"
        if status == "approved" and approved_now >= int(lim["max_devices"]):
            # oldest approved browser makes way (one phone at a time is the usual case); desk phones are never pushed out
            old = db.scalar(select(PhoneDevice).where(PhoneDevice.extension == number, PhoneDevice.status == "approved", PhoneDevice.kind == "browser")
                            .order_by(PhoneDevice.last_seen))
            if old is not None:
                old.status, old.decided_by = "revoked", "replaced by a newer browser"
            else:
                status = "pending"
        d = PhoneDevice(extension=number, device_key=key, kind="browser", label=_ua_label(agent), first_ip=ip, last_ip=ip, status=status,
                        decided_by=None if status == "pending" else "automatic")
        db.add(d)
        db.flush()
    else:
        d.last_ip, d.last_seen = ip, datetime.utcnow()
    return d


def _ua_label(ua: str) -> str:
    ua = ua or ""
    b = next((n for n, k in (("Edge", "Edg/"), ("Chrome", "Chrome/"), ("Firefox", "Firefox/"), ("Safari", "Safari/")) if k in ua), "Browser")
    o = next((n for n, k in (("Windows", "Windows"), ("Mac", "Mac OS"), ("Android", "Android"), ("iPhone", "iPhone"), ("Linux", "Linux")) if k in ua), "")
    return f"{b} on {o}".strip() if o else b


def ip_allowed(lim: dict, ip: str | None) -> bool:
    nets = lim.get("allowed_networks") or []
    if not nets:
        return True
    try:
        a = ipaddress.ip_address(ip or "")
    except ValueError:
        return False
    return any(a in ipaddress.ip_network(n, strict=False) for n in nets)


def revoke_credentials(db: Session, e: Extension, by: str, reason: str) -> None:
    """A new phone password for this extension: every phone signed in with the old one is cut off at the next sync."""
    e.cred_version = (e.cred_version or 0) + 1
    for d in db.scalars(select(PhoneDevice).where(PhoneDevice.extension == e.number, PhoneDevice.status != "revoked")):
        d.status, d.decided_by = "revoked", by
    e.version = (e.version or 1) + 1
    e.updated_by, e.updated_at = by, datetime.utcnow()
    _snapshot(db, e, f"phone password replaced: {reason}"[:200], by)


def expire_temporary(db: Session) -> list[str]:
    """Jobs: temporary extensions past their date are switched off (kept, with a version)."""
    out = []
    for e in db.scalars(select(Extension).where(Extension.status == "active", Extension.valid_until.is_not(None), Extension.valid_until < datetime.utcnow())):
        apply(db, e, {"status": "disabled"}, "system", "valid-until date passed")
        out.append(e.number)
    return out


def as_dict(db: Session, e: Extension) -> dict:
    s, lim, params = effective(e)
    u = db.get(User, e.user_id) if e.user_id else None
    return {"id": e.id, "number": e.number, "category": e.category, "category_label": CATEGORIES.get(e.category, e.category), "name": e.name,
            "user": {"id": u.id, "username": u.username, "name": u.full_name, "role": u.role, "phone": u.phone_type or "browser"} if u else None,
            "department": e.department, "designation": e.designation, "location": e.location, "status": e.status, "active": active(e),
            "valid_until": e.valid_until.isoformat(timespec="minutes") if e.valid_until else None, "services": s, "limits": lim, "params": params,
            "targets": e.targets or [], "notes": e.notes, "version": e.version, "credentials_replaced": e.cred_version or 0,
            "updated_by": e.updated_by, "updated_at": e.updated_at.isoformat(timespec="minutes") if e.updated_at else None}
