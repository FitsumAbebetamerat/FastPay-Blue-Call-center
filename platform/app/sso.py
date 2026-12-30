"""8.8: single sign-on with Microsoft Entra ID, Google Workspace or any OpenID Connect provider.

Flow (authorization code with PKCE): /auth/sso/start sends the person to the provider; the provider sends them back to
/auth/sso/callback with a code; FastCC exchanges the code (server to server, with the client secret), checks the signed ID
token against the provider's published keys (issuer, audience, expiry, nonce), and signs in the FastCC account it matches.

Matching: first by the provider's subject already linked to an account; then by the e-mail (or user principal name) on an
active account, which links them. Nobody gets in without an active FastCC account unless "create accounts" is switched on
for named e-mail domains, and then only with a role from the group mapping. Groups (Entra security groups or app roles,
Google groups via a custom claim) can set the role at each sign-in.

Settings: System settings › Sign-in (administrators, security administrators). The client secret is sealed.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
import time
from datetime import datetime, timedelta, timezone

import httpx
import jwt
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import mailer, roles, settings_store
from .models import User
from . import secrets_service as _sv

PROVIDERS = {
    "entra": {"label": "Microsoft", "issuer": "https://login.microsoftonline.com/{tenant}/v2.0"},
    "google": {"label": "Google", "issuer": "https://accounts.google.com"},
    "oidc": {"label": "your company account", "issuer": "{issuer}"},
}
DEFAULT = {"enabled": False, "provider": "entra", "tenant": "", "issuer": "", "client_id": "", "secrets": {},
           "button": "", "match_claims": ["email", "preferred_username", "upn"], "passwords": "everyone",
           "trust_provider_mfa": True, "create_accounts": False, "create_domains": [], "group_claim": "groups",
           "group_roles": {}, "scopes": "openid email profile"}
_cache: dict[str, tuple[float, dict]] = {}


class SsoError(Exception):
    """Shown to the person on the sign-in page (no secrets, no tokens)."""


def cfg(db: Session) -> dict:
    return {**DEFAULT, **(settings_store.get(db, "sso") or {})}


def issuer(c: dict) -> str:
    p = c.get("provider", "entra")
    if p == "entra":
        return PROVIDERS["entra"]["issuer"].format(tenant=c.get("tenant", "").strip())
    if p == "google":
        return PROVIDERS["google"]["issuer"]
    return (c.get("issuer") or "").strip().rstrip("/")


def label(c: dict) -> str:
    return c.get("button") or f"Sign in with {PROVIDERS.get(c.get('provider'), PROVIDERS['oidc'])['label']}"


def public(c: dict) -> dict:
    out = {k: v for k, v in c.items() if k != "secrets"}
    out["has_secret"] = bool((c.get("secrets") or {}).get("client_secret"))
    return out


def validate(old: dict, v: dict) -> dict:
    """Checked values for a save; raises ValueError with a plain message."""
    c = {**DEFAULT, **old}
    for k in ("enabled", "trust_provider_mfa", "create_accounts"):
        if k in v:
            c[k] = bool(v[k])
    p = v.get("provider", c["provider"])
    if p not in PROVIDERS:
        raise ValueError("Provider: entra (Microsoft), google or oidc (any OpenID Connect provider).")
    c["provider"] = p
    t = str(v.get("tenant", c["tenant"]) or "").strip()
    if t in ("common", "organizations", "consumers"):
        raise ValueError("Microsoft tenant: use your own tenant ID, not 'common': only your organisation's accounts may sign in.")
    if p == "entra" and t and not re.fullmatch(r"[0-9a-fA-F-]{36}|[a-z0-9.-]+\.[a-z]{2,}", t):
        raise ValueError("Microsoft tenant: the Directory (tenant) ID from Entra ID, e.g. 72f988bf-86f1-41af-91ab-2d7cd011db47, or your domain.")
    c["tenant"] = t
    iss = str(v.get("issuer", c["issuer"]) or "").strip()
    if p == "oidc" and iss and not re.fullmatch(r"https://[^\s]+", iss):
        raise ValueError("Issuer: the provider's https:// address (its /.well-known/openid-configuration must open).")
    c["issuer"] = iss
    cid = str(v.get("client_id", c["client_id"]) or "").strip()
    if cid and not re.fullmatch(r"[A-Za-z0-9._@:/-]{4,200}", cid):
        raise ValueError("Client ID: as shown at the provider (letters, digits and . _ - : / @).")
    c["client_id"] = cid
    sec = dict(c.get("secrets") or {})
    if (v.get("client_secret") or "").strip():
        sec["client_secret"] = mailer.seal(v["client_secret"].strip())
    if v.get("clear_client_secret"):
        sec.pop("client_secret", None)
    c["secrets"] = sec
    c["button"] = str(v.get("button", c["button"]) or "")[:60]
    pw = v.get("passwords", c["passwords"])
    if pw not in ("everyone", "admins_only"):
        raise ValueError("Passwords: everyone (both ways work) or admins_only (everyone else must use single sign-on).")
    c["passwords"] = pw
    doms = v.get("create_domains", c["create_domains"])
    doms = [d.strip().lower().lstrip("@") for d in (doms.split(",") if isinstance(doms, str) else doms) if str(d).strip()]
    for d in doms:
        if not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", d):
            raise ValueError(f"E-mail domain {d!r}: like fastpay.example")
    c["create_domains"] = doms
    gr = v.get("group_roles", c["group_roles"]) or {}
    for g, r in gr.items():
        if r not in roles.PROFILES:
            raise ValueError(f"Group {g}: unknown role {r!r}. Roles: {', '.join(roles.NAMES)}")
    c["group_roles"] = {str(g).strip()[:200]: r for g, r in gr.items() if str(g).strip()}
    c["group_claim"] = re.sub(r"[^A-Za-z0-9_.:/-]", "", str(v.get("group_claim", c["group_claim"]) or "groups"))[:80] or "groups"
    mc = v.get("match_claims", c["match_claims"])
    c["match_claims"] = [m for m in (mc if isinstance(mc, list) else str(mc).split(",")) if re.fullmatch(r"[a-z_]{2,40}", str(m).strip())][:5] or DEFAULT["match_claims"]
    if c["enabled"]:
        if not (issuer(c) and "{" not in issuer(c) and c["client_id"] and sec.get("client_secret")):
            raise ValueError("To switch single sign-on on, fill in the provider (tenant ID or issuer), the client ID and the client secret.")
        if c["create_accounts"] and not (doms and c["group_roles"]):
            raise ValueError("Creating accounts needs the allowed e-mail domains and at least one group → role mapping.")
    return c


# ------------------------------------------------------------------ provider metadata
def _client() -> httpx.Client:
    return httpx.Client(timeout=10, follow_redirects=False)


def discovery(c: dict) -> dict:
    url = issuer(c) + "/.well-known/openid-configuration"
    hit = _cache.get(url)
    if hit and time.time() - hit[0] < 3600:
        return hit[1]
    try:
        with _client() as h:
            r = h.get(url)
        r.raise_for_status()
        d = r.json()
    except (httpx.HTTPError, ValueError) as e:
        raise SsoError(f"Couldn't read the provider's settings ({url}): {type(e).__name__}. Check the tenant ID or issuer.") from e
    for k in ("authorization_endpoint", "token_endpoint", "jwks_uri", "issuer"):
        if not d.get(k):
            raise SsoError(f"The provider's settings have no {k}.")
    _cache[url] = (time.time(), d)
    return d


def _jwks(d: dict, refresh: bool = False) -> jwt.PyJWKSet:
    url = d["jwks_uri"]
    hit = _cache.get(url)
    if hit and not refresh and time.time() - hit[0] < 3600:
        return jwt.PyJWKSet.from_dict(hit[1])
    with _client() as h:
        r = h.get(url)
    r.raise_for_status()
    _cache[url] = (time.time(), r.json())
    return jwt.PyJWKSet.from_dict(r.json())


# ------------------------------------------------------------------ the flow
def start(c: dict, redirect_uri: str, master: str, next_: str = "/") -> tuple[str, str]:
    """→ (provider URL to send the person to, signed state cookie)."""
    d = discovery(c)
    state, nonce, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    q = httpx.QueryParams({"client_id": c["client_id"], "response_type": "code", "redirect_uri": redirect_uri, "scope": c.get("scopes") or DEFAULT["scopes"],
                           "state": state, "nonce": nonce, "code_challenge": challenge, "code_challenge_method": "S256", "response_mode": "query"})
    cookie = jwt.encode({"s": state, "n": nonce, "v": verifier, "next": next_ if re.fullmatch(r"/[a-z]*", next_ or "") else "/", "r": redirect_uri,
                         "exp": datetime.now(timezone.utc) + timedelta(minutes=10)}, master, algorithm="HS256")
    return f"{d['authorization_endpoint']}?{q}", cookie


def finish(c: dict, code: str, state: str, cookie: str, master: str) -> tuple[dict, str]:
    """The provider sent the person back: → (verified ID-token claims, where to go next)."""
    try:
        st = jwt.decode(cookie or "", master, algorithms=["HS256"])
    except jwt.PyJWTError:
        raise SsoError("The sign-in took too long or was started in another browser. Start again.")
    if not secrets.compare_digest(st.get("s", ""), state or ""):
        raise SsoError("The sign-in reply doesn't match this browser's request. Start again.")
    d = discovery(c)
    try:
        secret = _sv.unseal("sso/oidc/client-secret", c["secrets"]["client_secret"], mailer.unseal, "single sign-on")
    except (KeyError, ValueError):
        raise SsoError("Single sign-on has no client secret. An administrator must enter it in System settings › Sign-in.")
    try:
        with _client() as h:
            r = h.post(d["token_endpoint"], data={"grant_type": "authorization_code", "code": code, "redirect_uri": st["r"], "client_id": c["client_id"],
                                                 "client_secret": secret, "code_verifier": st["v"]}, headers={"Accept": "application/json"})
    except httpx.HTTPError as e:
        raise SsoError(f"Couldn't reach the provider to finish signing in ({type(e).__name__}).") from e
    if r.status_code != 200:
        try:
            why = r.json().get("error_description") or r.json().get("error") or ""
        except ValueError:
            why = ""
        raise SsoError(f"The provider refused the sign-in ({r.status_code}{': ' + why.splitlines()[0][:160] if why else ''}). "
                       "Check the client ID, secret and redirect address registered at the provider.")
    idt = (r.json() or {}).get("id_token")
    if not idt:
        raise SsoError("The provider sent no ID token.")
    claims = verify(c, d, idt)
    if not secrets.compare_digest(str(claims.get("nonce", "")), st["n"]):
        raise SsoError("The ID token wasn't issued for this sign-in (nonce). Start again.")
    return claims, st.get("next") or "/"


def verify(c: dict, d: dict, token: str) -> dict:
    try:
        kid = jwt.get_unverified_header(token).get("kid")
    except jwt.PyJWTError:
        raise SsoError("The provider sent an ID token FastCC can't read.")
    keyset = _jwks(d)
    key = next((k for k in keyset.keys if k.key_id == kid), None) or next((k for k in _jwks(d, refresh=True).keys if k.key_id == kid), None)
    if key is None:
        raise SsoError("The ID token is signed with a key the provider doesn't publish.")
    try:
        return jwt.decode(token, key.key, algorithms=["RS256", "RS384", "RS512", "ES256", "PS256"], audience=c["client_id"], issuer=d["issuer"],
                          leeway=60, options={"require": ["exp", "iat", "iss", "aud", "sub"]})
    except jwt.ExpiredSignatureError:
        raise SsoError("The ID token has expired: check the server's clock, then start again.")
    except jwt.InvalidAudienceError:
        raise SsoError("The ID token is for another application (client ID doesn't match).")
    except jwt.InvalidIssuerError:
        raise SsoError("The ID token comes from another tenant or provider.")
    except jwt.PyJWTError as e:
        raise SsoError(f"The ID token isn't valid ({type(e).__name__}).")


def account_for(db: Session, c: dict, claims: dict) -> User:
    """The FastCC account these claims belong to (links it on first use; creates it only when allowed)."""
    subject = f"{claims['iss']}|{claims['sub']}"[:200]
    u = db.scalar(select(User).where(User.sso_subject == subject))
    ident = next((str(claims[k]).strip().lower() for k in c.get("match_claims") or DEFAULT["match_claims"] if claims.get(k)), "")
    if u is None and ident:
        u = db.scalar(select(User).where(func.lower(User.email) == ident))
    if c.get("provider") == "google" and claims.get("email") and claims.get("email_verified") is False:
        raise SsoError("Google says this e-mail address isn't verified.")
    role = mapped_role(c, claims)
    if u is None:
        dom = ident.rsplit("@", 1)[-1] if "@" in ident else ""
        if not (c.get("create_accounts") and dom in (c.get("create_domains") or []) and role):
            raise SsoError(f"No active FastCC account uses {ident or 'this account'}. Ask an administrator to add you "
                           "(Staff & access, with this e-mail address).")
        base = re.sub(r"[^a-z0-9._-]", "", ident.split("@")[0])[:34] or "user"
        name, n = base, 1
        while db.scalar(select(User).where(User.username == name)):
            n += 1
            name = f"{base}{n}"
        b, j = roles.split(role)
        u = User(username=name, full_name=str(claims.get("name") or name)[:120], role=b, job_role=j, email=ident, password_hash="", must_change_password=False,
                 status="offline" if b == "agent" else "available")
        db.add(u)
        db.flush()
        u._sso_created = True
    if not u.active:
        raise SsoError("This FastCC account is disabled. Ask an administrator.")
    if u.sso_subject and u.sso_subject != subject:
        raise SsoError("This FastCC account is linked to a different account at the provider. Ask an administrator.")
    u.sso_subject = subject
    if role and roles.profile_name(u) != role:
        old = roles.profile_name(u)
        b, j = roles.split(role)
        if not (u.role == "admin" and not u.job_role and b != "admin"):   # never demote a full administrator from the provider side
            u.role, u.job_role = b, j
            u._sso_role_change = (old, role)
    return u


def mapped_role(c: dict, claims: dict) -> str | None:
    gm = c.get("group_roles") or {}
    if not gm:
        return None
    got = claims.get(c.get("group_claim") or "groups") or []
    if isinstance(got, str):
        got = [got]
    got = list(got) + list(claims.get("roles") or [])
    # the most powerful matching role wins, in the order of roles.NAMES reversed by privilege
    order = ["admin", "security_admin", "telephony_admin", "crm_admin", "manager", "compliance", "kyc_officer", "auditor", "management", "supervisor", "agent", "office"]
    hits = {gm[g] for g in got if g in gm}
    return next((r for r in order if r in hits), None)


def mfa_from_provider(c: dict, claims: dict) -> bool:
    amr = claims.get("amr") or []
    return bool(c.get("trust_provider_mfa")) and any(a in ("mfa", "otp", "hwk", "fido", "sc", "swk") for a in amr)


def redacted(claims: dict) -> str:
    """For the audit log: which account, never the token."""
    return json.dumps({k: claims.get(k) for k in ("iss", "email", "preferred_username", "amr") if claims.get(k)})[:300]
