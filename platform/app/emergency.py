"""Emergency calls (8.4.7): Phone system > Emergency calling, per tenant.

Rules the dialplan follows, written so they hold even when the platform is down:
- Emergency numbers are matched before anything else a staff phone can dial (cc-emergency-<tenant>, first include of the
  phone's context). 112 and 911 always count, plus each location's own national numbers.
- No dialing rule, budget, call limit, queue hold, do-not-disturb or platform check applies. No time limit is set.
- The call goes out on the location's emergency-capable carriers in order, then on any other carrier as a last resort.
- Caller ID = the location's call-back number (a DID the carrier has registered to the location's dispatchable address:
  E911 in the US/Canada, the carrier's emergency database elsewhere). When the phone server has res_geolocation, the civic
  address also travels in the INVITE as PIDF-LO (Geolocation header, RFC 6442).
- A number dialled from another country's plan (911 in Addis Ababa, 112 in Washington) is sent as the location's main
  emergency number, as mobile phones do.
- Supervisors, managers and administrators are told at once: a background script on the phone server calls the platform
  (critical notice in the Workspace, email to the alert addresses); the call does not wait for it.
"""
from __future__ import annotations

import re
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import dialing, settings_store
from .models import OutboundCall, User

# National emergency numbers. A starting point only: each site must confirm with its carrier and regulator.
NATIONAL = {
    "US": ["911"], "CA": ["911"], "ET": ["991", "907", "939"], "KE": ["999", "112"], "UG": ["999", "112"], "TZ": ["112"],
    "RW": ["112"], "NG": ["112", "199"], "GH": ["112"], "ZA": ["10111", "10177", "112"], "SN": ["17", "18", "15"],
    "FR": ["112", "15", "17", "18"], "GB": ["999", "112"], "AE": ["999", "998", "997"], "SA": ["911", "999", "997", "998"],
    "EG": ["122", "123", "180"], "DE": ["112", "110"], "IT": ["112"], "ES": ["112"], "NL": ["112"], "BE": ["112"], "SE": ["112"],
    "SO": ["888"], "DJ": ["17", "18"], "SD": ["999"], "SS": ["777"], "ER": ["114", "113"], "IN": ["112"], "CN": ["110", "120", "119"],
}
ALWAYS = ["112", "911"]
CODE_RE = re.compile(r"^[0-9]{2,6}$")
LOC_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,30}$")
ADDRESS_FIELDS = ("street", "house", "floor", "room", "city", "region", "postal", "lat", "lon")


def cfg(db: Session) -> dict:
    return settings_store.get(db, "emergency")


def numbers_for(loc: dict) -> list[str]:
    return [n for n in (loc.get("numbers") or NATIONAL.get(loc.get("country", ""), ["112"])) if CODE_RE.match(n)]


def all_numbers(c: dict) -> list[str]:
    out = set(ALWAYS)
    for loc in c.get("locations") or []:
        out |= set(numbers_for(loc))
    return sorted(out, key=lambda x: (len(x), x))


def validate(v: dict, trunk_ids: set[str], usernames: set[str]) -> dict:
    locs, seen = [], set()
    for i, loc in enumerate(v.get("locations") or []):
        lid = str(loc.get("id") or "").strip().lower()
        if not LOC_ID.match(lid) or lid in seen:
            raise ValueError(f"Location {i + 1}: an id of letters, digits and dashes, used once")
        seen.add(lid)
        name = str(loc.get("name") or "").strip()[:80]
        country = str(loc.get("country") or "").upper()
        if not name or country not in dialing.COUNTRIES:
            raise ValueError(f"Location {lid}: name and country are needed")
        cb = str(loc.get("callback_did") or "").replace(" ", "")
        if not re.fullmatch(r"\+[1-9][0-9]{6,14}", cb):
            raise ValueError(f"Location {lid}: the call-back number must be a full number such as +251116180000 (registered with the carrier "
                             "to this address)")
        nums = [str(n).strip() for n in (loc.get("numbers") or NATIONAL.get(country, ["112"]))]
        if not nums or any(not CODE_RE.match(n) for n in nums):
            raise ValueError(f"Location {lid}: emergency numbers are 2 to 6 digits")
        ts = [t for t in (loc.get("trunks") or []) if t in trunk_ids]
        addr = {k: str((loc.get("address") or {}).get(k) or "").strip()[:80] for k in ADDRESS_FIELDS}
        if not (addr["street"] and addr["city"]):
            raise ValueError(f"Location {lid}: street and city are needed for the dispatchable address")
        for k in ("lat", "lon"):
            if addr[k] and not re.fullmatch(r"-?[0-9]{1,3}(\.[0-9]{1,8})?", addr[k]):
                raise ValueError(f"Location {lid}: {k} must be decimal degrees such as 9.0108")
        locs.append({"id": lid, "name": name, "country": country, "callback_did": cb, "numbers": nums, "trunks": ts, "address": addr})
    default = str(v.get("default_location") or (locs[0]["id"] if locs else ""))
    if locs and default not in seen:
        raise ValueError("Pick the default location from the list")
    people = {}
    for u, lid in (v.get("people") or {}).items():
        if u in usernames and lid in seen:
            people[u] = lid
    return {"enabled": bool(v.get("enabled", True)), "locations": locs, "default_location": default, "people": people,
            "record": bool(v.get("record", True))}


def location_of(c: dict, username: str) -> dict | None:
    lid = (c.get("people") or {}).get(username) or c.get("default_location")
    return next((x for x in c.get("locations") or [] if x["id"] == lid), None)


def readiness(db: Session) -> list[dict]:
    """Live-carrier readiness (Phone system > Get calls working): what must be true before real customers are called."""
    from . import trunks
    c, tel = cfg(db), settings_store.get(db, "telephony")
    pol = settings_store.get(db, "dial_policy")
    ts = [t for t in trunks.active(db) if t["outbound"]]
    out = []

    def item(ok: bool, text: str, fix: str = ""):
        out.append({"ok": ok, "text": text, "fix": "" if ok else fix})
    item(bool(ts), "At least one carrier is switched on for outgoing calls", "Add a carrier on SIP carriers & trunks")
    item(any(t["transport"] == "tls" for t in ts) or not ts, "Signalling to carriers is encrypted (TLS) where the carrier offers it",
         "Use TLS (port 5061) if your carrier supports it")
    item(bool(c.get("enabled") and c.get("locations")), "Emergency calling has at least one location with a dispatchable address",
         "Phone system > Emergency calling: add the office address and its call-back number")
    item(all(loc.get("trunks") for loc in c.get("locations") or []) and bool(c.get("locations")),
         "Every location has an emergency-capable carrier", "Choose the carrier(s) that take emergency calls for each location")
    item(bool(dialing.blocked(tel)), "Premium-rate and fraud prefixes are blocked", "Outbound dialing: add the usual fraud blocks")
    lims = pol.get("limits") or []
    item(any(lim.get("daily_budget") or lim.get("monthly_budget") for lim in lims), "A daily or monthly spend budget is set",
         "Admin & API setup > Calling policy: set a budget for the organisation")
    item(any(lim.get("max_concurrent") for lim in lims) or bool(tel.get("max_outbound_calls")), "Outside calls at once are limited",
         "Set a limit on calls at once")
    item(bool(settings_store.get(db, "rates").get("list") or settings_store.get(db, "rates").get("default_per_min")),
         "Call rates are entered (spend is counted)", "Admin & API setup > Calling policy: enter your carriers' rates")
    return out


# ------------------------------------------------------------------ phone system configuration
def _civic(loc: dict) -> str:
    a = loc["address"]
    parts = [f"country={loc['country']}"]
    for k, key in (("region", "A1"), ("city", "A3"), ("street", "RD"), ("house", "HNO"), ("floor", "FLR"), ("room", "ROOM"), ("postal", "PC")):
        v = re.sub(r"[^A-Za-z0-9 .'-]", "", a.get(k) or "")[:60]
        if v:
            parts.append(f'{key}="{v}"')
    return ", ".join(parts)


def geolocation_conf(entries: list[tuple[str, dict]]) -> str:
    """fastpay_geolocation.conf (included by geolocation.conf; used only if res_geolocation is loaded)."""
    out = ["; Generated by the FastPay platform: emergency locations (civic addresses), sent as PIDF-LO on emergency calls.",
           "; Carriers use cc-geo-out: it adds nothing unless the call carries a location (set by [cc-emergency-call]).",
           "[cc-geo-out]", "type = profile", "profile_precedence = prefer_incoming", ""]
    for key, loc in entries:
        out += [f"[cc-loc-{key}]", "type = location", "format = civicAddress", f"location_info = {_civic(loc)}",
                "method = Manual", "", f"[cc-geo-{key}]", "type = profile", f"location_reference = cc-loc-{key}",
                "pidf_element = device", "allow_routing_use = yes", "profile_precedence = discard_incoming", ""]
    return "\n".join(out) + "\n"


def globals_lines(key: str, loc: dict, trunk_endpoints: list[str]) -> list[str]:
    name = re.sub(r"[^A-Za-z0-9 .-]", "", loc["name"])[:30] or "Emergency"
    nums = numbers_for(loc)
    return [f"EML_{key}_CID={loc['callback_did']}", f"EML_{key}_NAME={name}", f"EML_{key}_LOCAL={nums[0]}",
            f"EML_{key}_NUMS={'&'.join(nums)}", f"EML_{key}_TRUNKS={','.join(trunk_endpoints)}", f"EML_{key}_REC={'yes' if loc.get('record', True) else 'no'}"]


def tenant_context(sfx: str, c: dict) -> list[str]:
    """[cc-emergency<sfx>]: included first by this tenant's staff phones."""
    out = [f"[cc-emergency{sfx}]", "; Emergency numbers: straight to the emergency route, before every other rule (app/emergency.py)."]
    for n in all_numbers(c):
        out.append(f"exten => {n},1,Gosub(cc-emergency-call,s,1({n}))")
        out.append(" same => n,Hangup()")
    return out + [""]


def call_context(any_trunks: list[str]) -> list[str]:
    """[cc-emergency-call]: shared by every tenant; reads the caller's location from CC_LOC (set on the phone, set_var)."""
    return [
        "[cc-emergency-call]",
        "; ARG1 = the emergency number dialled. CC_LOC = the phone's location key; EML_<key>_* = that location (globals).",
        "exten => s,1,NoOp(EMERGENCY ${ARG1} from ${CHANNEL(endpoint)} location ${CC_LOC} tenant ${CC_TENANT})",
        " same => n,Set(L=${CC_LOC})",
        " same => n,Set(N=${ARG1})",
        ' same => n,ExecIf($["${L}" != "" & "${EML_${L}_NUMS}" != "" & ! ${REGEX("(^|&)${ARG1}(&|$)" ${EML_${L}_NUMS})}]?Set(N=${EML_${L}_LOCAL}))',
        ' same => n,ExecIf($["${L}" != ""]?Set(CALLERID(all)="${EML_${L}_NAME}" <${EML_${L}_CID}>):Set(CALLERID(num)=${OUTBOUND_CID}))',
        " same => n,Set(CC_DIR=out)", " same => n,Set(CC_EMERGENCY=1)", " same => n,Set(CC_T0=${EPOCH})",
        " same => n,Set(CC_AGENT_EXT=${CHANNEL(endpoint)})", " same => n,Set(CHANNEL(hangup_handler_push)=cc-report,s,1)",
        ' same => n,System(/usr/local/sbin/fastpay-emergency-alert "${CC_TENANT}" "${CHANNEL(endpoint)}" "${N}" "${L}" "${UNIQUEID}" >/dev/null 2>&1 &)',
        ' same => n,ExecIf($["${L}" != ""]?Set(GEOLOC_PROFILE(location_reference)=cc-loc-${L}))',
        ' same => n,ExecIf($["${L}" != ""]?Set(GEOLOC_PROFILE(inheritable)=true))',
        ' same => n,ExecIf($["${L}" != ""]?Set(GEOLOC_PROFILE(allow_routing_use)=yes))',      # Geolocation-Routing: yes (RFC 6442)
        ' same => n,GosubIf($["${EML_${L}_REC}" = "yes"]?cc-record,s,1)',
        " same => n,Set(TS=${IF($[\"${L}\" != \"\"]?${EML_${L}_TRUNKS}:)}" + ("," if any_trunks else "") + ",".join(any_trunks) + ")",
        " same => n,Set(I=1)",
        " same => n(next),Set(T=${CUT(TS,\\,,${I})})",
        ' same => n,GotoIf($["${T}" = ""]?${IF($[${I} > 60]?fail:skip)})',
        " same => n,Dial(PJSIP/${N}@${T},,)",
        ' same => n,GotoIf($["${DIALSTATUS}" = "CHANUNAVAIL" | "${DIALSTATUS}" = "CONGESTION"]?skip)',
        " same => n,Hangup()",
        " same => n(skip),Set(I=$[${I} + 1])",
        " same => n,GotoIf($[${I} <= 60]?next)",
        " same => n(fail),NoOp(EMERGENCY ${N}: no carrier took the call)",
        " same => n,Playback(cc-emergency-failed)",
        " same => n,Hangup()", ""]


# ------------------------------------------------------------------ alert from the phone server
def alert(db: Session, ext: str, number: str, location: str, uniqueid: str) -> dict:
    from .dialing_policy import notice
    from .phone import extension, has_phone
    u = next((u for u in db.scalars(select(User).where(User.active.is_(True))) if has_phone(u) and extension(db, u) == ext), None)
    c = cfg(db)
    lid = location.split("__")[-1] if location else ""
    loc = next((x for x in c.get("locations") or [] if x["id"] == lid), None) or location_of(c, u.username if u else "")
    who = f"{u.full_name} (ext {ext})" if u else f"extension {ext}"
    where = f"{loc['name']}, {loc['address']['street']} {loc['address']['house']}, {loc['address']['city']}".replace(" ,", ",") if loc else "location not set"
    now = datetime.utcnow()
    if not db.scalar(select(OutboundCall.id).where(OutboundCall.uniqueid == uniqueid, OutboundCall.emergency.is_(True))):
        db.add(OutboundCall(uniqueid=uniqueid or "-", username=u.username if u else None, role=u.role if u else None,
                            department=(u.team if u else None), number=number[:20], country=loc["country"] if loc else None,
                            emergency=True, status="live", reason="Emergency call", started_at=now))
    notice(db, "emergency", "critical", f"EMERGENCY call to {number} by {who}",
           f"{who} dialled the emergency number {number} at {now:%H:%M:%S} UTC from {where}. Call-back number: "
           f"{loc['callback_did'] if loc else 'not set'}. Check on them now.", ref=f"emergency:{uniqueid or now.isoformat()}")
    return {"ok": True, "who": who, "where": where}
