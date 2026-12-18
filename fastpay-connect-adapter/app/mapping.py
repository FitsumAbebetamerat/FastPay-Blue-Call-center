"""Translate Fastpay Connect data into what agents and the AI voice agent may use.

The central rule: an agent or the AI only ever tells the customer the
customer-facing status and its approved message. Internal statuses such as
SUSPENDED are shown only to roles holding the compliance:read scope.
"""
from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal

# Fastpay Connect status -> (customer-facing status, approved message code, is final)
STATUS_MAP: dict[str, tuple[str, str, bool]] = {
    "AUTHORIZED": ("in_progress", "PAYOUT_IN_PROGRESS", False),
    "COMPLETED": ("paid", "PAYOUT_COMPLETED", True),
    "REVERSED": ("reversed", "FUNDS_RETURNED", True),
    "FAILED": ("unsuccessful", "PAYOUT_UNSUCCESSFUL", True),
    "CANCELLED": ("cancelled", "PAYOUT_CANCELLED", True),
    "SUSPENDED": ("under_review", "STANDARD_CHECK_IN_PROGRESS", False),
    "TIMEOUT": ("in_progress", "CONFIRMING_WITH_PAYOUT_PARTNER", False),
    "UNKNOWN": ("in_progress", "CONFIRMING_WITH_PAYOUT_PARTNER", False),
    # Values returned by POST /banks/transfers (not used by the contact center, mapped for completeness)
    "SUCCESS": ("paid", "PAYOUT_COMPLETED", True),
}

# Approved wording the agent / AI reads to the customer (English; other languages come from the template store).
APPROVED_MESSAGES = {
    "PAYOUT_IN_PROGRESS": "Your transfer is on its way and is being credited to the recipient.",
    "PAYOUT_COMPLETED": "Your transfer has been paid to the recipient.",
    "FUNDS_RETURNED": "Your transfer was returned. We'll explain the next steps.",
    "PAYOUT_UNSUCCESSFUL": "Your transfer could not be completed. We'll help you with the next steps.",
    "PAYOUT_CANCELLED": "Your transfer was cancelled.",
    "STANDARD_CHECK_IN_PROGRESS": "Your transfer is going through a standard check.",
    "CONFIRMING_WITH_PAYOUT_PARTNER": "We're confirming the final status with the receiving bank or wallet.",
    "STATUS_NOT_RECOGNISED": "We're checking the status of your transfer.",
}

# Statuses that mean "keep checking": how long to wait before checking again.
RECHECK_SECONDS = {"AUTHORIZED": 60, "TIMEOUT": 120, "UNKNOWN": 300, "SUSPENDED": 3600}

MSISDN_RE = re.compile(r"^251\d{9}$")


def mask(value: str | None, keep: int = 4) -> str | None:
    if not value:
        return value
    return "*" * max(0, len(value) - keep) + value[-keep:]


def money(amount, currency) -> dict | None:
    if amount is None:
        return None
    return {"amount": str(Decimal(str(amount)).quantize(Decimal("0.01"), ROUND_HALF_UP)), "currency": currency}


def map_transfer(data: dict, scopes: set[str], stuck_after_hours: int = 24) -> dict:
    raw = (data.get("status") or "").upper()
    face, msg_code, final = STATUS_MAP.get(raw, ("in_progress", "STATUS_NOT_RECOGNISED", False))
    account = data.get("accountNumber") or ""
    processed_at = data.get("processedAt")

    hint = None
    if raw in ("TIMEOUT", "UNKNOWN") or raw not in STATUS_MAP:
        hint = "raise_case_if_not_final_soon"
    if processed_at and not final:
        try:
            age_h = (datetime.now(timezone.utc) - datetime.fromisoformat(processed_at.replace("Z", "+00:00"))).total_seconds() / 3600
            if age_h >= stuck_after_hours:
                hint = "raise_delayed_remittance_case"
        except ValueError:
            pass

    out = {
        "reference": data.get("transactionReference"),
        "paymentMethod": data.get("paymentMethod"),
        "payoutMethod": "mobile_wallet" if MSISDN_RE.match(account) else "bank_account",
        "sendAmount": money(data.get("sourceAmount"), data.get("sourceCurrency")),
        "fee": money(data.get("feeAmount"), data.get("sourceCurrency")),
        "exchangeRate": data.get("exchangeRate"),
        "receiveAmount": money(data.get("payoutAmount"), data.get("payoutCurrency")),
        "beneficiaryAccountMasked": mask(account),
        "customerFacingStatus": face,
        "approvedMessageCode": msg_code,
        "approvedMessage": APPROVED_MESSAGES[msg_code],
        "isFinal": final,
        "recheckAfterSeconds": None if final else RECHECK_SECONDS.get(raw, 300),
        "agentHint": hint,
        "statusUpdatedAt": processed_at,
        "source": "fastpay-connect",
        # Restricted fields
        "internalStatus": None,
        "providerDescription": None,
        "processorReference": None,
    }
    if "compliance:read" in scopes or "operations:read" in scopes:
        out["internalStatus"] = raw or None
        out["providerDescription"] = data.get("responseDescription")
        out["processorReference"] = data.get("processorReference")
    if "pii:unmasked" in scopes:
        out["beneficiaryAccount"] = account
    return out


def _norm(name: str) -> list[str]:
    name = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower()
    return [t for t in re.split(r"[^a-z]+", name) if t]


def name_match(expected: str, first: str | None, middle: str | None, last: str | None) -> str:
    """'match', 'partial' or 'no_match' between the name the customer gave and the account holder."""
    exp = set(_norm(expected))
    got = set(_norm(" ".join(filter(None, [first, middle, last]))))
    if not exp or not got:
        return "no_match"
    common = exp & got
    if exp <= got or got <= exp:
        return "match"
    return "partial" if common else "no_match"


def initials_name(first: str | None, middle: str | None, last: str | None) -> str:
    """Show agents 'Abdi T. S.' rather than the full registered name."""
    parts = [p for p in [first, middle, last] if p]
    if not parts:
        return ""
    return " ".join([parts[0]] + [p[0].upper() + "." for p in parts[1:]])
