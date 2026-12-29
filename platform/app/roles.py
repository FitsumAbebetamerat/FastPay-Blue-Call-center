"""8.8: the eleven roles of the enterprise specification, on top of the six permission levels FastCC has always checked.

Each role ("profile") acts as one base level (agent, supervisor, manager, compliance, admin, office) for every existing check,
and can be narrowed further:
  pages     the pages it may open (default: those of its base level)
  api       the /api paths it may use (default: everything its base level may use)
  read      /api paths it may only read (GET), beside the ones in api
  read_only it can look but not change anything (auditors, management)
So a telephony administrator is an administrator for the phone system and nothing else, and an auditor sees what compliance
sees without being able to change it. The profile is kept in User.job_role; User.role keeps the base level, so nothing that
already works changes meaning.
"""
from __future__ import annotations

from fastapi import HTTPException, Request

BASE = ("agent", "supervisor", "manager", "compliance", "admin", "office")

# what any signed-in person needs whatever their role: their own account, phone, language, updates
COMMON = ("/api/me", "/api/account", "/api/i18n", "/api/updates", "/api/phone", "/api/live", "/api/chat", "/api/messages", "/api/meetings", "/api/self")

PROFILES: dict[str, dict] = {
    "admin": {"base": "admin", "label": "System administrator"},
    "telephony_admin": {"base": "admin", "label": "Telephony administrator", "home": "/pbx",
                        "pages": {"/pbx", "/extensions", "/ivr", "/switchboard", "/wallboard", "/calls", "/security", "/account"},
                        "api": ("/api/pbx", "/api/ivr", "/api/telephony", "/api/switchboard", "/api/calls", "/api/recordings", "/api/extensions",
                                "/api/system-issues", "/api/security"),
                        "read": ("/api/settings", "/api/system", "/api/workspace", "/api/admin/users")},
    "security_admin": {"base": "admin", "label": "Security administrator", "home": "/security",
                       "pages": {"/staff", "/security", "/extensions", "/privacy", "/account"},
                       "api": ("/api/admin/users", "/api/admin/policy", "/api/admin/security", "/api/security", "/api/sso", "/api/system-issues",
                               "/api/backups", "/api/extensions", "/api/privacy"),
                       "read": ("/api/admin", "/api/settings", "/api/system", "/api/tenant")},
    "crm_admin": {"base": "manager", "label": "CRM administrator", "home": "/customers",
                  "pages": {"/customers", "/manager", "/analytics", "/knowledge", "/campaigns", "/account"},
                  "api": ("/api/customers", "/api/cases", "/api/sla", "/api/crm", "/api/kb", "/api/campaigns", "/api/campaigns-settings",
                          "/api/consents", "/api/dnc", "/api/analytics", "/api/reports", "/api/surveys", "/api/quality"),
                  "read": ("/api/settings", "/api/system", "/api/workspace", "/api/admin/users")},
    "manager": {"base": "manager", "label": "Contact centre manager"},
    "supervisor": {"base": "supervisor", "label": "Supervisor"},
    "agent": {"base": "agent", "label": "Agent"},
    "kyc_officer": {"base": "compliance", "label": "KYC officer", "home": "/compliance",
                    "pages": {"/compliance", "/customers", "/knowledge", "/account", "/phone"},
                    "api": ("/api/kyc", "/api/idv", "/api/customers", "/api/kb", "/api/cases", "/api/crm"),
                    "read": ("/api/compliance/overview", "/api/settings", "/api/system", "/api/crm")},
    "compliance": {"base": "compliance", "label": "Compliance officer"},
    "auditor": {"base": "compliance", "label": "Auditor", "home": "/security", "read_only": True,
                "pages": {"/compliance", "/customers", "/calls", "/analytics", "/manager", "/security", "/extensions", "/quality", "/privacy", "/account"}},
    "management": {"base": "manager", "label": "Management", "home": "/analytics", "read_only": True,
                   "pages": {"/analytics", "/manager", "/wallboard", "/activity", "/customers", "/account"}},
    "office": {"base": "office", "label": "Office (phone only)"},
}
NAMES = tuple(PROFILES)
# a read-only role may still look after its own account, phone and updates
SELF_SERVICE = ("/api/account", "/api/me", "/api/updates", "/api/phone", "/api/i18n", "/api/messages", "/api/meetings", "/api/self")


def profile_name(user) -> str:
    j = getattr(user, "job_role", None)
    return j if j in PROFILES else user.role


def profile(user) -> dict:
    return PROFILES.get(profile_name(user)) or PROFILES[user.role]


def label(user) -> str:
    return profile(user)["label"]


def split(name: str) -> tuple[str, str | None]:
    """A profile name → (base level for User.role, value for User.job_role)."""
    if name not in PROFILES:
        raise HTTPException(422, f"Unknown role {name!r}. Roles: {', '.join(NAMES)}")
    base = PROFILES[name]["base"]
    return base, (None if name == base else name)


def can_page(user, path: str, pages: dict) -> bool:
    """The page lists the base level or the role itself, and a narrowed role also lists the page among its own."""
    allowed = pages.get(path)
    if not allowed or not (user.role in allowed or profile_name(user) in allowed):
        return False
    own = profile(user).get("pages")
    return own is None or path in own


def home(user, default_home: dict) -> str:
    return profile(user).get("home") or default_home[user.role]


def check_api(user, request: Request) -> None:
    """Called for every signed-in /api request (security.current_user)."""
    path = request.url.path
    if not path.startswith("/api/"):
        return
    p = profile(user)
    write = request.method not in ("GET", "HEAD", "OPTIONS")
    lbl = p["label"]
    if p.get("read_only") and write and not path.startswith(SELF_SERVICE):
        raise HTTPException(403, f"Your role ({lbl}) can look but not change anything. Ask an administrator if your work needs it.")
    allowed = p.get("api")
    if allowed is None or path.startswith(COMMON) or path.startswith(allowed):
        return
    if not write and path.startswith(p.get("read") or ()):
        return
    raise HTTPException(403, f"Your role ({lbl}) doesn't cover this part of FastCC. Ask an administrator if your work needs it.")
