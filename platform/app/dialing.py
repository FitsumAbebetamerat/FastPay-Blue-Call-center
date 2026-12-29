"""Phone numbers across countries: E.164 checks, the countries the contact center may call (toll-fraud protection), and how
each carrier wants numbers written. Used by the dial pad, click-to-call, Numbers (DIDs), the blocklist and the PBX dialplan.

Settings (group "telephony", Phone system > Outbound dialing, administrators):
  home_country       how short numbers typed on a desk phone are read (US: 10 digits -> +1; ET: 0 + 9 digits -> +251)
  destinations       [{"prefix": "+251", "name": "Ethiopia", "enabled": true}]  only these can be called
  blocked_prefixes   ["+1876", "+1900", ...]  never, even inside an allowed destination (premium rate, Caribbean NANP)
"""
from __future__ import annotations

import re

# Country calling codes: ISO code -> (name, code). The corridors FastPay serves first, then the rest alphabetically.
COUNTRIES: dict[str, tuple[str, str]] = {
    "ET": ("Ethiopia", "251"), "US": ("United States", "1"), "CA": ("Canada", "1"), "KE": ("Kenya", "254"), "ER": ("Eritrea", "291"),
    "DJ": ("Djibouti", "253"), "SO": ("Somalia", "252"), "SD": ("Sudan", "249"), "SS": ("South Sudan", "211"), "UG": ("Uganda", "256"),
    "TZ": ("Tanzania", "255"), "RW": ("Rwanda", "250"), "GB": ("United Kingdom", "44"), "IE": ("Ireland", "353"), "DE": ("Germany", "49"),
    "NL": ("Netherlands", "31"), "BE": ("Belgium", "32"), "FR": ("France", "33"), "IT": ("Italy", "39"), "ES": ("Spain", "34"),
    "SE": ("Sweden", "46"), "NO": ("Norway", "47"), "DK": ("Denmark", "45"), "FI": ("Finland", "358"), "CH": ("Switzerland", "41"),
    "AT": ("Austria", "43"), "SA": ("Saudi Arabia", "966"), "AE": ("United Arab Emirates", "971"), "QA": ("Qatar", "974"),
    "KW": ("Kuwait", "965"), "BH": ("Bahrain", "973"), "OM": ("Oman", "968"), "JO": ("Jordan", "962"), "LB": ("Lebanon", "961"),
    "IL": ("Israel", "972"), "EG": ("Egypt", "20"), "ZA": ("South Africa", "27"), "NG": ("Nigeria", "234"), "GH": ("Ghana", "233"),
    "TR": ("Turkey", "90"), "IN": ("India", "91"), "CN": ("China", "86"), "JP": ("Japan", "81"), "KR": ("South Korea", "82"),
    "AU": ("Australia", "61"), "NZ": ("New Zealand", "64"), "BR": ("Brazil", "55"), "MX": ("Mexico", "52"),
}
PREFIX_RE = re.compile(r"^\+[1-9]\d{0,6}$")
E164_RE = re.compile(r"^\+[1-9]\d{7,14}$")
NANP_BLOCKED = ["242", "246", "264", "268", "284", "345", "441", "473", "649", "658", "664", "721", "758", "767", "784", "809", "829",
                "849", "868", "869", "876", "900", "976"]


def country_of(number: str) -> tuple[str, str] | None:
    """(ISO code, name) for an E.164 number, by the longest matching calling code; None if unknown."""
    d = number.lstrip("+")
    best = None
    for iso, (name, cc) in COUNTRIES.items():
        if d.startswith(cc) and (best is None or len(cc) > len(COUNTRIES[best][1])):
            best = iso
    if best in ("US", "CA"):
        return ("US", "United States / Canada")
    return (best, COUNTRIES[best][0]) if best else None


def cc_of(iso: str) -> str:
    return COUNTRIES[iso][1] if iso in COUNTRIES else ""


def destinations(cfg: dict) -> list[dict]:
    """Allowed destinations, with the old setting (outbound_countries US/CA) respected on installs that never saved the new one."""
    d = cfg.get("destinations")
    if d is None:
        d = [{"prefix": "+1", "name": "United States & Canada", "enabled": bool({"US", "CA"} & set(cfg.get("outbound_countries") or ["US", "CA"]))},
             {"prefix": "+251", "name": "Ethiopia", "enabled": False}]
    return d


def blocked(cfg: dict) -> list[str]:
    b = cfg.get("blocked_prefixes")
    if b is None:
        b = ["+1" + a for a in (cfg.get("blocked_area_codes") or NANP_BLOCKED)]
    return b


def e164(raw: str, home_country: str = "US") -> str:
    """Any way a person types a number -> E.164, or ValueError. +..., 00..., or the home country's national form."""
    s = str(raw or "").strip()
    digits = "".join(c for c in s if c.isdigit())
    if s.startswith("+"):
        n = "+" + digits
    elif digits.startswith("00"):
        n = "+" + digits[2:]
    else:
        cc = cc_of(home_country)
        if cc == "1" and len(digits) == 10:
            n = "+1" + digits
        elif cc == "1" and len(digits) == 11 and digits.startswith("1"):
            n = "+" + digits
        elif cc and digits.startswith("0") and len(digits) >= 8:
            n = "+" + cc + digits[1:]
        elif cc and len(digits) >= 7 and not digits.startswith(cc):
            n = "+" + cc + digits
        else:
            n = "+" + digits
    if not E164_RE.match(n):
        raise ValueError("Enter the full number with the country code, e.g. +251 91 123 4567 or +1 202 555 0123.")
    if n.startswith("+1"):
        area, exch = n[2:5], n[5:8]
        if len(n) != 12 or area[0] in "01" or exch[0] in "01":
            raise ValueError("That isn't a valid North American number.")
    return n


def check_outbound(number: str, cfg: dict) -> str:
    """The destination rule that allows this E.164 number, or ValueError with a reason an agent can read."""
    for p in blocked(cfg):
        if number.startswith(p):
            raise ValueError(f"Calls to {p} numbers are blocked (premium rate or a high-fraud destination).")
    rules = sorted([d for d in destinations(cfg) if number.startswith(d["prefix"])], key=lambda d: -len(d["prefix"]))
    if not rules and cfg.get("all_countries"):
        c = country_of(number)                   # 8.4.7: every country, except blocked prefixes and switched-off destinations
        if not c:
            raise ValueError("That isn't a number in any country we know.")
        return "+" + (COUNTRIES[c[0]][1] if c[0] in COUNTRIES else "1")
    if not rules:
        c = country_of(number)
        raise ValueError(f"Calls to {c[1] if c else 'this country'} aren't switched on (Phone system > Outbound dialing).")
    if not rules[0].get("enabled"):
        raise ValueError(f"Calls to {rules[0]['name']} ({rules[0]['prefix']}) are switched off (Phone system > Outbound dialing).")
    return rules[0]["prefix"]


def normalise(raw: str, cfg: dict) -> str:
    n = e164(raw, cfg.get("home_country") or "US")
    check_outbound(n, cfg)
    return n


def validate(v: dict, trunks: list[dict]) -> dict:
    """Phone system > Outbound dialing, as saved by an administrator."""
    home = str(v.get("home_country") or "US").upper()
    if home not in COUNTRIES:
        raise ValueError("Home country: choose one from the list.")
    seen, out = set(), []
    for d in v.get("destinations") or []:
        raw = str(d.get("prefix", "")).replace(" ", "")
        p = raw if raw.startswith("+") else "+" + raw
        if not PREFIX_RE.match(p):
            raise ValueError(f"Destination prefix {d.get('prefix')!r}: a + and the country code, e.g. +251.")
        if p in seen:
            raise ValueError(f"Destination {p} is listed twice.")
        seen.add(p)
        c = country_of(p + "0000000")
        out.append({"prefix": p, "name": (str(d.get("name") or "").strip() or (c[1] if c else p))[:60], "enabled": bool(d.get("enabled")),
                    "group": str(d.get("group") or "")[:30]})
    bl = []
    for b in v.get("blocked_prefixes") or []:
        raw = str(b).replace(" ", "")
        p = raw if raw.startswith("+") else "+" + raw
        if not PREFIX_RE.match(p) and not re.fullmatch(r"^\+[1-9]\d{0,9}$", p):
            raise ValueError(f"Blocked prefix {b!r}: a + and digits, e.g. +1900.")
        if p not in bl:
            bl.append(p)
    try:
        mx = int(v.get("max_outbound_calls") if v.get("max_outbound_calls") not in (None, "") else 0)
    except (TypeError, ValueError):
        raise ValueError("Most outside calls at once: a number (0 = no limit).")
    if not 0 <= mx <= 10000:
        raise ValueError("Most outside calls at once: 0 to 10000.")
    groups = validate_groups(v.get("trunk_groups") or [], trunks)
    ids = {g["id"] for g in groups}
    for d in out:
        if d["group"] and d["group"] not in ids:
            raise ValueError(f"Destination {d['prefix']}: the trunk group no longer exists. Choose another group or 'Every carrier that carries it'.")
    return {"home_country": home, "destinations": sorted(out, key=lambda d: d["prefix"]), "blocked_prefixes": sorted(bl), "max_outbound_calls": mx,
            "all_countries": bool(v.get("all_countries")), "trunk_groups": groups}


GROUP_STRATEGIES = {"order": "In order (failover): the first carrier, the next only if it fails",
                    "round_robin": "Take turns: each call starts with the next carrier, then fails over",
                    "least_busy": "Least busy first: the carrier with the fewest live calls, then fails over"}


def validate_groups(groups: list, trunks: list[dict]) -> list[dict]:
    """8.6.3 trunk groups: named sets of carriers with a strategy, chosen per destination (Outbound dialing)."""
    known = {t["id"]: t for t in trunks}
    out, seen = [], set()
    for g in groups[:50]:
        name = re.sub(r"[^A-Za-z0-9 &/().,'-]", "", str(g.get("name") or "")).strip()[:40]
        if not name:
            raise ValueError("Trunk group: give it a name, e.g. 'International' or 'Ethiopia local'.")
        gid = re.sub(r"[^a-z0-9]+", "-", str(g.get("id") or name).lower()).strip("-")[:30] or "group"
        if gid in seen:
            raise ValueError(f"Trunk group '{name}' is listed twice.")
        seen.add(gid)
        st = g.get("strategy") or "order"
        if st not in GROUP_STRATEGIES:
            raise ValueError(f"Trunk group '{name}': choose how calls are shared ({', '.join(GROUP_STRATEGIES)}).")
        members = [str(x) for x in g.get("trunks") or [] if str(x) in known]
        members = list(dict.fromkeys(members))
        if not members:
            raise ValueError(f"Trunk group '{name}': tick at least one carrier.")
        out.append({"id": gid, "name": name, "strategy": st, "trunks": members})
    return out


# International premium / satellite / shared-cost ranges: suggested blocks when every country is allowed (Outbound dialing).
FRAUD_PREFIXES = ["+870", "+871", "+872", "+873", "+874", "+881", "+882", "+883", "+888", "+979", "+991", "+1900", "+1976"]


def did(raw: str) -> str:
    """A FastPay phone number (DID) from any country, in E.164."""
    s = str(raw or "").strip()
    n = "+" + "".join(c for c in s if c.isdigit()) if (s.startswith("+") or s.startswith("00")) else None
    if n and s.startswith("00"):
        n = "+" + "".join(c for c in s if c.isdigit())[2:]
    if not n:
        digits = "".join(c for c in s if c.isdigit())
        n = "+1" + digits if len(digits) == 10 else "+" + digits
    if not E164_RE.match(n):
        raise ValueError(f"{raw}: the full number with + and the country code, e.g. +251 11 618 0000.")
    return n
