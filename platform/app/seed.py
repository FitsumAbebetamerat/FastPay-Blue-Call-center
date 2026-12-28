"""Demo users and 90 days of realistic, fictional sample data. Never runs in production."""
from __future__ import annotations

import random
from datetime import date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import settings_store
from .models import Call, Case, Customer, ServiceRequest, Setting, TransferSnapshot, User
from .security import hash_password

FIRST = ["Abebe", "Hanna", "Dawit", "Meron", "Kibrom", "Selam", "Yonas", "Tigist", "Abdi", "Lensa", "Bilal", "Hawi", "Samuel", "Ruth", "Fatuma", "Omar",
         "Mekdes", "Biniam", "Saron", "Henok", "Amina", "Chaltu", "Gebre", "Liya", "Natnael", "Eden", "Robel", "Yared", "Feven", "Kalkidan"]
FEMALE = {"Hanna", "Meron", "Selam", "Tigist", "Lensa", "Hawi", "Ruth", "Fatuma", "Mekdes", "Saron", "Amina", "Chaltu", "Liya", "Eden", "Feven", "Kalkidan"}
LAST = ["Tesfaye", "Bekele", "Alemu", "Abate", "Haile", "Girma", "Tadesse", "Kebede", "Mohammed", "Sonessa", "Abay", "Wolde", "Mengistu", "Desta", "Ahmed", "Gudina"]
LANGS = [("English", 35), ("Amharic", 30), ("Afaan Oromo", 12), ("Arabic", 10), ("Tigrinya", 8), ("French", 5)]
COUNTRIES = [("US", 55), ("AE", 14), ("SA", 10), ("GB", 8), ("CA", 7), ("DE", 6)]
INTENTS = [("Transaction status", 38), ("Fees & exchange rate", 18), ("Delayed transfer", 12), ("KYC / documents", 10), ("Refund request", 6),
           ("Beneficiary dispute", 5), ("Account access", 6), ("Report fraud", 2), ("Complaint", 3)]
CASE_FOR = {"Delayed transfer": ("Delayed remittances", "P2", "Operations"), "Refund request": ("Refund requests", "P3", "Operations"),
            "Beneficiary dispute": ("Beneficiary disputes", "P3", "Operations"), "KYC / documents": ("KYC failures", "P3", "KYC"),
            "Report fraud": ("Fraud investigations", "P1", "Fraud"), "Complaint": ("Customer complaints", "P3", "Customer Service"),
            "Account access": ("Identity mismatches", "P2", "KYC"), "Transaction status": ("Failed transactions", "P2", "Operations")}
SLA_HOURS = {"P1": 24, "P2": 72, "P3": 120, "P4": 240}
DISABLED = {  # reason: (next action, owner team)
    "kyc_expired": ("Ask customer to upload a valid ID in the app", "KYC"),
    "kyc_rejected": ("Customer must submit new documents; second review needed", "KYC"),
    "doc_mismatch": ("Name on ID doesn't match profile: call customer to correct", "KYC"),
    "pending_edd": ("Collect source-of-funds documents for enhanced due diligence", "Compliance"),
    "sanctions_review": ("Compliance reviewing a possible screening match", "Compliance"),
    "fraud_hold": ("Fraud team investigating account activity", "Fraud"),
}


def pick(r: random.Random, weighted):
    return r.choices([w[0] for w in weighted], [w[1] for w in weighted])[0]


def seed(db: Session, demo_password: str, days: int = 90, now: datetime | None = None) -> bool:
    if db.scalar(select(func.count()).select_from(User)):
        return False
    r = random.Random(42)
    now = (now or datetime.utcnow()).replace(microsecond=0)
    pw = hash_password(demo_password)
    # FastPay's own system runs on Ethiopian time (decision 4: new installs default to UTC; this demo is FastPay's)
    db.add(Setting(tenant_id=settings_store.tenant_of(db, settings_store.TENANT), key="regional", value={"timezone": "Africa/Addis_Ababa"}, updated_by="seed"))

    # ---- people ----
    staff = [("agent", "Agent Demo", "agent", "Customer Service", "English,Amharic"),
             ("supervisor", "Supervisor Demo", "supervisor", "Customer Service", "English,Amharic"),
             ("manager", "Manager Demo", "manager", "Management", "English"),
             ("compliance", "Compliance Officer Demo", "compliance", "Compliance", "English"),
             ("admin", "Admin Demo", "admin", "IT", "English")]
    lang_agents = ["English,Amharic", "Amharic", "Amharic,Afaan Oromo", "Afaan Oromo", "Tigrinya,Amharic", "Arabic,English", "English,French",
                   "English", "Amharic,English", "Arabic", "Afaan Oromo,Amharic"]
    for i, langs in enumerate(lang_agents):
        staff.append((f"agent{i + 2:02d}", f"{FIRST[i]} {LAST[i]}", "agent", "Customer Service", langs))
    staff.append(("supervisor2", "Yonas Girma", "supervisor", "Customer Service", "Amharic,Afaan Oromo"))
    users = [User(username=u, full_name=n, role=ro, team=t, languages=l, password_hash=pw,
                  status=r.choice(["available", "on_call", "on_call", "wrap_up", "break"]) if ro == "agent" else "available") for u, n, ro, t, l in staff]
    db.add_all(users)
    db.flush()
    agents = [u for u in users if u.role == "agent"]

    # ---- customers ----
    customers = []
    for i in range(1800):
        kyc = pick(r, [("verified", 80), ("pending", 6), ("review_due", 6), ("expired", 5), ("rejected", 3)])
        risk = pick(r, [("Low", 70), ("Medium", 22), ("High", 7), ("Critical", 1)])
        created = now - timedelta(days=r.randint(1, 900))
        expiry = (now + timedelta(days=r.randint(-90, -1))).date() if kyc == "expired" else (now + timedelta(days=r.randint(5, 1400))).date()
        first = r.choice(FIRST)
        c = Customer(id=f"C-{100000 + i}", full_name=f"{first} {r.choice(LAST)} {r.choice(LAST)}", title="Ms" if first in FEMALE else "Mr", phone=f"+1{r.randint(2000000000, 9999999999)}",
                     country=pick(r, COUNTRIES), language=pick(r, LANGS), kyc_status=kyc, kyc_expiry=expiry, risk_level=risk, created_at=created,
                     kyc_submitted_at=now - timedelta(hours=r.randint(2, 400)) if kyc == "pending" else None)
        reason = None
        if kyc == "expired" and r.random() < 0.75:
            reason = "kyc_expired"
        elif kyc == "rejected":
            reason = "kyc_rejected"
        elif kyc == "review_due" and risk in ("High", "Critical"):
            reason = "pending_edd"
        elif r.random() < 0.006:
            reason = r.choice(["doc_mismatch", "sanctions_review", "fraud_hold"])
        if reason:
            c.account_status = "restricted" if reason in ("pending_edd", "doc_mismatch") else "disabled"
            c.disabled_reason = reason
            c.disabled_at = now - timedelta(days=r.randint(0, 75), hours=r.randint(0, 23))
            c.next_action, c.owner_team = DISABLED[reason]
        customers.append(c)
    db.add_all(customers)
    db.flush()

    # ---- calls ----
    calls = []
    start = now - timedelta(days=days)
    for d in range(days + 1):
        day = start + timedelta(days=d)
        base = 70 if day.weekday() >= 5 else 112
        n = int(base * (1 + 0.004 * d) * r.uniform(0.85, 1.15))
        ai_share = 0.24 + 0.22 * d / days
        for _ in range(n):
            hour = pick(r, [(h, 1 if h < 7 or h > 21 else 3 if h in (8, 9, 12, 13, 17, 18) else 2) for h in range(24)])
            t = day.replace(hour=hour, minute=r.randint(0, 59), second=r.randint(0, 59))
            if t > now:
                continue
            lang = pick(r, LANGS)
            intent = pick(r, INTENTS)
            after_hours = hour < 8 or hour >= 17 or day.weekday() >= 5
            if r.random() < (0.06 if not after_hours else 0.03):
                hb = "abandoned"
            elif intent == "Report fraud":
                hb = "human" if not after_hours else "ai_then_human"
            elif after_hours:
                hb = "ai" if r.random() < 0.9 else "ai_then_human"
            else:
                x = r.random()
                hb = "ai" if x < ai_share else "ai_then_human" if x < ai_share + 0.08 else "human"
            pool = [a for a in agents if lang in (a.languages or "")] or agents
            agent = r.choice(pool) if hb in ("human", "ai_then_human") else None
            wait = r.randint(60, 420) if hb == "abandoned" else r.randint(15, 210) if hb == "human" else r.randint(2, 12)
            handle = 0 if hb == "abandoned" else r.randint(170, 640) if hb == "human" else r.randint(80, 330) if hb == "ai" else r.randint(260, 820)
            fcr = None if hb == "abandoned" else r.random() < (0.74 if hb == "human" else 0.68 if hb == "ai" else 0.6)
            disp = None if hb == "abandoned" else ("resolved" if fcr else r.choice(["case_created", "escalated", "callback_scheduled", "transferred"]))
            csat = None if hb == "abandoned" or r.random() > 0.4 else max(1, min(5, round(r.gauss(4.3 if hb == "human" else 4.0, 0.9))))
            line = "Customer line US/Canada toll-free" if r.random() < 0.55 else ("Diaspora line Europe" if r.random() < 0.6 else "Agents & partners line")
            calls.append(Call(started_at=t, language=lang, queue=f"CS-{lang.split()[0]}", intent=intent, handled_by=hb, service_line=line,
                              agent_id=agent.id if agent else None, customer_id=r.choice(customers).id if hb != "abandoned" else None,
                              wait_s=wait, handle_s=handle, disposition=disp, first_contact_resolved=fcr, csat=csat,
                              ai_reviewed=(hb in ("ai", "ai_then_human") and (t < now - timedelta(days=2) or r.random() < 0.4))))
    db.add_all(calls)
    db.flush()

    # ---- cases ----
    cases = []
    sup = [u for u in users if u.role in ("agent", "supervisor")]
    k = 0
    for c in calls:
        if c.disposition not in ("case_created", "escalated", "callback_scheduled") or c.intent not in CASE_FOR:
            continue
        cat, pri, dept = CASE_FOR[c.intent]
        k += 1
        due = c.started_at + timedelta(hours=SLA_HOURS[pri])
        age_h = (now - c.started_at).total_seconds() / 3600
        resolved = None
        if r.random() < min(0.97, age_h / (SLA_HOURS[pri] * 1.4)):
            resolved = c.started_at + timedelta(hours=SLA_HOURS[pri] * r.uniform(0.1, 1.35))
            if resolved > now:
                resolved = None
        status = "closed" if resolved else r.choice(["open", "in_progress", "in_progress", "waiting_customer", "escalated"])
        cases.append(Case(id=f"CASE-{20000 + k}", customer_id=c.customer_id, category=cat, priority=pri, status=status, department=dept,
                          assignee_id=r.choice(sup).id, opened_at=c.started_at, due_at=due, resolved_at=resolved, source_call_id=c.id,
                          transfer_ref=f"FPA{r.randint(10**9, 10**10 - 1)}" if dept == "Operations" else None))
    # KYC cases for restricted/disabled customers
    for cu in customers:
        if cu.disabled_reason in ("pending_edd", "sanctions_review", "doc_mismatch"):
            k += 1
            pri = "P1" if cu.disabled_reason == "sanctions_review" else "P2"
            cases.append(Case(id=f"CASE-{20000 + k}", customer_id=cu.id, category={"pending_edd": "Enhanced Due Diligence", "sanctions_review": "Sanctions alerts",
                              "doc_mismatch": "Identity mismatches"}[cu.disabled_reason], priority=pri, status="in_progress", department=cu.owner_team,
                              opened_at=cu.disabled_at, due_at=cu.disabled_at + timedelta(hours=SLA_HOURS[pri]), assignee_id=None))
    db.add_all(cases)

    # ---- transfer snapshots ----
    snaps = []
    for i in range(5200):
        t = now - timedelta(minutes=r.randint(5, days * 1440))
        age_h = (now - t).total_seconds() / 3600
        st = pick(r, [("COMPLETED", 905), ("SUSPENDED", 20), ("FAILED", 22), ("REVERSED", 10), ("CANCELLED", 12), ("TIMEOUT", 5), ("UNKNOWN", 4), ("AUTHORIZED", 22)])
        if age_h < 1 and r.random() < 0.6:
            st = "AUTHORIZED"
        ch = pick(r, [("MOBILE_MONEY", 58), ("BANK", 42)])
        snaps.append(TransferSnapshot(ref=f"FPA{2600000000 + i}", customer_id=r.choice(customers).id, created_at=t, origin_country=pick(r, COUNTRIES),
                                      payout_channel=ch, provider=r.choice(["TELEBIRR", "TELEBIRR", "CBE_BIRR"]) if ch == "MOBILE_MONEY" else "Commercial Bank of Ethiopia",
                                      amount_usd=round(min(10000, r.lognormvariate(5.3, 0.8)), 2), status=st, last_checked_at=min(now, t + timedelta(minutes=r.randint(1, 120)))))
    db.add_all(snaps)

    # ---- approvals ----
    reqs = []
    for i in range(26):
        t = now - timedelta(hours=r.randint(1, 24 * 20))
        pending = i < 7
        requester = r.choice(agents)
        reqs.append(ServiceRequest(id=f"RQ-{88100 + i}", type=pick(r, [("refund", 45), ("hold", 20), ("reversal", 20), ("cancel", 15)]),
                                   transfer_ref=r.choice(snaps).ref, amount_usd=round(r.uniform(40, 2500), 2),
                                   reason=r.choice(["Duplicate transfer", "Customer reported fraud", "Beneficiary details wrong", "Transfer failed, funds not returned", "Customer cancelled before payout"]),
                                   requested_by=requester.id, requested_at=t, status="pending" if pending else r.choice(["approved", "approved", "rejected"]),
                                   decided_by=None if pending else users[1].id, decided_at=None if pending else t + timedelta(hours=r.randint(1, 30))))
    db.add_all(reqs)
    db.commit()
    return True
