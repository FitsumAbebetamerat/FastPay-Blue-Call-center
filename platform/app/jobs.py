"""Background jobs, run by the separate `worker` service (python -m app.jobs) so web workers never run them twice.

  every 5 min  SLA escalations, scheduled reports
  hourly       AML monitoring, fraud detection
  daily        rescreen all customers, adverse media (when a provider is connected), KYC lifecycle, risk reassessment
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta

from sqlalchemy import select

from . import db as dbm
from .analytics import run_due_schedules
from .kyc import run_lifecycle
from .models import AuditLog, Customer
from .monitoring import run_aml, run_fraud
from .risk import assess
from .screening import screen_all
from .sla import run_escalations

log = logging.getLogger("cc_jobs")


def run_job(name: str) -> dict:
    dbm.engine()
    with dbm._Session() as db:
        if name == "escalations":
            out = run_escalations(db)
        elif name == "reports":
            out = {"reports_run": run_due_schedules(db)}
        elif name == "aml":
            out = {"new_alerts": len(run_aml(db))}
        elif name == "fraud":
            out = {"new_alerts": len(run_fraud(db))}
        elif name == "screening":
            out = screen_all(db)
        elif name == "adverse_media":
            from .adverse_media import screen_due
            out = screen_due(db)
        elif name == "kyc_lifecycle":
            out = run_lifecycle(db)
        elif name == "email":
            from . import mailer
            out = mailer.process(db)
            if not any(out.values()):
                return out                       # nothing happened: no audit line every 30 seconds
        elif name == "email_cleanup":
            from . import mailer
            out = {"attachments_removed": mailer.purge(db)}
        elif name == "risk":
            n = 0
            for c in db.scalars(select(Customer)):
                assess(db, c, "scheduled")
                n += 1
            out = {"customers_assessed": n}
        else:
            raise ValueError(f"Unknown job {name}")
        db.add(AuditLog(username="system", role="worker", action=f"job_{name}", detail=str(out)[:500]))
        db.commit()
        return out


SCHEDULE = [("email", timedelta(seconds=25)), ("email_cleanup", timedelta(days=1)), ("escalations", timedelta(minutes=5)), ("reports", timedelta(minutes=5)), ("aml", timedelta(hours=1)), ("fraud", timedelta(hours=1)),
            ("screening", timedelta(days=1)), ("adverse_media", timedelta(days=1)), ("kyc_lifecycle", timedelta(days=1)), ("risk", timedelta(days=1))]


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    last = {n: datetime.min for n, _ in SCHEDULE}
    while True:
        for name, every in SCHEDULE:
            if datetime.utcnow() - last[name] >= every:
                try:
                    log.info("job %s %s", name, run_job(name))
                except Exception:  # keep the worker alive; the error is in the log
                    log.exception("job %s failed", name)
                last[name] = datetime.utcnow()
        time.sleep(30)


if __name__ == "__main__":
    main()
