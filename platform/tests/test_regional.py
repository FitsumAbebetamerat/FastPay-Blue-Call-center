"""Phase 2 (v8.4): product name everywhere, configurable time zone (IANA, DST), 24-hour times, System settings access."""
import os
import re

os.environ.setdefault("CC_DATABASE_URL", "sqlite:///./test_cc.db")
os.environ["CC_DEMO_PASSWORD"] = "Test#Pass1"
os.environ["CC_ADAPTER_URL"] = "http://adapter.test"

from datetime import date, datetime  # noqa: E402
from zoneinfo import ZoneInfo  # noqa: E402

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import settings_store
from app import db as dbm  # noqa: E402
from app import pbx, regional  # noqa: E402
from app.main import app  # noqa: E402
from app.models import AuditLog, Call, Setting  # noqa: E402

H = {"X-Requested-With": "cc-web"}
PRODUCT = "FastPay Blue CC VoIP Phone System"
PAGES = {"agent": ["/agent", "/phone", "/knowledge", "/account"], "supervisor": ["/supervisor", "/agent", "/manager", "/ivr"],
         "manager": ["/manager", "/supervisor", "/pbx", "/ivr"], "compliance": ["/compliance", "/manager"], "admin": ["/admin", "/staff", "/pbx", "/settings"]}


@pytest.fixture(scope="module")
def server():
    with TestClient(app) as c:
        yield c


def login(user):
    c = TestClient(app)
    r = c.post("/login", data={"username": user, "password": "Test#Pass1"}, headers=H, follow_redirects=False)
    assert r.status_code in (302, 303), r.text
    return c


def set_zone(name):
    assert login("admin").post("/api/system/regional", json={"value": {"timezone": name}}, headers=H).status_code == 200


# ------------------------------------------------------------------ 1. product name
def test_product_name_on_every_page_and_no_old_title(server):
    r = TestClient(app).get("/login")
    assert f"<title>Sign in · {PRODUCT}</title>" in r.text and "FastPAY" not in r.text
    for role, pages in PAGES.items():
        c = login(role)
        for p in pages:
            html = c.get(p).text
            assert re.search(rf"<title>[^<]+ · {PRODUCT}</title>", html), (role, p)
            assert "FastPAY" not in html and "FastPay Contact Center" not in html, (role, p)
            assert "fonts.googleapis.com" not in html, (role, p)                 # font is self-hosted
    assert TestClient(app).get("/static/fonts/inter.css").status_code == 200


def test_branding_is_configurable_and_validated(server):
    adm = login("admin")
    bad = [{"primary_color": "blue"}, {"short_name": "Other"}, {"logo_data": "data:image/svg+xml;base64,PHN2Zz48c2NyaXB0Pjwvc2NyaXB0Pjwvc3ZnPg=="},
           {"logo_data": "data:text/html;base64,PGI+"}, {"nope": "x"}]
    for v in bad:
        assert adm.post("/api/system/branding", json={"value": v}, headers=H).status_code == 422, v
    assert login("manager").post("/api/system/branding", json={"value": {"primary_color": "#000000"}}, headers=H).status_code == 403
    r = adm.post("/api/system/branding", json={"value": {"product_name": "Acme Voice Contact Suite", "short_name": "Acme Voice", "primary_color": "#0f766e"}}, headers=H)
    assert r.status_code == 200 and r.json()["brand"]["suffix"] == "Contact Suite"
    html = login("agent").get("/phone").text
    assert "<title>My phone · Acme Voice Contact Suite</title>" in html and "--brand:light-dark(#0f766e," in html
    assert adm.post("/api/system/branding", json={"value": {"product_name": PRODUCT, "short_name": "FastPay Blue", "primary_color": "#1d4ed8"}}, headers=H).status_code == 200
    with dbm._Session() as db:
        assert db.query(AuditLog).filter(AuditLog.action == "setting_changed", AuditLog.target == "branding").count() >= 2


# ------------------------------------------------------------------ 2. time zone
def test_time_zone_setting_admin_only_and_iana(server):
    assert login("agent").get("/settings").status_code == 403
    assert login("manager").get("/settings").status_code == 403
    assert login("agent").post("/api/system/regional", json={"value": {"timezone": "UTC"}}, headers=H).status_code == 403
    adm = login("admin")
    assert adm.get("/settings").status_code == 200
    assert adm.post("/api/system/regional", json={"value": {"timezone": "GMT+3"}}, headers=H).status_code == 422
    assert adm.post("/api/system/regional", json={"value": {"timezone": "Mars/Olympus"}}, headers=H).status_code == 422
    r = adm.get("/api/system/regional").json()
    assert "Africa/Addis_Ababa" in r["zones"] and "Africa/Nairobi" in r["zones"] and "America/New_York" in r["zones"]
    set_zone("Africa/Addis_Ababa")
    r = adm.get("/api/system/regional").json()
    assert r["timezone"] == "Africa/Addis_Ababa" and r["utc_offset"] == "+0300" and r["time_format"] == "24h"
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2} ([01]\d|2[0-3]):[0-5]\d:[0-5]\d", r["now_local"])


def test_pages_get_the_zone_and_24h_formatter(server):
    set_zone("Africa/Addis_Ababa")
    html = login("agent").get("/agent").text
    assert '"tz": "Africa/Addis_Ababa"' in html
    assert "window.ccTime" in html and "hourCycle:'h23'" in html and "input[type=time]" in html   # 24-hour everywhere, pickers too


def test_reports_show_local_24h_times_with_the_zone(server):
    with dbm._Session() as db:
        db.add(Call(started_at=datetime(2026, 12, 20, 14, 45), language="English", queue="CS-English", intent="Test zone", handled_by="ai", wait_s=0, handle_s=60))
        db.commit()
    set_zone("Africa/Addis_Ababa")
    r = login("manager").get("/api/reports/cc_ai_review?from=2026-12-20&to=2026-12-20").json()
    label = next(c["label"] for c in r["columns"] if c["key"] == "time")
    assert label == "Time (Africa/Addis_Ababa)"
    times = [row["time"] for row in r["rows"] if row.get("intent") == "Test zone"]
    assert times == ["2026-12-20 17:45"]                                           # 14:45 UTC = 17:45 in Addis Ababa, 24-hour
    set_zone("America/New_York")
    r = login("manager").get("/api/reports/cc_ai_review?from=2026-12-20&to=2026-12-20").json()
    assert [row["time"] for row in r["rows"] if row.get("intent") == "Test zone"] == ["2026-12-20 09:45"]
    set_zone("Africa/Addis_Ababa")


def test_local_days_and_daylight_saving():
    ny = ZoneInfo("America/New_York")
    a, b = regional.utc_bounds(date(2026, 3, 8), date(2026, 3, 8), ny)       # DST starts: a 23-hour day
    assert a == datetime(2026, 3, 8, 5, 0) and (b - a).total_seconds() < 23 * 3600
    a, b = regional.utc_bounds(date(2026, 11, 1), date(2026, 11, 1), ny)     # DST ends: a 25-hour day
    assert a == datetime(2026, 11, 1, 4, 0) and (b - a).total_seconds() > 24.9 * 3600
    assert regional.fmt_dt(datetime(2026, 7, 1, 21, 5), ny) == "2026-07-01 17:05"   # summer: UTC-4
    assert regional.fmt_dt(datetime(2026, 1, 1, 21, 5), ny) == "2026-01-01 16:05"   # winter: UTC-5
    addis = ZoneInfo("Africa/Addis_Ababa")
    assert regional.local_today(addis, datetime(2026, 12, 23, 22, 30)) == date(2026, 12, 24)   # 01:30 next day locally


def test_business_hours_follow_the_system_zone(server):
    set_zone("Africa/Addis_Ababa")
    with dbm._Session() as db:
        d = pbx.generate(db)["fastpay_dialplan.conf"]
    assert re.search(r"GotoIfTime\(\d\d:\d\d-\d\d:\d\d,mon,\*,\*,Africa/Addis_Ababa\?open\)", d)
    assert login("manager").get("/api/pbx").json()["calendar"]["timezone"] == "Africa/Addis_Ababa"


def test_upgrade_keeps_the_old_business_hours_zone(server):
    with dbm._Session() as db:
        row = settings_store._row(db, "regional")
        saved = dict(row.value) if row else None
        if row:
            db.delete(row)
        sla = settings_store._row(db, "sla")
        old_sla = dict(sla.value) if sla else None
        if sla:
            sla.value = {**sla.value, "calendar": {**sla.value.get("calendar", {}), "timezone": "Africa/Nairobi"}}
        else:
            db.add(Setting(key="sla", value={"calendar": {"timezone": "Africa/Nairobi"}}, updated_by="test"))
        db.commit()
        assert regional.tz_name(db) == "Africa/Nairobi"          # an upgraded install keeps its zone until an admin sets one
        sla = settings_store._row(db, "sla")
        if old_sla is None:
            db.delete(sla)
        else:
            sla.value = old_sla
        if saved:
            db.add(Setting(key="regional", value=saved, updated_by="test"))
        db.commit()


def test_upgrade_without_saved_hours_stays_on_nairobi(server):
    """Pre-8.4 installs that never saved business hours used Africa/Nairobi by default: they must not jump to UTC."""
    with dbm._Session() as db:
        saved = settings_store._row(db, "regional")
        keep = dict(saved.value)
        db.delete(saved)
        sla = settings_store._row(db, "sla")
        old_sla = dict(sla.value) if sla else None
        if sla:
            db.delete(sla)
        db.commit()
        assert regional.settle_zone(db) == "Africa/Nairobi"
        assert regional.tz_name(db) == "Africa/Nairobi"
        assert regional.settle_zone(db) is None                      # written once, never again
        settings_store._row(db, "regional").value = keep
        if old_sla is not None:
            db.add(Setting(key="sla", value=old_sla, updated_by="test"))
        db.commit()


def test_appearance_menu_on_every_page(server):
    """8.4.1: theme (match device / light / dark), text size and high contrast on every page, applied before paint."""
    pages = [TestClient(app).get("/login").text] + [login(r).get(p).text for r, ps in PAGES.items() for p in ps[:2]]
    for html in pages:
        head = html.split("</head>")[0]
        assert "cc-appearance" in head and "dataset.theme" in head          # early script in <head>: no flash of the wrong theme
        assert "html[data-theme=dark]{color-scheme:dark}" in head
        assert "html[data-contrast=high]" in head and "html[data-size=l] body{zoom:1.125}" in head
        assert "Match device" in html and "High contrast" in html
        assert "color-mix(in srgb,#1d4ed8 11%,transparent)" in head           # brand tint works on dark backgrounds
