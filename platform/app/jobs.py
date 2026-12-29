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
    """Runs the job once for every active tenant, each with the session scoped to that tenant (8.4.7)."""
    from .tenants import for_each
    dbm.engine()
    total: dict = {}
    with dbm._Session() as db:
        for t in for_each(db):
            out = _run_one(db, name)
            if out is not None:
                total[t] = out
    return total if len(total) != 1 else next(iter(total.values()))


def _run_one(db, name: str):
    if True:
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
        elif name == "channels":
            from . import channels
            out = channels.process(db)
            try:
                out |= {"email_in": channels.email_poll(db)["messages"]}
            except channels.SendError as e:
                out["email_in_error"] = e.why
            except Exception as e:  # noqa: BLE001 - mailbox down or sign-in refused: logged, tried again next time
                out["email_in_error"] = str(e)[:200]
            if not any(v for v in out.values()):
                return out
        elif name == "spend":
            from .dialing_policy import check_budgets
            out = check_budgets(db)
            if not any(out.values()):
                db.commit()
                return out
        elif name == "live_sweep":
            from .phone import sweep
            out = sweep(db)
            if not out.get("removed"):
                return out
        elif name == "ai_messages":               # 8.6: the AI agent answers WhatsApp, Telegram, email and SMS
            from . import ai_agent
            out = ai_agent.process(db)
            if not any(out.values()):
                db.commit()
                return out
        elif name == "campaigns":                 # 8.6: contacts an agent left half-way go back on the list
            from . import campaigns
            out = {"released": campaigns.release_stale(db)}
            if not out["released"]:
                db.commit()
                return out
        elif name == "callbacks":                 # 8.5: long waits and overdue call-backs alert supervisors
            from . import callbacks
            out = callbacks.alerts(db)
            if not out.get("alerts"):
                db.commit()
                return out
        elif name == "recordings_process":       # 8.7: compress, encrypt, fingerprint, waveform; transcripts; forgotten pauses
            import asyncio
            from . import recordings
            out = {**recordings.process_pending(db), "transcripts": recordings.transcribe_pending(db),
                   "auto_resumed": asyncio.run(recordings.auto_resume(db))}
        elif name == "recordings":               # 8.6.3: keep recordings only as long as the rule says
            from . import recordings
            out = recordings.purge(db)
        elif name == "health":                    # 8.6.1: silent phone server, AI stopped or out of budget -> system issues
            from . import problems
            out = problems.check_health(db)
        elif name == "messages":                  # 9.0: staff messages past the retention period
            from . import messaging
            out = {"removed": messaging.purge(db)}
        elif name == "retention":                 # 9.2: keep each kind of data only as long as the rules say
            from . import retention
            out = retention.run(db)
        elif name == "privacy":                   # 9.2: data requests near or past their deadline
            from . import privacy
            out = {"alerts": privacy.due_alerts(db)}
        elif name == "complaints":                # 9.2: repeat complainants
            from . import complaints
            out = complaints.run(db)
        elif name == "surveys":                   # 9.1: satisfaction surveys after calls and conversations
            from . import surveys
            out = surveys.run(db)
        elif name == "meetings":                  # 9.0: unanswered video calls, meetings left open
            from . import meetings
            out = {"closed": meetings.tidy(db)}
        elif name == "extensions":                # 8.10: temporary extensions past their date switch off; new staff get records
            from . import extmgr
            out = {"expired": extmgr.expire_temporary(db), "created": extmgr.ensure_all(db)}
        elif name == "security":                  # 8.8: attacks, bulk exports, mass viewing, backups -> system issues
            from . import secmon
            out = secmon.check(db)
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


SCHEDULE = [("spend", timedelta(seconds=15)), ("health", timedelta(minutes=1)), ("security", timedelta(minutes=5)), ("extensions", timedelta(minutes=15)), ("messages", timedelta(hours=6)), ("meetings", timedelta(minutes=5)), ("surveys", timedelta(minutes=5)), ("retention", timedelta(hours=24)), ("privacy", timedelta(hours=24)),
    ("complaints", timedelta(hours=1)), ("recordings", timedelta(hours=6)), ("recordings_process", timedelta(seconds=30)), ("callbacks", timedelta(seconds=30)), ("ai_messages", timedelta(seconds=10)), ("campaigns", timedelta(minutes=5)), ("email", timedelta(seconds=25)), ("channels", timedelta(seconds=25)), ("live_sweep", timedelta(minutes=2)), ("email_cleanup", timedelta(days=1)), ("escalations", timedelta(minutes=5)), ("reports", timedelta(minutes=5)), ("aml", timedelta(hours=1)), ("fraud", timedelta(hours=1)),
            ("screening", timedelta(days=1)), ("adverse_media", timedelta(days=1)), ("kyc_lifecycle", timedelta(days=1)), ("risk", timedelta(days=1))]


def telegram_loop():
    """Telegram messages arrive within a second or two: long-poll getUpdates in its own thread (no public address needed)."""
    from . import channels
    dbm.engine()
    while True:
        try:
            with dbm._Session() as db:
                from .tenants import for_each
                bots = [t for t in for_each(db) if channels.cfg(db)["telegram"].get("enabled")]   # each tenant has its own bot
                on = bool(bots)
                for t in bots:
                    dbm.scope(db, t)
                    t0 = time.monotonic()
                    out = channels.telegram_poll(db, timeout=25 if len(bots) == 1 else 2)
                    if out["messages"]:
                        log.info("telegram %s %s", t, out)
                    elif time.monotonic() - t0 < 1:
                        time.sleep(1)                     # a server that answers at once must not be asked non-stop
            if not on:
                time.sleep(20)
        except channels.SendError as e:
            log.warning("telegram: %s", e.why)
            time.sleep(5)
        except Exception:  # noqa: BLE001
            log.exception("telegram reader failed")
            time.sleep(30)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    import threading
    threading.Thread(target=telegram_loop, name="telegram", daemon=True).start()
    last = {n: datetime.min for n, _ in SCHEDULE}
    while True:
        for name, every in SCHEDULE:
            if datetime.utcnow() - last[name] >= every:
                try:
                    log.info("job %s %s", name, run_job(name))
                except Exception:  # keep the worker alive; the error is in the log
                    log.exception("job %s failed", name)
                last[name] = datetime.utcnow()
        time.sleep(5)          # 8.6: AI replies to messages within seconds


if __name__ == "__main__":
    main()
