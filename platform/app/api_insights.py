"""8.7: Analytics page API: the dashboard's figures, and an Excel workbook of the same figures."""
from __future__ import annotations

import io
from datetime import date, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import insights, regional
from .db import get_db
from .models import Call, User
from .security import audit, require

router = APIRouter(prefix="/api")
SEE = require("supervisor", "manager", "admin", "compliance")


def _period(db: Session, day_from: str | None, day_to: str | None, preset: str | None) -> tuple[date, date]:
    today = regional.local_today(regional.tz(db))
    presets = {"today": (today, today), "yesterday": (today - timedelta(days=1), today - timedelta(days=1)),
               "7d": (today - timedelta(days=6), today), "30d": (today - timedelta(days=29), today), "90d": (today - timedelta(days=89), today),
               "mtd": (today.replace(day=1), today)}
    if preset in presets:
        return presets[preset]
    try:
        d0 = date.fromisoformat(day_from) if day_from else today - timedelta(days=6)
        d1 = date.fromisoformat(day_to) if day_to else today
    except ValueError:
        raise HTTPException(422, "Dates look like 2026-12-29.")
    if d1 < d0:
        raise HTTPException(422, "The 'to' date is before the 'from' date.")
    if (d1 - d0).days > 366:
        raise HTTPException(422, "Choose at most one year at a time.")
    return d0, d1


@router.get("/analytics")
def analytics(preset: str | None = "7d", day_from: str | None = None, day_to: str | None = None, queue: str = "", team: str = "", language: str = "",
              user: User = Depends(SEE), db: Session = Depends(get_db)):
    d0, d1 = _period(db, day_from, day_to, None if day_from else preset)
    return insights.build(db, d0, d1, {k: v for k, v in (("queue", queue), ("team", team), ("language", language)) if v})


@router.get("/analytics/filters")
def filters(user: User = Depends(SEE), db: Session = Depends(get_db)):
    queues = sorted({q for (q,) in db.execute(select(Call.queue).distinct()) if q and q != "Outbound"})
    langs = sorted({q for (q,) in db.execute(select(Call.language).distinct()) if q})
    teams = sorted({t for (t,) in db.execute(select(User.team).distinct()) if t})
    return {"queues": queues, "languages": langs, "teams": teams}


@router.get("/analytics.xlsx")
def workbook(request: Request, preset: str | None = "7d", day_from: str | None = None, day_to: str | None = None, queue: str = "", team: str = "", language: str = "",
             user: User = Depends(SEE), db: Session = Depends(get_db)):
    from openpyxl import Workbook
    from openpyxl.styles import Font
    d0, d1 = _period(db, day_from, day_to, None if day_from else preset)
    a = insights.build(db, d0, d1, {k: v for k, v in (("queue", queue), ("team", team), ("language", language)) if v})
    wb = Workbook()
    ws = wb.active
    ws.title = "Summary"
    brand = regional.brand(db)
    ws.append([f"{brand['name']} analytics", f"{a['from']} to {a['to']}", f"compared with {a['prev_from']} to {a['prev_to']}"])
    ws.append([])
    ws.append(["Measure", "This period", "Period before"])
    names = {"offered": "Calls offered", "answered": "Answered by people", "ai": "Handled by AI", "abandoned": "Abandoned", "abandon_rate": "Abandon %",
             "sl": "Service level %", "asa_s": "Average speed of answer (s)", "aht_s": "Average handle time (s)", "avg_abandon_s": "Average time before hanging up (s)",
             "longest_wait_s": "Longest wait (s)", "fcr": "Resolved first time %", "csat": "Satisfaction (1-5)", "csat_n": "Satisfaction answers",
             "containment": "AI containment %", "callbacks": "Call-backs booked", "callbacks_done": "Call-backs done", "outbound": "Outgoing calls",
             "outbound_connected": "Outgoing calls connected"}
    for k, n in names.items():
        ws.append([n, a["kpis"].get(k), a["prev"].get(k)])
    for title, rows in (("Trend", a["trend"]), ("Queues", [{k: v for k, v in q.items() if k != "spark"} for q in a["queues"]]), ("People", a["people"]),
                        ("Reasons", a["reasons"]), ("Wrap-ups", a["wrap_ups"]), ("Channels", a["channels"]), ("Weekday x hour", a["heatmap"]),
                        ("Journey", a["journey"])):
        s = wb.create_sheet(title[:31])
        if rows:
            s.append(list(rows[0].keys()))
            for r in rows:
                s.append([r.get(k) for k in rows[0]])
    w = wb.create_sheet("Waits")
    w.append(["Wait", "Answered", "Hung up"])
    for i, b in enumerate(a["waits"]["buckets"]):
        w.append([b, a["waits"]["answered"][i], a["waits"]["abandoned"][i]])
    for s in wb.worksheets:
        for c in s[1 if s.title != "Summary" else 3]:
            c.font = Font(bold=True)
    buf = io.BytesIO()
    wb.save(buf)
    audit(db, user, "report_exported", "analytics", f"{a['from']}..{a['to']} xlsx", request.client.host if request.client else None)
    db.commit()
    name = f"{brand['short'].replace(' ', '-')}_analytics_{a['from']}_{a['to']}.xlsx"
    return Response(buf.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})
