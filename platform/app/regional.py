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

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import settings_store
from .models import Setting

PRODUCT = "FastCC"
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
    row = settings_store._row(db, "regional")
    if row and row.value.get("timezone"):
        return row.value["timezone"]
    sla = settings_store._row(db, "sla")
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
    color = b.get("primary_color") if HEX.match(b.get("primary_color") or "") else "#123b70"
    return {"name": name, "short": short, "suffix": name[len(short):].strip() if name.startswith(short) else "",
            "company": (b.get("company_name") or "").strip(), "logo": b.get("logo_data") or "", "color": color,
            "accent": b.get("accent_color") if HEX.match(b.get("accent_color") or "") else "#0f766e",
            "descriptor": (b.get("descriptor") or "").strip(), "tagline": (b.get("tagline") or "").strip(), "powered_by": (b.get("powered_by") or "").strip()}


LEGACY_NAMES = ("Fast Blue CC", "FastPay Blue CC", "FastPay Blue", "FastPay Blue CC VoIP Phone System", "Fast Blue CC VoIP Phone System")


def upgrade_brand(db: Session) -> int:
    """8.6.2: the product is now FastCC. Saved branding that still carries an old product name (or the old default
    colour) moves to the FastCC name, wording and navy. A reseller's own name and colours are left alone."""
    from .models import Setting
    n = 0
    for row in db.scalars(select(Setting).where(Setting.key == "branding")):
        v = dict(row.value or {})
        if v.get("product_name") in LEGACY_NAMES or v.get("short_name") in LEGACY_NAMES:
            v.update({k: settings_store.DEFAULTS["branding"][k] for k in ("product_name", "short_name", "descriptor", "tagline", "powered_by")})
            if v.get("primary_color") in (None, "", "#1d4ed8"):
                v["primary_color"] = settings_store.DEFAULTS["branding"]["primary_color"]
            row.value, n = v, n + 1
    return n


HEADSET = ('<svg class="bico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
           '<path d="M4 14v-3a8 8 0 0 1 16 0v3"/><path d="M4 14a2 2 0 0 1 2-2h1v6H6a2 2 0 0 1-2-2z"/><path d="M20 14a2 2 0 0 0-2-2h-1v6h1a2 2 0 0 0 2-2z"/>'
           '<path d="M18 18v.5a2.5 2.5 0 0 1-2.5 2.5H13"/></svg>')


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
 day:function(s,o){if(!s)return '–';var x=new Date(String(s).slice(0,10)+'T12:00:00Z');return isNaN(x)?s:new Intl.DateTimeFormat('en-GB',Object.assign({timeZone:'UTC'},o||{day:'numeric',month:'short',year:'numeric'})).format(x)},
 left:function(v,now){var x=d(v);if(!x)return '';var s=Math.round((x-(now||Date.now()))/1000),a=Math.abs(s),h=Math.floor(a/3600),m=Math.floor(a%3600/60),q=a%60;
  var t=(h?h+' h ':'')+(h||m?(h?String(m).padStart(2,'0'):m)+' min ':'')+String(q).padStart(2,'0')+' s';return s<0?'overdue by '+t:'in '+t},
 zones:function(v){var x=d(v);if(!x)return '';var me=Intl.DateTimeFormat().resolvedOptions().timeZone||'UTC';
  function z(tz){var p={};new Intl.DateTimeFormat('en-CA',{timeZone:tz,hourCycle:'h23',year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',timeZoneName:'shortOffset'}).formatToParts(x).forEach(function(q){p[q.type]=q.value});return p.year+'-'+p.month+'-'+p.day+' '+p.hour+':'+p.minute+' '+tz+' ('+(tz==='UTC'?'GMT':(p.timeZoneName||'GMT').replace(/^GMT$/,'GMT+00:00'))+')'}
  return [z(me)+' your browser',me===Z?'':z(Z)+' organisation',z('UTC').replace(' UTC (',' GMT (')].filter(Boolean).join(' · ')}};
// Live SLA countdowns (8.4.7): any element with data-due="<UTC ISO>" shows the time left, ticking every second, in real
// seconds (so the same everywhere); its tooltip gives the deadline in the browser's zone, the organisation's zone and UTC.
function tick(){document.querySelectorAll('[data-due]').forEach(function(e){var v=e.getAttribute('data-due');var t=window.ccTime.left(v);if(e.textContent!==t)e.textContent=t;
 var over=t.indexOf('overdue')===0;e.classList.toggle('cc-over',over);if(!e.title)e.title=window.ccTime.zones(v)})}
setInterval(tick,1000);
function h24(root){(root.querySelectorAll?root:document).querySelectorAll('input[type=time]').forEach(function(i){i.type='text';i.inputMode='numeric';i.maxLength=5;i.placeholder='HH:MM';i.pattern='([01][0-9]|2[0-3]):[0-5][0-9]';i.title='24-hour time, e.g. 17:45';i.classList.add('t24')})}
function start(){h24(document);tick();new MutationObserver(function(m){m.forEach(function(r){r.addedNodes.forEach(function(n){if(n.nodeType===1)h24(n)})})}).observe(document.body,{childList:true,subtree:true})}
document.readyState==='loading'?document.addEventListener('DOMContentLoaded',start):start();})();"""


def head_inject(db: Session) -> str:
    b = brand(db)
    c = b["color"]
    css = (f"<style>:root{{--brand:light-dark({c},color-mix(in srgb,{c} 80%,white));--tint:color-mix(in srgb,{c} 11%,transparent)}}"
           ".bsub{display:block;font-size:11px;font-weight:600;letter-spacing:.02em;color:var(--brand);margin:2px 0 2px}.side .bsub{color:inherit;font-size:14px;letter-spacing:0;margin-top:6px;opacity:.9}"
           ".brandbox img.blogo{max-width:170px;max-height:44px;display:block}"
           # 8.4.8: the section menu shows every entry (it was a small scroll box under the page links: only two showed)
           "aside #tabs{flex:0 0 auto!important;overflow:visible!important}</style>")
    return ("<link rel='stylesheet' href='/static/fonts/inter.css'>" + css
            + f"<script>{APPEAR_EARLY}</script><style>{APPEAR_CSS}</style><script>{APPEAR_UI}</script>")


_TITLE = re.compile(r"<title>.*?</title>", re.S)
_WM = re.compile(r'<div class="wm">[^<]*</div>')
_GFONT = re.compile(r"<link[^>]+fonts\.(googleapis|gstatic)\.com[^>]*>\s*")


def brand_markup(b: dict) -> str:
    e = _html.escape
    if b["logo"]:
        return f'<img class="blogo" src="{e(b["logo"])}" alt="{e(b["name"])}">'
    return f'<div class="wm">{HEADSET}{e(b["short"])}' + (f'<span class="bsub">{e(b["suffix"])}</span>' if b["suffix"] else "") + "</div>"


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
    if settings_store._row(db, "regional"):
        return None
    if db.query(User).count():
        sla = settings_store._row(db, "sla")
        old = ((sla.value if sla else {}).get("calendar") or {}).get("timezone")
        zone = old if old and valid_zone(old) else "Africa/Nairobi"
    else:
        zone = settings_store.DEFAULTS["regional"]["timezone"]
    db.add(Setting(tenant_id=settings_store.tenant_of(db, settings_store.TENANT), key="regional", value={"timezone": zone}, updated_by="upgrade-8.4"))
    db.commit()
    return zone


# ------------------------------------------------------------------ appearance (per person, per device)
# Theme (match device / light / dark), high contrast and text size. Applied in <head> before the page paints, so there
# is no flash. Pages define every colour with light-dark(), so forcing color-scheme is enough to switch the theme.
APPEAR_EARLY = r"""(function(){var a={};try{a=JSON.parse(localStorage.getItem('cc-appearance')||'{}')}catch(e){}
var h=document.documentElement;h.dataset.theme=a.theme||'system';h.dataset.contrast=a.contrast?'high':'normal';h.dataset.size=a.size||'m';})();"""

APPEAR_CSS = """
html[data-theme=light]{color-scheme:light}html[data-theme=dark]{color-scheme:dark}
html[data-contrast=high]{--ink:light-dark(#000,#fff);--mute:light-dark(#1f2937,#e5e7eb);--line:light-dark(#4b5563,#a3aab5);--bg:light-dark(#fff,#000);--panel:light-dark(#fff,#0b0b0c);--soft:light-dark(#eef0f3,#17181b)}
html[data-contrast=high] a{text-decoration:underline}
html[data-size=l] body{zoom:1.125}html[data-size=xl] body{zoom:1.25}
:focus-visible{outline:2px solid var(--brand,#1d4ed8);outline-offset:2px}
@media (prefers-reduced-motion:reduce){*{transition:none!important;animation:none!important;scroll-behavior:auto!important}}
.ccx-right{display:flex;align-items:center;gap:12px;margin-left:auto}
.ccx-btn{width:auto!important;margin:0!important;flex:none!important;display:inline-flex!important;align-items:center;gap:7px;font:inherit;font-size:13px;font-weight:600;min-height:36px;padding:6px 12px;border-radius:999px;border:1px solid var(--line,#d0d5dd);background:var(--panel,#fff);color:var(--ink,#111827);cursor:pointer}
.ccx-btn:hover{background:var(--soft,var(--bg,#f4f6f9))}.ccx-btn svg{width:16px;height:16px;flex:none}
.ccx-btn.ccx-float{position:fixed!important;top:14px!important;right:calc(16px + var(--ccphone-w,0px))!important;left:auto!important;z-index:50}[dir=rtl] .ccx-float{right:auto!important;left:16px!important}
.ccx-pop{font-family:Inter,system-ui,-apple-system,'Segoe UI',sans-serif;line-height:1.45;position:fixed;z-index:2147483100;width:300px;max-width:calc(100vw - 24px);box-sizing:border-box;background:var(--panel,#fff);color:var(--ink,#111827);border:1px solid var(--line,#d0d5dd);border-radius:12px;box-shadow:0 12px 32px rgba(0,0,0,.22);padding:16px;font-size:13.5px}
.ccx-pop[hidden]{display:none}.ccx-pop h2{font-size:15px;margin:0 0 12px}.ccx-pop fieldset{border:0;padding:0;margin:0 0 14px}
.ccx-pop legend{font-size:12px;font-weight:600;color:var(--mute,#5d6573);margin-bottom:6px;padding:0;text-transform:uppercase;letter-spacing:.04em}
.ccx-seg{display:grid;grid-auto-flow:column;grid-auto-columns:1fr;border:1px solid var(--line,#d0d5dd);border-radius:10px;overflow:hidden}
.ccx-seg label{position:relative;display:flex;flex-direction:column;align-items:center;gap:3px;padding:8px 4px;cursor:pointer;font-size:12.5px;text-align:center;border-left:1px solid var(--line,#d0d5dd)}
.ccx-seg label:first-child{border-left:0}.ccx-seg input{position:absolute;opacity:0;pointer-events:none}
.ccx-seg label:has(input:checked){background:color-mix(in srgb,var(--brand,#1d4ed8) 14%,transparent);color:var(--ink,#111827);font-weight:600;box-shadow:inset 0 0 0 2px var(--brand,#1d4ed8)}
.ccx-seg label:has(input:focus-visible){outline:2px solid var(--brand,#1d4ed8);outline-offset:-4px}
.ccx-seg svg{width:18px;height:18px}
.ccx-pop .ccx-row{display:flex!important;flex-direction:row!important;align-items:center;justify-content:space-between;gap:12px;padding:10px 0 4px;margin:0;border-top:1px solid var(--line,#e2e6ec);color:var(--ink,#111827);font-size:13.5px;font-weight:600}.ccx-pop .ccx-row small{font-weight:400}
.ccx-pop .ccx-row input{width:20px!important;height:20px!important;min-height:0!important;margin:0!important;padding:0!important;flex:none;accent-color:var(--brand,#1d4ed8)}.ccx-pop .ccx-seg label{margin:0!important;color:var(--ink,#111827)}
.ccx-note{font-size:12px;color:var(--mute,#5d6573);margin:8px 0 0}
"""

_I = {"sun": "<svg viewBox='0 0 24 24' fill='none' stroke='currentColor' stroke-width='2' stroke-linecap='round' aria-hidden='true'><circle cx='12' cy='12' r='4'/><path d='M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4'/></svg>",
      "moon": "<svg viewBox='0 0 24 24' fill='none' stroke='currentColor' stroke-width='2' stroke-linecap='round' stroke-linejoin='round' aria-hidden='true'><path d='M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z'/></svg>",
      "auto": "<svg viewBox='0 0 24 24' fill='none' stroke='currentColor' stroke-width='2' stroke-linecap='round' stroke-linejoin='round' aria-hidden='true'><rect x='3' y='4' width='18' height='12' rx='2'/><path d='M8 20h8M12 16v4'/></svg>",
      "paint": "<svg viewBox='0 0 24 24' fill='none' stroke='currentColor' stroke-width='2' stroke-linecap='round' stroke-linejoin='round' aria-hidden='true'><circle cx='12' cy='12' r='9'/><path d='M12 3v18M12 3a9 9 0 0 1 0 18' fill='currentColor' fill-opacity='.9'/></svg>"}

APPEAR_UI = r"""(function(){var K='cc-appearance',h=document.documentElement;
function load(){try{return JSON.parse(localStorage.getItem(K)||'{}')}catch(e){return{}}}
function save(a){try{localStorage.setItem(K,JSON.stringify(a))}catch(e){}apply(a)}
function apply(a){h.dataset.theme=a.theme||'system';h.dataset.contrast=a.contrast?'high':'normal';h.dataset.size=a.size||'m'}
var I=__ICONS__;
function build(){if(document.getElementById('ccxBtn'))return;var a=load();
 var b=document.createElement('button');b.type='button';b.id='ccxBtn';b.className='ccx-btn';b.setAttribute('aria-haspopup','dialog');b.setAttribute('aria-expanded','false');b.setAttribute('aria-controls','ccxPop');b.title='Appearance: theme, contrast, text size';b.innerHTML=I.paint+'<span>Appearance</span>';
 var p=document.createElement('div');p.id='ccxPop';p.className='ccx-pop';p.hidden=true;p.setAttribute('role','dialog');p.setAttribute('aria-label','Appearance');
 function seg(name,opts,cur){return '<div class="ccx-seg">'+opts.map(function(o){return '<label>'+(o[2]||'')+'<input type="radio" name="'+name+'" value="'+o[0]+'"'+(o[0]===cur?' checked':'')+'>'+o[1]+'</label>'}).join('')+'</div>'}
 p.innerHTML='<h2>Appearance</h2><fieldset><legend>Theme</legend>'+seg('ccxTheme',[['system','Match device',I.auto],['light','Light',I.sun],['dark','Dark',I.moon]],a.theme||'system')+'</fieldset>'
  +'<fieldset><legend>Text size</legend>'+seg('ccxSize',[['m','Standard'],['l','Large'],['xl','Larger']],a.size||'m')+'</fieldset>'
  +'<label class="ccx-row"><span>High contrast<br><small class="ccx-note" style="margin:0">Stronger text and borders</small></span><input type="checkbox" id="ccxContrast"'+(a.contrast?' checked':'')+'></label>'
  +'<p class="ccx-note">Saved on this device for you. "Match device" follows your computer\'s light or dark setting.</p>';
 document.documentElement.appendChild(p);   /* outside <body>, so text-size zoom doesn't move it off screen */
 var bar=document.querySelector('.topbar');
 if(bar){if(bar.children.length>1){var last=bar.lastElementChild,g=document.createElement('div');g.className='ccx-right';bar.appendChild(g);g.appendChild(last);g.appendChild(b)}else{var g2=document.createElement('div');g2.className='ccx-right';g2.appendChild(b);bar.appendChild(g2)}}
 else{b.classList.add('ccx-float');document.body.appendChild(b)}
 function place(){var r=b.getBoundingClientRect(),w=Math.min(300,window.innerWidth-24);p.style.top=(r.bottom+8)+'px';p.style.left=Math.max(12,Math.min(r.right-w,window.innerWidth-w-12))+'px'}
 function open(){place();p.hidden=false;b.setAttribute('aria-expanded','true');var c=p.querySelector('input:checked');if(c)c.focus()}
 function close(f){p.hidden=true;b.setAttribute('aria-expanded','false');if(f)b.focus()}
 b.addEventListener('click',function(){p.hidden?open():close()});
 document.addEventListener('keydown',function(e){if(e.key==='Escape'&&!p.hidden)close(true)});
 document.addEventListener('mousedown',function(e){if(!p.hidden&&!p.contains(e.target)&&!b.contains(e.target))close()});
 window.addEventListener('resize',function(){if(!p.hidden)place()});window.addEventListener('scroll',function(){if(!p.hidden)place()},true);
 p.addEventListener('change',function(){var t=p.querySelector('input[name=ccxTheme]:checked'),s=p.querySelector('input[name=ccxSize]:checked');save({theme:t?t.value:'system',size:s?s.value:'m',contrast:document.getElementById('ccxContrast').checked})});
}
window.addEventListener('storage',function(e){if(e.key===K)apply(load())});
document.readyState==='loading'?document.addEventListener('DOMContentLoaded',build):build();})();""".replace("__ICONS__", json.dumps(_I))
