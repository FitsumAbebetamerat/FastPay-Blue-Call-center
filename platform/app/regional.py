"""Branding (product name, logo, colours) and regional settings (time zone, 24-hour clock).

Times are stored in UTC everywhere (naive datetimes = UTC). They are converted to the system time zone only for
display: pages, reports, exports, emails. The time zone is an IANA name (e.g. Africa/Addis_Ababa), so daylight
saving time is handled by the zone rules, never by a fixed offset.
"""
from __future__ import annotations

import base64
import html as _html
import json
import re
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo, available_timezones

from sqlalchemy.orm import Session

from . import settings_store
from .models import Setting

PRODUCT = "FastPay Blue CC VoIP Phone System"
HEX = re.compile(r"^#[0-9a-fA-F]{6}$")
LOGO_MAX = 200_000                      # bytes after decoding
LOGO_TYPES = ("image/png", "image/svg+xml", "image/jpeg", "image/webp")


# ------------------------------------------------------------------ time zone
@lru_cache(maxsize=1)
def zones() -> list[str]:
    return sorted(z for z in available_timezones() if "/" in z and not z.startswith(("Etc/", "SystemV/", "posix/", "right/")) or z == "UTC")


def valid_zone(name: str) -> bool:
    return name == "UTC" or name in available_timezones()


def tz_name(db: Session) -> str:
    """The system time zone. Upgrades keep the zone their business hours already used until an admin sets one."""
    row = db.get(Setting, "regional")
    if row and row.value.get("timezone"):
        return row.value["timezone"]
    sla = db.get(Setting, "sla")
    old = ((sla.value if sla else {}).get("calendar") or {}).get("timezone")
    return old if old and valid_zone(old) else settings_store.DEFAULTS["regional"]["timezone"]


def tz(db: Session) -> ZoneInfo:
    return ZoneInfo(tz_name(db))


def to_local(dt: datetime | None, zone: ZoneInfo) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(zone)


def fmt_dt(dt: datetime | None, zone: ZoneInfo, seconds: bool = False) -> str:
    """24-hour local time, e.g. 2026-12-23 17:45."""
    loc = to_local(dt, zone)
    return loc.strftime("%Y-%m-%d %H:%M:%S" if seconds else "%Y-%m-%d %H:%M") if loc else ""


def local_today(zone: ZoneInfo, now: datetime | None = None) -> date:
    return (now.replace(tzinfo=timezone.utc) if now else datetime.now(timezone.utc)).astimezone(zone).date()


def utc_bounds(day_from: date, day_to: date, zone: ZoneInfo) -> tuple[datetime, datetime]:
    """Local calendar days -> naive-UTC [start, end] for queries on stored UTC times."""
    start = datetime.combine(day_from, time.min, zone).astimezone(timezone.utc).replace(tzinfo=None)
    end = datetime.combine(day_to + timedelta(days=1), time.min, zone).astimezone(timezone.utc).replace(tzinfo=None) - timedelta(microseconds=1)
    return start, end


def localize_result(result: dict, zone_name: str) -> dict:
    """Report rows: datetime columns (stored as UTC ISO text) shown in the system zone, 24-hour, with the zone in the label."""
    zone = ZoneInfo(zone_name)
    keys = [c["key"] for c in result.get("columns", []) if c.get("type") == "datetime"]
    if not keys:
        return result
    for c in result["columns"]:
        if c["key"] in keys:
            c["label"] = re.sub(r"\s*\(UTC\)", "", c["label"]) + f" ({zone_name})"
    for r in result.get("rows", []):
        for k in keys:
            v = r.get(k)
            if isinstance(v, str) and v:
                try:
                    r[k] = fmt_dt(datetime.fromisoformat(v), zone, seconds=len(v) > 16)
                except ValueError:
                    pass
            elif isinstance(v, datetime):
                r[k] = fmt_dt(v, zone)
    result["timezone"] = zone_name
    return result


# ------------------------------------------------------------------ branding
def brand(db: Session) -> dict:
    b = settings_store.get(db, "branding")
    name = (b.get("product_name") or PRODUCT).strip()
    short = (b.get("short_name") or "").strip() or name
    color = b.get("primary_color") if HEX.match(b.get("primary_color") or "") else "#1d4ed8"
    return {"name": name, "short": short, "suffix": name[len(short):].strip() if name.startswith(short) else "",
            "company": (b.get("company_name") or "").strip(), "logo": b.get("logo_data") or "", "color": color}


def check_logo(data_url: str) -> None:
    if not data_url:
        return
    m = re.match(r"^data:([a-z+/]+);base64,([A-Za-z0-9+/=]+)$", data_url)
    if not m or m.group(1) not in LOGO_TYPES:
        raise ValueError("Logo must be a PNG, SVG, JPEG or WebP image")
    raw = base64.b64decode(m.group(2))
    if len(raw) > LOGO_MAX:
        raise ValueError("Logo must be 200 KB or smaller")
    if m.group(1) == "image/svg+xml" and re.search(rb"<script|on\w+\s*=|javascript:|<foreignObject", raw, re.I):
        raise ValueError("SVG logos can't contain scripts")


def boot(db: Session) -> dict:
    """What every page gets in window.CC: branding and the clock settings."""
    b = brand(db)
    return {"brand": b, "tz": tz_name(db)}


# Runs inline before any page script, so ccTime is always ready. Zone-less ISO times from the API are UTC.
TIME_JS = r"""(function(){var C=window.CC||{},Z=C.tz||'UTC';
function d(v){if(v==null||v==='')return null;if(v instanceof Date)return v;var s=String(v);if(/^\d{4}-\d{2}-\d{2}T[^Z+]*$/.test(s)&&!/[+-]\d{2}:\d{2}$/.test(s))s+='Z';var x=new Date(s);return isNaN(x)?null:x}
function f(v,o){var x=d(v);return x?new Intl.DateTimeFormat('en-GB',Object.assign({timeZone:Z,hourCycle:'h23'},o)).format(x):'–'}
function parts(v){var x=d(v);if(!x)return null;var p={};new Intl.DateTimeFormat('en-CA',{timeZone:Z,hourCycle:'h23',year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit'}).formatToParts(x).forEach(function(q){p[q.type]=q.value});return p}
window.ccTime={zone:Z,
 dt:function(v,sec){var p=parts(v);return p?p.year+'-'+p.month+'-'+p.day+' '+p.hour+':'+p.minute+(sec?':'+p.second:''):'–'},
 time:function(v,sec){var p=parts(v||new Date());return p?p.hour+':'+p.minute+(sec?':'+p.second:''):'–'},
 date:function(v){var p=parts(v);return p?p.year+'-'+p.month+'-'+p.day:'–'},
 nice:function(v){return f(v,{day:'numeric',month:'short',year:'numeric',hour:'2-digit',minute:'2-digit'})},
 short:function(v){return f(v,{day:'numeric',month:'short',hour:'2-digit',minute:'2-digit'})},
 day:function(s,o){if(!s)return '–';var x=new Date(String(s).slice(0,10)+'T12:00:00Z');return isNaN(x)?s:new Intl.DateTimeFormat('en-GB',Object.assign({timeZone:'UTC'},o||{day:'numeric',month:'short',year:'numeric'})).format(x)}};
function h24(root){(root.querySelectorAll?root:document).querySelectorAll('input[type=time]').forEach(function(i){i.type='text';i.inputMode='numeric';i.maxLength=5;i.placeholder='HH:MM';i.pattern='([01][0-9]|2[0-3]):[0-5][0-9]';i.title='24-hour time, e.g. 17:45';i.classList.add('t24')})}
function start(){h24(document);new MutationObserver(function(m){m.forEach(function(r){r.addedNodes.forEach(function(n){if(n.nodeType===1)h24(n)})})}).observe(document.body,{childList:true,subtree:true})}
document.readyState==='loading'?document.addEventListener('DOMContentLoaded',start):start();})();"""


def head_inject(db: Session) -> str:
    b = brand(db)
    c = b["color"]
    css = (f"<style>:root{{--brand:{c};--tint:color-mix(in srgb,{c} 12%,white)}}"
           ".bsub{display:block;font-size:11px;font-weight:600;letter-spacing:.02em;color:var(--brand);margin:2px 0 2px}.side .bsub{color:inherit;font-size:14px;letter-spacing:0;margin-top:6px;opacity:.9}"
           ".brandbox img.blogo{max-width:170px;max-height:44px;display:block}</style>")
    return "<link rel='stylesheet' href='/static/fonts/inter.css'>" + css


_TITLE = re.compile(r"<title>.*?</title>", re.S)
_WM = re.compile(r'<div class="wm">[^<]*</div>')
_GFONT = re.compile(r"<link[^>]+fonts\.(googleapis|gstatic)\.com[^>]*>\s*")


def brand_markup(b: dict) -> str:
    e = _html.escape
    if b["logo"]:
        return f'<img class="blogo" src="{e(b["logo"])}" alt="{e(b["name"])}">'
    return f'<div class="wm">{e(b["short"])}' + (f'<span class="bsub">{e(b["suffix"])}</span>' if b["suffix"] else "") + "</div>"


def apply(html: str, db: Session, page_title: str | None = None) -> str:
    """Product name in the tab title and the brand box, self-hosted font, brand colour."""
    b = brand(db)
    title = f"{page_title} · {b['name']}" if page_title else b["name"]
    html = _TITLE.sub(f"<title>{_html.escape(title)}</title>", html, count=1)
    html = _GFONT.sub("", html)
    html = _WM.sub(brand_markup(b).replace("\\", "\\\\"), html, count=1)
    return html.replace("</head>", head_inject(db) + "</head>", 1)


def boot_script(db: Session, boot_extra: dict) -> str:
    data = {**boot_extra, **boot(db)}
    return f"<script>window.CC={json.dumps(data).replace('<', '\\u003c')};</script><script>{TIME_JS}</script>"


def local_day_sql(db: Session, col, zone_name: str):
    """SQL expression: the local calendar day of a stored-UTC column (for GROUP BY day in reports)."""
    from sqlalchemy import func
    if db.get_bind().dialect.name == "postgresql":
        return func.date(func.timezone(zone_name, func.timezone("UTC", col)))
    # SQLite (laptops, tests): today's offset for the zone. Exact except across a DST change inside the range.
    off = int(datetime.now(ZoneInfo(zone_name)).utcoffset().total_seconds() // 60)
    return func.date(col, f"{off:+d} minutes")


def settle_zone(db: Session) -> str | None:
    """Run at start-up. Writes the system time zone once, so it never changes by itself:
    an install from before 8.4 (it already has staff) keeps the zone its business hours used (old default Africa/Nairobi);
    a brand-new install starts on UTC until an admin picks one. Returns the zone written, or None if already set."""
    from .models import User
    if db.get(Setting, "regional"):
        return None
    if db.query(User).count():
        sla = db.get(Setting, "sla")
        old = ((sla.value if sla else {}).get("calendar") or {}).get("timezone")
        zone = old if old and valid_zone(old) else "Africa/Nairobi"
    else:
        zone = settings_store.DEFAULTS["regional"]["timezone"]
    db.add(Setting(key="regional", value={"timezone": zone}, updated_by="upgrade-8.4"))
    db.commit()
    return zone
