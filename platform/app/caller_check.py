"""Caller check (8.5): before an agent answers, Fast Blue CC checks the caller against FastPay's KYC records and tells the
agent, on the ringing call, whether it is safe to proceed.

  green  the number belongs to one FastPay customer, KYC is valid, the account is active, no screening hold, and the
         caller proved who they are (date of birth or a one-time code, in the phone menu or with the AI)
  amber  something to do first: not verified yet, KYC review due, shared number, customer system not reachable, …
  red    stop: KYC expired or rejected, account disabled, an open sanctions match, critical risk, or the caller failed the
         identity check. The agent is warned before answering (and confirms they have read it, if set).
  grey   not a FastPay customer, or the number is withheld

The agent sees the customer's title and first name ("Mr Abebe") as soon as the number matches, and the full name only
after the caller is verified; the date of birth is never shown. Warnings about compliance are for staff only: nothing
is ever said to the caller (no tipping-off).
"""
from __future__ import annotations

from datetime import date

from sqlalchemy.orm import Session

from . import customer_api, settings_store

ALERT = {
    "kyc_expired": "KYC expired: the customer must renew their documents before sending money. Don't make changes to the account.",
    "kyc_rejected": "KYC rejected: don't process any request. Follow the KYC script and offer a call-back from the KYC team.",
    "account_disabled": "Account disabled or closed: follow the restricted-account script. No transfers or changes.",
    "sanctions": "Compliance hold on this customer. Don't mention it to the caller. Make no changes; raise a case for compliance.",
    "risk_critical": "Critical-risk customer: full identity check and a supervisor before any change. Don't mention the risk to the caller.",
    "verify_failed": "The caller failed the identity check in the phone menu: they may not be the customer. "
                     "Give no account details until they pass your security questions.",
}
LABEL = {"match": "Number matches one FastPay customer", "kyc": "KYC valid", "account": "Account active", "screening": "No screening hold",
         "risk": "Risk acceptable", "identity": "Caller verified in this call"}


def _kyc(c: dict) -> tuple[bool | None, str, str | None]:
    s = (c.get("kyc_status") or "").lower()
    exp = c.get("kyc_expiry")
    try:
        expired = bool(exp) and date.fromisoformat(str(exp)[:10]) < date.today()
    except ValueError:
        expired = False
    if s == "rejected":
        return False, "rejected", "kyc_rejected"
    if s == "expired" or expired:
        return False, "expired", "kyc_expired"
    if s in ("verified", "approved", "valid"):
        return True, "verified" + (f" until {str(exp)[:10]}" if exp else ""), None
    return None, s.replace("_", " ") or "unknown", None


def evaluate(db: Session, caller: str | None, ivr: dict | None = None, voice: dict | None = None) -> dict:
    """ivr / voice: {"verified": bool, "verify_failed": bool, "intent": str, "last_ref": str, "summary": str}."""
    cfg = settings_store.get(db, "caller_check")
    ivr, voice = ivr or {}, voice or {}
    reason = voice.get("intent") or ivr.get("intent")
    out = {"light": "grey", "greet": None, "name": None, "customer_id": None, "checks": [], "alerts": [], "reason": reason,
           "ref": ivr.get("last_ref"), "summary": voice.get("summary"), "require_confirm": False, "source": None, "note": None}
    if not cfg.get("enabled", True):
        out["light"] = None
        return out
    digits = "".join(ch for ch in (caller or "") if ch.isdigit())
    if len(digits) < 7:
        out["headline"] = "Number withheld"
        out["checks"] = [{"key": "match", "label": LABEL["match"], "ok": None, "note": "no caller number"}]
        return out
    c = customer_api.lookup(db, caller)
    if c is None:
        out["headline"] = "Not a FastPay customer"
        out["checks"] = [{"key": "match", "label": LABEL["match"], "ok": False, "note": "no customer with this number"}]
        return out
    if c.get("_error"):
        out.update(light="amber", headline="Customer system not reachable", note=c["_error"])
        out["checks"] = [{"key": "match", "label": LABEL["match"], "ok": None, "note": "FastPay's customer system didn't answer"}]
        return out
    if c.get("_multiple"):
        out.update(light="amber", headline=f"Shared number: {c['_multiple']} customers")
        out["checks"] = [{"key": "match", "label": LABEL["match"], "ok": None, "note": "ask for the full name and date of birth"}]
        return out
    red_on = set(cfg.get("red_on") or [])
    verified = bool(ivr.get("verified") or voice.get("verified"))
    failed = bool(ivr.get("verify_failed") or voice.get("verify_failed")) and not verified
    first = (c.get("first_name") or "").strip()
    title = (c.get("title") or "").strip() if cfg.get("show_title", True) else ""
    out["greet"] = f"{title} {first}".strip() or None
    out["name"] = c.get("full_name") if verified else None
    out["customer_id"], out["source"], out["note"] = c.get("id"), c.get("source"), c.get("note")
    checks, reds = [{"key": "match", "label": LABEL["match"], "ok": True, "note": f"customer {c.get('id')}"}], []
    ok, note, red = _kyc(c)
    checks.append({"key": "kyc", "label": LABEL["kyc"], "ok": ok, "note": note})
    if red:
        reds.append(red)
    acc = (c.get("account_status") or "active").lower()
    checks.append({"key": "account", "label": LABEL["account"], "ok": acc == "active" if acc in ("active", "disabled", "closed") else None, "note": acc})
    if acc in ("disabled", "closed"):
        reds.append("account_disabled")
    sanc, pep = (c.get("sanctions_status") or "").lower(), (c.get("pep_status") or "").lower()
    hold = sanc in ("potential_match", "match", "confirmed", "confirmed_match")
    checks.append({"key": "screening", "label": LABEL["screening"], "ok": False if hold else (None if pep in ("potential_match", "match", "confirmed") else True),
                   "note": "open match: see the alert" if hold else ("politically exposed person: enhanced care" if pep in ("potential_match", "match", "confirmed") else "clear")})
    if hold:
        reds.append("sanctions")
    risk = (c.get("risk_level") or "Low").capitalize()
    checks.append({"key": "risk", "label": LABEL["risk"], "ok": risk in ("Low", "Medium") if risk != "High" else None, "note": risk})
    if risk == "Critical":
        reds.append("risk_critical")
    checks.append({"key": "identity", "label": LABEL["identity"], "ok": True if verified else (False if failed else None),
                   "note": "passed" if verified else ("failed" if failed else "not yet: ask your security questions")})
    if failed:
        reds.append("verify_failed")
    reds = [r for r in reds if r in red_on]
    out["checks"] = checks
    if reds:
        out["light"] = "red"
        out["alerts"] = [ALERT[r] for r in reds]
        out["require_confirm"] = bool(cfg.get("red_requires_confirm", True))
    elif all(x["ok"] is True for x in checks):
        out["light"] = "green"
    else:
        out["light"] = "amber"
    out["headline"] = out["greet"] or "FastPay customer"
    return out


def for_session(db: Session, caller: str | None, ivr_session=None, voice_session=None) -> dict:
    iv = {}
    if ivr_session is not None:
        d = ivr_session.data or {}
        iv = {"verified": bool(d.get("verified")), "verify_failed": bool(d.get("verify_failed")), "intent": ivr_session.intent, "last_ref": d.get("last_ref")}
    vo = {}
    if voice_session is not None:
        st = voice_session.state or {}
        vo = {"verified": bool(st.get("verified")), "verify_failed": st.get("dob_tries", 0) >= 2 and not st.get("verified"),
              "intent": voice_session.intent, "summary": st.get("summary") or voice_session.handover_reason}
    return evaluate(db, caller, iv, vo)
