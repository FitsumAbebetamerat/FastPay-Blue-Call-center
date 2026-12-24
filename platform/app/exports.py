"""Report exports (8.4.7): CSV, branded Excel (.xlsx) and branded PDF.

Excel and PDF carry the tenant's logo, product name and colours, the report title and filters in the person's language, the
time it was made in the tenant's time zone (with its UTC offset), the summary figures as KPI boxes, then the rows. Times in
rows are already in the tenant's zone (regional.localize_result). CSV stays plain data for other systems.
Fonts for PDFs: Noto Sans (Latin), Noto Sans Ethiopic (Amharic, Tigrinya), Noto Sans Arabic (shaped, right to left); OFL.
"""
from __future__ import annotations

import base64
import io
import re
from datetime import datetime
from pathlib import Path

from . import i18n

FONTS = Path(__file__).resolve().parent / "fonts"
ETHIOPIC = re.compile(r"[\u1200-\u139F\u2D80-\u2DDF]")
ARABIC = re.compile(r"[\u0600-\u06FF\u0750-\u077F\uFB50-\uFDFF\uFE70-\uFEFF]")


def meta_for(db, user, title: str, params: dict) -> dict:
    from . import regional, settings_store
    zone = regional.tz(db)
    now = datetime.utcnow()
    local = now.replace(tzinfo=__import__("zoneinfo").ZoneInfo("UTC")).astimezone(zone)
    lang = i18n.lang_of(db, user)
    off = local.strftime("%z")
    return {"brand": regional.brand(db), "title": title, "lang": lang, "dir": i18n.LANGUAGES[lang]["dir"],
            "generated": f"{local:%Y-%m-%d %H:%M} {zone.key} (GMT{off[:3]}:{off[3:]})",
            "generated_utc": now.strftime("%Y-%m-%d %H:%M GMT"), "currency": settings_store.get(db, "regional").get("currency") or "USD",
            "params": {k: v for k, v in (params or {}).items() if not k.startswith("_") and v not in (None, "")},
            "by": f"{user.full_name} ({user.username})" if user is not None else "scheduled"}


def _t(s: str, m: dict) -> str:
    return i18n.t(s, m["lang"])


def _logo_bytes(data_url: str) -> tuple[bytes, str] | None:
    m = re.match(r"^data:image/(png|jpeg|jpg|webp);base64,(.+)$", data_url or "")
    if not m:
        return None                                   # SVG logos: the product name is printed instead
    return base64.b64decode(m.group(2)), m.group(1)


def _val(v, typ: str):
    if v is None:
        return ""
    if typ in ("int",):
        try:
            return int(v)
        except (TypeError, ValueError):
            return v
    if typ in ("num", "money", "pct"):
        try:
            return float(v)
        except (TypeError, ValueError):
            return v
    s = str(v)
    if s[:1] in ("=", "+", "-", "@") and typ == "text":
        s = "'" + s                                  # no formula injection in spreadsheets
    return s


# ------------------------------------------------------------------ Excel
def to_xlsx(result: dict, m: dict) -> bytes:
    from openpyxl import Workbook
    from openpyxl.drawing.image import Image as XLImage
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    b = m["brand"]
    color, accent = b["color"].lstrip("#").upper(), b["accent"].lstrip("#").upper()
    wb = Workbook()
    ws = wb.active
    ws.title = re.sub(r"[\[\]\*\?/\\:]", " ", _t(m["title"], m))[:31] or "Report"
    if m["dir"] == "rtl":
        ws.sheet_view.rightToLeft = True
    cols = result["columns"]
    width = max(4, len(cols))
    row = 1
    logo = _logo_bytes(b.get("logo") or "")
    if logo:
        try:
            img = XLImage(io.BytesIO(logo[0]))
            ratio = 48 / max(1, img.height)
            img.height, img.width = 48, int(img.width * ratio)
            ws.add_image(img, "A1")
            ws.row_dimensions[1].height = 40
            row = 3
        except Exception:  # noqa: BLE001 - an unreadable logo never stops an export
            row = 1
    ws.cell(row, 1, b["name"]).font = Font(bold=True, size=14, color=color)
    ws.cell(row + 1, 1, _t(m["title"], m)).font = Font(bold=True, size=18)
    ws.cell(row + 2, 1, f"{_t('Generated', m)}: {m['generated']} · {m['generated_utc']} · {m['by']}").font = Font(size=10, color="5D6573")
    if m["params"]:
        ws.cell(row + 3, 1, " · ".join(f"{_t(k.replace('_', ' ').capitalize(), m)}: {v}" for k, v in m["params"].items())).font = Font(size=10, color="5D6573")
    row += 5
    summary = result.get("summary") or {}
    if summary:
        c = 1
        for k, v in summary.items():
            ws.cell(row, c, _t(k, m)).font = Font(size=9, color="FFFFFF", bold=True)
            ws.cell(row, c).fill = PatternFill("solid", fgColor=accent)
            ws.cell(row + 1, c, v).font = Font(size=16, bold=True, color=accent)
            c += 1
        row += 3
    head = row
    thin = Side(style="thin", color="E2E6EC")
    for j, col in enumerate(cols, 1):
        cell = ws.cell(head, j, _t(col["label"], m))
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor=color)
        cell.alignment = Alignment(vertical="center", wrap_text=True)
    for i, r in enumerate(result["rows"], 1):
        for j, col in enumerate(cols, 1):
            cell = ws.cell(head + i, j, _val(r.get(col["key"]), col.get("type", "text")))
            cell.border = Border(bottom=thin)
            if col.get("type") == "money":
                cell.number_format = f'#,##0.00 "{m["currency"]}"'
            elif col.get("type") == "pct":
                cell.number_format = '0.0"%"'
            elif col.get("type") in ("int",):
                cell.number_format = "#,##0"
            if i % 2 == 0:
                cell.fill = PatternFill("solid", fgColor="F5F7FA")
    for j, col in enumerate(cols, 1):
        longest = max([len(str(_t(col["label"], m)))] + [len(str(r.get(col["key"]) or "")) for r in result["rows"][:500]])
        ws.column_dimensions[get_column_letter(j)].width = min(60, max(10, longest + 2))
    ws.freeze_panes = ws.cell(head + 1, 1)
    if result["rows"]:
        ws.auto_filter.ref = f"A{head}:{get_column_letter(width if len(cols) >= width else len(cols))}{head + len(result['rows'])}"
    ws.oddFooter.center.text = f"{b['name']} · &P / &N"
    wb.properties.title, wb.properties.creator = _t(m["title"], m), b["name"]
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


# ------------------------------------------------------------------ PDF
_FONTS_DONE = False


def _fonts():
    global _FONTS_DONE
    if _FONTS_DONE:
        return
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    for name, f in (("Noto", "NotoSans-Regular"), ("Noto-Bold", "NotoSans-Bold"), ("NotoEth", "NotoSansEthiopic-Regular"),
                    ("NotoEth-Bold", "NotoSansEthiopic-Bold"), ("NotoAr", "NotoSansArabic-Regular"), ("NotoAr-Bold", "NotoSansArabic-Bold")):
        pdfmetrics.registerFont(TTFont(name, str(FONTS / f"{f}.ttf")))
    _FONTS_DONE = True


def _shape(text: str) -> tuple[str, str]:
    """(text ready to draw, font family) for one string: Arabic is shaped and put in visual order; Ethiopic gets its font."""
    s = str(text)
    if ARABIC.search(s):
        import arabic_reshaper
        from bidi.algorithm import get_display
        return get_display(arabic_reshaper.reshape(s)), "NotoAr"
    if ETHIOPIC.search(s):
        return s, "NotoEth"
    return s, "Noto"


def _p(text, style, bold=False):
    from reportlab.platypus import Paragraph
    from xml.sax.saxutils import escape
    s, fam = _shape(text)
    st = style.clone(style.name + fam + str(bold), fontName=fam + ("-Bold" if bold else ""))
    if fam == "NotoAr":
        from reportlab.lib.enums import TA_RIGHT
        st.alignment = TA_RIGHT
    return Paragraph(escape(s), st)


def to_pdf(result: dict, m: dict) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import Image, SimpleDocTemplate, Spacer, Table, TableStyle
    _fonts()
    b = m["brand"]
    brand, accent = colors.HexColor(b["color"]), colors.HexColor(b["accent"])
    cols = result["columns"]
    page = landscape(A4) if len(cols) > 5 else A4
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=page, leftMargin=14 * mm, rightMargin=14 * mm, topMargin=14 * mm, bottomMargin=16 * mm,
                            title=_t(m["title"], m), author=b["name"])
    base = ParagraphStyle("b", fontName="Noto", fontSize=8.5, leading=11)
    story = []
    logo = _logo_bytes(b.get("logo") or "")
    head = []
    if logo:
        try:
            img = Image(io.BytesIO(logo[0]))
            img.drawHeight, img.drawWidth = 12 * mm, 12 * mm * img.imageWidth / max(1, img.imageHeight)
            head.append(img)
        except Exception:  # noqa: BLE001
            pass
    head.append(_p(b["name"], ParagraphStyle("n", parent=base, fontSize=12, leading=15, textColor=brand), True))
    story.append(Table([head], hAlign="LEFT", style=[("VALIGN", (0, 0), (-1, -1), "MIDDLE")]))
    story += [Spacer(1, 3 * mm), _p(_t(m["title"], m), ParagraphStyle("t", parent=base, fontSize=17, leading=22), True),
              _p(f"{_t('Generated', m)}: {m['generated']} · {m['generated_utc']} · {m['by']}",
                 ParagraphStyle("g", parent=base, textColor=colors.HexColor("#5d6573")))]
    if m["params"]:
        story.append(_p(" · ".join(f"{_t(k.replace('_', ' ').capitalize(), m)}: {v}" for k, v in m["params"].items()),
                        ParagraphStyle("f", parent=base, textColor=colors.HexColor("#5d6573"))))
    story.append(Spacer(1, 5 * mm))
    summary = result.get("summary") or {}
    if summary:
        lab = ParagraphStyle("kl", parent=base, fontSize=7.5, textColor=colors.HexColor("#5d6573"))
        val = ParagraphStyle("kv", parent=base, fontSize=15, leading=19, textColor=accent)
        cells = [[_p(_t(k, m), lab), _p(f"{v:,}" if isinstance(v, (int, float)) else v, val, True)] for k, v in summary.items()]
        kt = Table([[Table([[c[0]], [c[1]]], style=[("LEFTPADDING", (0, 0), (-1, -1), 6)]) for c in cells]],
                   style=[("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#e2e6ec")), ("INNERGRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#e2e6ec")),
                          ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#f7f9fc"))], hAlign="LEFT")
        story += [kt, Spacer(1, 5 * mm)]
    hs = ParagraphStyle("h", parent=base, textColor=colors.white)
    data = [[_p(_t(c["label"], m), hs, True) for c in cols]]
    for r in result["rows"][:20000]:
        line = []
        for c in cols:
            v = r.get(c["key"])
            if v is None:
                s = ""
            elif c.get("type") == "money" and isinstance(v, (int, float)):
                s = f"{v:,.2f} {m['currency']}"
            elif c.get("type") == "pct" and isinstance(v, (int, float)):
                s = f"{v:.1f}%"
            elif isinstance(v, (int, float)):
                s = f"{v:,}"
            else:
                s = str(v)
            line.append(_p(s, base))
        data.append(line)
    if len(data) == 1:
        data.append([_p(_t("Nothing to show for these settings.", m), base)] + [""] * (len(cols) - 1))
    avail = page[0] - 28 * mm
    t = Table(data, repeatRows=1, colWidths=[avail / max(1, len(cols))] * len(cols))
    t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), brand), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                           ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f5f7fa")]),
                           ("LINEBELOW", (0, 0), (-1, -1), 0.25, colors.HexColor("#e2e6ec")),
                           ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3)]))
    story.append(t)
    if len(result["rows"]) > 20000:
        story.append(_p(_t("Only the first 20,000 rows are in the PDF. Download Excel or CSV for all of them.", m), base))

    def footer(canvas, d):
        canvas.saveState()
        canvas.setFont("Noto", 7.5)
        canvas.setFillColor(colors.HexColor("#5d6573"))
        canvas.drawString(14 * mm, 9 * mm, f"{b['name']} · {_shape(_t(m['title'], m))[0]}"[:120] if _shape(_t(m['title'], m))[1] == "Noto" else b["name"])
        canvas.drawRightString(page[0] - 14 * mm, 9 * mm, f"{d.page}")
        canvas.setStrokeColor(brand)
        canvas.setLineWidth(1.2)
        canvas.line(14 * mm, page[1] - 9 * mm, page[0] - 14 * mm, page[1] - 9 * mm)
        canvas.restoreState()
    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return buf.getvalue()


# ------------------------------------------------------------------ 8.4.8: reports with several sections (Call centre activity)
def sections_xlsx(result: dict, m: dict) -> bytes:
    """A workbook with a Summary sheet (header, KPI boxes, the first section) and one sheet per further section."""
    from openpyxl import load_workbook
    first = result["sections"][0]
    base = to_xlsx({"columns": first["columns"], "rows": first["rows"], "summary": result.get("summary")}, m)
    wb = load_workbook(io.BytesIO(base))
    from openpyxl.styles import Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    wb.active.title = re.sub(r"[\[\]\*\?/\\:]", " ", _t(first["title"], m))[:31]
    color = m["brand"]["color"].lstrip("#").upper()
    thin = Side(style="thin", color="E2E6EC")
    for sec in result["sections"][1:]:
        ws = wb.create_sheet(re.sub(r"[\[\]\*\?/\\:]", " ", _t(sec["title"], m))[:31])
        if m["dir"] == "rtl":
            ws.sheet_view.rightToLeft = True
        ws.cell(1, 1, _t(sec["title"], m)).font = Font(bold=True, size=14)
        ws.cell(2, 1, f"{_t(m['title'], m)} · {m['generated']}").font = Font(size=9, color="5D6573")
        head = 4
        for j, c in enumerate(sec["columns"], 1):
            cell = ws.cell(head, j, _t(c["label"], m))
            cell.font, cell.fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor=color)
        for i, r in enumerate(sec["rows"], 1):
            for j, c in enumerate(sec["columns"], 1):
                cell = ws.cell(head + i, j, _val(r.get(c["key"]), c.get("type", "text")))
                cell.border = Border(bottom=thin)
                if c.get("type") == "pct":
                    cell.number_format = '0.0"%"'
                elif c.get("type") == "money":
                    cell.number_format = f'#,##0.00 "{m["currency"]}"'
                if i % 2 == 0:
                    cell.fill = PatternFill("solid", fgColor="F5F7FA")
        for j, c in enumerate(sec["columns"], 1):
            longest = max([len(str(_t(c["label"], m)))] + [len(str(r.get(c["key"]) or "")) for r in sec["rows"][:500]])
            ws.column_dimensions[get_column_letter(j)].width = min(50, max(10, longest + 2))
        ws.freeze_panes = ws.cell(head + 1, 1)
        if sec["rows"]:
            ws.auto_filter.ref = f"A{head}:{get_column_letter(len(sec['columns']))}{head + len(sec['rows'])}"
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def sections_pdf(result: dict, m: dict, max_rows: int = 3000) -> bytes:
    """Header and KPI boxes once, then each section with its heading and table (landscape)."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import CondPageBreak, SimpleDocTemplate, Spacer, Table, TableStyle
    _fonts()
    b = m["brand"]
    brand, accent = colors.HexColor(b["color"]), colors.HexColor(b["accent"])
    page = landscape(A4)
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=page, leftMargin=14 * mm, rightMargin=14 * mm, topMargin=14 * mm, bottomMargin=16 * mm,
                            title=_t(m["title"], m), author=b["name"])
    base = ParagraphStyle("b", fontName="Noto", fontSize=8, leading=10.5)
    story = [_p(b["name"], ParagraphStyle("n", parent=base, fontSize=12, leading=15, textColor=brand), True), Spacer(1, 2 * mm),
             _p(_t(m["title"], m), ParagraphStyle("t", parent=base, fontSize=17, leading=22), True),
             _p(f"{_t('Generated', m)}: {m['generated']} · {m['generated_utc']} · {m['by']}", ParagraphStyle("g", parent=base, textColor=colors.HexColor("#5d6573")))]
    if m["params"]:
        story.append(_p(" · ".join(f"{_t(k.replace('_', ' ').capitalize(), m)}: {v}" for k, v in m["params"].items()),
                        ParagraphStyle("f", parent=base, textColor=colors.HexColor("#5d6573"))))
    story.append(Spacer(1, 4 * mm))
    summary = list((result.get("summary") or {}).items())
    if summary:
        lab = ParagraphStyle("kl", parent=base, fontSize=7, textColor=colors.HexColor("#5d6573"))
        val = ParagraphStyle("kv", parent=base, fontSize=13, leading=16, textColor=accent)
        per = 8
        for i in range(0, len(summary), per):
            chunk = summary[i:i + per]
            cells = [Table([[_p(_t(k, m), lab)], [_p(f"{v:,}" if isinstance(v, (int, float)) else str(v), val, True)]]) for k, v in chunk]
            cells += [""] * (per - len(cells))
            story += [Table([cells], colWidths=[(page[0] - 28 * mm) / per] * per,
                            style=[("BOX", (0, 0), (len(chunk) - 1, 0), 0.5, colors.HexColor("#e2e6ec")),
                                   ("INNERGRID", (0, 0), (len(chunk) - 1, 0), 0.5, colors.HexColor("#e2e6ec")),
                                   ("BACKGROUND", (0, 0), (len(chunk) - 1, 0), colors.HexColor("#f7f9fc"))]), Spacer(1, 2 * mm)]
    hs = ParagraphStyle("h", parent=base, textColor=colors.white)
    for sec in result["sections"]:
        cols = sec["columns"]
        story += [Spacer(1, 4 * mm), CondPageBreak(40 * mm), _p(_t(sec["title"], m), ParagraphStyle("s", parent=base, fontSize=12, leading=15, textColor=brand), True)]
        if sec.get("note"):
            story.append(_p(sec["note"], ParagraphStyle("sn", parent=base, textColor=colors.HexColor("#5d6573"))))
        story.append(Spacer(1, 1.5 * mm))
        data = [[_p(_t(c["label"], m), hs, True) for c in cols]]
        for r in sec["rows"][:max_rows]:
            line = []
            for c in cols:
                v = r.get(c["key"])
                s = "" if v is None else f"{v:.1f}%" if c.get("type") == "pct" and isinstance(v, (int, float)) else \
                    f"{v:,.2f} {m['currency']}" if c.get("type") == "money" and isinstance(v, (int, float)) else f"{v:,}" if isinstance(v, (int, float)) else str(v)
                line.append(_p(s, base))
            data.append(line)
        if len(data) == 1:
            data.append([_p(_t("Nothing to show for these settings.", m), base)] + [""] * (len(cols) - 1))
        t = Table(data, repeatRows=1, colWidths=[(page[0] - 28 * mm) / max(1, len(cols))] * len(cols))
        t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), brand), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                               ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f5f7fa")]),
                               ("LINEBELOW", (0, 0), (-1, -1), 0.25, colors.HexColor("#e2e6ec")),
                               ("TOPPADDING", (0, 0), (-1, -1), 2.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5)]))
        story.append(t)
        if len(sec["rows"]) > max_rows:
            story.append(_p(_t("Only the first rows are in the PDF. Download Excel or CSV for all of them.", m), base))

    def footer(canvas, d):
        canvas.saveState()
        canvas.setFont("Noto", 7.5)
        canvas.setFillColor(colors.HexColor("#5d6573"))
        canvas.drawString(14 * mm, 9 * mm, b["name"])
        canvas.drawRightString(page[0] - 14 * mm, 9 * mm, f"{d.page}")
        canvas.setStrokeColor(brand)
        canvas.setLineWidth(1.2)
        canvas.line(14 * mm, page[1] - 9 * mm, page[0] - 14 * mm, page[1] - 9 * mm)
        canvas.restoreState()
    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return buf.getvalue()


def sections_csv(result: dict) -> str:
    """All sections one after another (a title line, the header, the rows, a blank line)."""
    import csv
    buf = io.StringIO()
    w = csv.writer(buf)
    for k, v in (result.get("summary") or {}).items():
        w.writerow([k, v])
    w.writerow([])
    for sec in result["sections"]:
        w.writerow([sec["title"]])
        w.writerow([c["label"] for c in sec["columns"]])
        for r in sec["rows"]:
            row = []
            for c in sec["columns"]:
                s = "" if r.get(c["key"]) is None else str(r.get(c["key"]))
                row.append("'" + s if s[:1] in ("=", "+", "-", "@") and c.get("type", "text") == "text" else s)
            w.writerow(row)
        w.writerow([])
    return buf.getvalue()
