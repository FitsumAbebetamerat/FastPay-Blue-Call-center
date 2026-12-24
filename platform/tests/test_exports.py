"""8.4.7: CSV, branded Excel and branded PDF exports (logo, colours, language, time zone, KPIs); CDR and ticket reports."""
import io
import os

os.environ.setdefault("CC_DATABASE_URL", "sqlite:///./test_cc.db")
os.environ["CC_DEMO_PASSWORD"] = "Test#Pass1"
os.environ["CC_ADAPTER_URL"] = "http://adapter.test"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import db as dbm  # noqa: E402
from app import exports, settings_store  # noqa: E402
from app.main import app  # noqa: E402

H = {"X-Requested-With": "cc-web"}
PNG = ("data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")


@pytest.fixture(scope="module", autouse=True)
def started():
    with TestClient(app):
        pass


def login(user):
    c = TestClient(app)
    r = c.post("/login", data={"username": user, "password": "Test#Pass1"}, headers=H, follow_redirects=False)
    assert r.status_code in (302, 303)
    return c


def test_excel_and_pdf_are_branded_and_localised():
    with dbm.system_session("fastpay") as db:
        settings_store.put(db, "branding", {"product_name": "Acme Voice Desk", "short_name": "Acme Voice", "primary_color": "#7c3aed",
                                            "accent_color": "#0f766e", "logo_data": PNG}, "t")
        settings_store.put(db, "regional", {"timezone": "Africa/Addis_Ababa", "currency": "ETB"}, "t")
        db.commit()
    m = login("manager")
    for rid in ("cc_daily", "cdr", "tickets"):
        x = m.get(f"/api/reports/{rid}.xlsx", params={"days": 30})
        assert x.status_code == 200 and x.headers["content-type"].startswith("application/vnd.openxmlformats")
        assert x.headers["content-disposition"].startswith('attachment; filename="Acme-Voice_')
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(x.content))
        ws = wb.active
        texts = [str(c.value) for row in ws.iter_rows(max_row=12) for c in row if c.value is not None]
        assert "Acme Voice Desk" in texts and any("Africa/Addis_Ababa (UTC+03:00)" in t for t in texts)
        fills = {c.fill.fgColor.rgb for row in ws.iter_rows(max_row=14) for c in row if c.fill and c.fill.fill_type == "solid"}
        assert any(str(f).endswith("7C3AED") for f in fills) and len(ws._images) == 1          # brand colour header, logo
        p = m.get(f"/api/reports/{rid}.pdf", params={"days": 30})
        assert p.status_code == 200 and p.content[:5] == b"%PDF-" and len(p.content) > 3000
        c = m.get(f"/api/reports/{rid}.csv", params={"days": 30})
        assert c.status_code == 200 and c.text.startswith("\ufeff")
    assert login("agent").get("/api/reports/cdr.pdf").status_code == 403
    with dbm.system_session("fastpay") as db:          # leave branding as other tests expect it
        settings_store.put(db, "branding", {k: v for k, v in settings_store.DEFAULTS["branding"].items()}, "t")
        settings_store.put(db, "regional", {"timezone": "Africa/Addis_Ababa", "currency": "USD"}, "t")
        db.commit()


def test_pdf_in_amharic_and_arabic_and_excel_right_to_left():
    result = {"columns": [{"key": "a", "label": "Calls", "type": "int"}, {"key": "b", "label": "Customer", "type": "text"}],
              "rows": [{"a": 3, "b": "ሰላም ዓለም"}, {"a": 4, "b": "مرحبا بالعالم"}, {"a": 5, "b": "=HYPERLINK(\"x\")"}], "summary": {"Calls": 12}}
    with dbm.system_session("fastpay") as db:
        m = exports.meta_for(db, None, "Daily calls and handling", {"days": 7})
    for lang in ("am", "ar", "sw"):
        mm = {**m, "lang": lang, "dir": "rtl" if lang == "ar" else "ltr"}
        pdf = exports.to_pdf(result, mm)
        assert pdf[:5] == b"%PDF-"
        fonts = pdf.count(b"NotoSansEthiopic") + pdf.count(b"NotoSansArabic")
        assert fonts >= 2                                     # Ethiopic and Arabic text drawn with fonts that have those letters
    from openpyxl import load_workbook
    ws = load_workbook(io.BytesIO(exports.to_xlsx(result, {**m, "lang": "ar", "dir": "rtl"}))).active
    assert ws.sheet_view.rightToLeft
    assert any(str(c.value).startswith("'=HYPERLINK") for row in ws.iter_rows() for c in row)   # no formula injection
