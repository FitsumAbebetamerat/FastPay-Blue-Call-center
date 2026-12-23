"""Sample data for the compliance, KYC, fraud, AI and analytics features. Fictional; never runs in production."""
from __future__ import annotations

import random
from datetime import date, datetime, timedelta
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import knowledge
from .kyc import build_td3, open_review, process_document, run_lifecycle
from .models import Customer, KycReview, ReportSchedule, TransferSnapshot, WatchlistEntry
from .monitoring import run_aml, run_fraud
from .analytics import next_run
from .risk import assess
from .screening import import_csv, import_un_xml, screen_all

SAMPLES = Path(__file__).resolve().parent.parent / "sample_data"
OCCUPATIONS = ["Nurse", "Driver", "Student", "Engineer", "Teacher", "Shop owner", "Construction worker", "Accountant", "Care worker", "IT technician",
               "Restaurant worker", "Cash-intensive business", "Used car dealer", "Money services", "Cleaner", "Security guard"]
PNG_1PX = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000" "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082")

SOPS = [
    ("Caller verification", "Customer service", "# Before you share account details\n\nAsk two questions the caller must answer correctly: date of birth, and the full name of a recent beneficiary or the amount of their last transfer.\n\nNever ask for a PIN, password, one-time code or full card number. If a caller offers one, stop them and tell them FastPay will never ask for it.\n\n# After three wrong answers\n\nEnd the verification, do not share details, and open an Identity mismatches case."),
    ("Quoting exchange rates and fees", "Customer service", "# Rates\n\nOnly quote the rate the system shows from Fastpay Connect. Rates are indicative and are fixed when the customer sends. Never estimate a rate or round it in the customer's favour.\n\n# Fees\n\nThe fee is shown in the FastPay app before the customer confirms. Do not quote a fee from memory."),
    ("Delayed and unfinished transfers", "Operations", "# What to tell the customer\n\nRead the approved message for the status. For transfers under review say: \"Your transfer is going through a standard check.\" Do not promise a time.\n\n# When to open a case\n\nOpen a Delayed remittances case if the transfer is not final after 24 hours, or if the status is TIMEOUT or UNKNOWN. The platform checks the status every hour and messages the customer when it is final."),
    ("No tipping-off", "Compliance", "# The rule\n\nNever tell a customer, or hint, that their transfer or account is under a compliance review, screening check or suspicious activity report. This is a legal requirement.\n\n# What to say instead\n\nUse the approved message for the status. If the customer insists, say the team is completing standard checks and offer a callback."),
    ("Reports of fraud or shared codes", "Fraud", "# Straight away\n\nThank the customer, tell them FastPay never asks for codes, and verify them. Raise a P1 fraud report.\n\n# Pending transfers\n\nIf a transfer is not final, ask the fraud team to try to stop it. Do not promise the money can be recovered. A fraud specialist must handle the case."),
]


def seed_v2(db: Session, now: datetime | None = None) -> bool:
    if db.scalar(select(func.count()).select_from(WatchlistEntry)):
        return False
    r = random.Random(7)
    now = now or datetime.utcnow()
    custs = list(db.scalars(select(Customer).order_by(Customer.id)))
    for c in custs:
        c.date_of_birth = date(r.randint(1960, 2003), r.randint(1, 12), r.randint(1, 28))
        c.nationality = r.choices(["ET", "ER", "SO", "KE"], [85, 7, 5, 3])[0]
        c.occupation = r.choices(OCCUPATIONS, [10] * 11 + [1, 1, 1, 6, 6])[0]
        c.id_type = r.choice(["passport", "national_id"])
        c.id_number = f"EP{r.randint(1000000, 9999999)}"
        c.expected_monthly_usd = round(min(5000, r.lognormvariate(6.0, 0.6)), -1)
    by = {c.id: c for c in custs}

    def plant(cid, name=None, dob=None, nat=None, idn=None, exp=None):
        c = by[cid]
        if name: c.full_name = name
        if dob: c.date_of_birth = dob
        if nat: c.nationality = nat
        if idn: c.id_number = idn
        if exp: c.expected_monthly_usd = exp
        c.created_at = now - timedelta(days=400)
        return c

    plant("C-100050", "Tesfamichael Gebrehiwot Abraha", date(1971, 3, 14), "ET")
    plant("C-100051", "Muhammad Yusuf Warsame", date(1980, 6, 1), "SO")
    plant("C-100052", "Almaz Haile Gebru", date(1969, 1, 20), "ET")
    plant("C-100053", "Biruk Asfaw Lema", date(1988, 6, 2), "ET", idn="EP9988776")
    # beneficiaries and devices for existing transfers
    benef = {c.id: [f"2519{r.randint(10000000, 99999999)}" if r.random() < 0.6 else f"1000{r.randint(100000000, 999999999)}" for _ in range(r.randint(1, 3))] for c in custs}
    for t in db.scalars(select(TransferSnapshot)):
        t.beneficiary_ref = r.choice(benef[t.customer_id])
        t.beneficiary_name = f"{r.choice(['Dawit', 'Meron', 'Selam', 'Abebe', 'Hawi', 'Yonas'])} {r.choice(['Haile', 'Bekele', 'Alemu', 'Girma'])}"
        t.device_id = f"dev-{t.customer_id[2:]}"
        t.ip_address = f"10.{r.randint(0, 255)}.{r.randint(0, 255)}.{r.randint(1, 254)}"
    n = [0]

    def tx(cid, hours_ago, amount, ben=None, device=None, status="COMPLETED", channel="MOBILE_MONEY"):
        n[0] += 1
        db.add(TransferSnapshot(ref=f"FPB{2700000000 + n[0]}", customer_id=cid, created_at=now - timedelta(hours=hours_ago), origin_country=by[cid].country,
                                payout_channel=channel, provider="TELEBIRR" if channel == "MOBILE_MONEY" else "Commercial Bank of Ethiopia", amount_usd=amount,
                                status=status, last_checked_at=now, beneficiary_ref=ben or benef[cid][0], beneficiary_name="Sample beneficiary",
                                device_id=device or f"dev-{cid[2:]}", ip_address=f"10.{r.randint(0, 255)}.{r.randint(0, 255)}.{r.randint(1, 254)}"))

    for h, a in ((80, 2710), (72, 2890), (61, 2950), (55, 2660)):                      # structuring
        tx("C-100060", h, a)
    plant("C-100061", exp=300)
    for h, a in ((110, 700), (90, 900), (60, 650), (30, 1000), (5, 750)):              # velocity
        tx("C-100061", h, a)
    for i, cid in enumerate(["C-100070", "C-100071", "C-100072", "C-100073", "C-100074", "C-100075"]):  # many senders -> one wallet
        tx(cid, 24 * (2 + 3 * i), r.randint(200, 600), ben="251911005521")
    for i, cid in enumerate(["C-100080", "C-100081", "C-100082", "C-100083"]):      # shared device
        tx(cid, 24 * (1 + 2 * i), r.randint(150, 900), device="dev-shared-7f3a")
    for i in range(4):                                                                  # rapid new beneficiaries
        tx("C-100090", 30 - 2 * i, r.randint(300, 800), ben=f"25194400{i:04d}")
    for i, st in enumerate(["REVERSED", "COMPLETED", "REVERSED", "CANCELLED", "REVERSED", "COMPLETED"]):  # reversal pattern
        tx("C-100091", 24 * (20 - 3 * i), r.randint(100, 400), status=st)
    for i in range(8):                                                                  # amount anomaly
        tx("C-100092", 24 * (50 - 5 * i), r.randint(100, 150))
    tx("C-100092", 6, 3800)
    db.flush()

    import_un_xml(db, (SAMPLES / "un_consolidated_SAMPLE.xml").read_bytes())
    import_csv(db, (SAMPLES / "internal_watchlist_SAMPLE.csv").read_text(), "INTERNAL")
    import_csv(db, (SAMPLES / "pep_list_SAMPLE.csv").read_text(), "PEP_INTERNAL")
    screen_all(db)
    run_aml(db, now=now)
    run_fraud(db, now=now)
    for c in custs:
        assess(db, c, "initial", now=now)
    for c in custs:
        if c.kyc_status in ("review_due", "pending"):
            open_review(db, c, "periodic" if c.kyc_status == "review_due" else "initial")
    run_lifecycle(db)
    # sample KYC documents (MRZ with correct check digits; the image itself is a placeholder)
    for cid, sur, given, num, exp in (("C-100050", "ABRAHA", "TESFAMICHAEL GEBREHIWOT", "EP0000001", date(2029, 5, 1)),
                                      ("C-100100", by["C-100100"].full_name.split()[-1], " ".join(by["C-100100"].full_name.split()[:-1]), "EP1234567", date(2026, 10, 1)),
                                      ("C-100101", "SOMEONE", "ELSE", "EP7654321", date(2030, 1, 1))):
        c = by[cid]
        mrz = build_td3(sur, given, num, "ETH", c.date_of_birth, "M", exp)
        process_document(db, c, "passport", f"{cid}_passport.png", PNG_1PX, "compliance", mrz_text=mrz)
    for title, cat, body in SOPS:
        d = knowledge.create(db, f"{title} (sample)", cat, body + "\n\n# Note\n\nSample procedure written for the demo. Replace it with your approved SOP.", "compliance",
                             audience="compliance" if cat == "Compliance" else "staff")
        knowledge.approve(db, d, "manager")
    s = ReportSchedule(report_id="kyc_disabled", params={}, frequency="daily", hour_local=7, recipients="compliance@fastpay.example", owner="manager", owner_role="manager")
    s.next_run_at = next_run(s, now, "Africa/Addis_Ababa")
    db.add(s)
    db.commit()
    return True


def seed_ivr(db: Session, now: datetime | None = None) -> bool:
    """Synthetic IVR history for the reports (fictional)."""
    from .ivr import published
    from .models import IvrSession
    if db.scalar(select(func.count()).select_from(IvrSession)):
        return False
    r = random.Random(11)
    now = now or datetime.utcnow()
    flow = published(db)
    langs = [("English", 35), ("Amharic", 30), ("Afaan Oromo", 12), ("Arabic", 10), ("Tigrinya", 8), ("French", 5)]
    opts = [("1", "status_start", "Transaction status", 45), ("2", "rates", "Fees & exchange rate", 15), ("3", "how_to_send", "How to send", 8), ("4", "fraud", "Report fraud", 3),
            ("5", "kyc_info", "KYC / documents", 9), ("0", "agent", "Agent request", 20)]
    rows = []
    for day in range(30):
        for i in range(r.randint(55, 85)):
            t = (now - timedelta(days=day)).replace(hour=r.randint(6, 21), minute=r.randint(0, 59), second=0, microsecond=0)
            if t > now:
                continue
            lang = r.choices([l for l, _ in langs], [w for _, w in langs])[0]
            k, nxt, intent, _ = r.choices(opts, [o[3] for o in opts])[0]
            path = [{"t": t.isoformat(), "node": "lang", "input": str(list(dict(langs)).index(lang) + 1), "next": "welcome"},
                    {"t": t.isoformat(), "node": "main", "input": k, "next": nxt}]
            node, outcome, dur = nxt, None, r.randint(25, 70)
            if r.random() < 0.07:
                node, outcome, path = "main", "abandoned", path[:1]
            elif nxt in ("status_start", "rates", "how_to_send", "kyc_info"):
                after = "after_status" if nxt == "status_start" else "after_info"
                ch = r.choices(["9", "0", "1"], [62, 30, 8])[0]
                path.append({"t": t.isoformat(), "node": after, "input": ch, "next": {"9": "goodbye", "0": "agent", "1": "main"}[ch]})
                outcome = "self_served" if ch in ("9", "1") else "to_agent"
                node, dur = ("goodbye" if ch != "0" else "agent"), r.randint(60, 160)
            else:
                outcome = r.choices(["to_agent", "to_ai", "callback"], [75, 20, 5])[0]
            rows.append(IvrSession(id=f"IVR-S{day:02d}{i:03d}{r.randint(100, 999)}", flow_id=flow.id, call_external_id=None, language=lang, node=node, data={}, path=path,
                                   status="transferred" if outcome in ("to_agent", "to_ai", "callback") else "ended", outcome=outcome, intent=intent, started_at=t,
                                   ended_at=t + timedelta(seconds=dur)))
    db.add_all(rows)
    db.commit()
    return True
