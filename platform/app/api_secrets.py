"""9.3: credential inventory for administrators. Names, where each credential lives, set or not, valid or not, when it was last
used and what moving it to AWS involves. Never a value, a length or a fingerprint."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from . import secrets_service as _sv
from .db import get_db
from .models import User
from .security import audit, require

router = APIRouter(prefix="/api/system")


def stored_state(db: Session) -> dict[str, bool]:
    """Which page-entered secrets are saved for this tenant (True/False), from the encrypted settings, without decrypting them."""
    from . import channels, integrations, mailer, sso
    out: dict[str, bool] = {}
    ic = integrations.cfg(db)
    for sec, fields in integrations.SECRET_FIELDS.items():
        for f in fields:
            out[f"integrations/{sec.replace('_', '-')}/{f.replace('_', '-')}"] = bool((ic.get(sec) or {}).get(f))
    cc = channels.cfg(db)
    for ch, fields in channels.SECRET_FIELDS.items():
        for f in fields:
            out[f"channels/{ch}/{f.replace('_', '-')}"] = bool(((cc.get(ch) or {}).get("secrets") or {}).get(f))
    ms = mailer.cfg(db).get("secrets") or {}
    out["email/smtp/password"] = bool(ms.get("password"))
    out["email/oauth/client-secret"] = bool(ms.get("client_secret"))
    out["email/oauth/refresh-token"] = bool(ms.get("refresh_token"))
    out["sso/oidc/client-secret"] = bool((sso.cfg(db).get("secrets") or {}).get("client_secret"))
    return out


@router.get("/secrets")
def inventory(request: Request, user: User = Depends(require("admin")), db: Session = Depends(get_db),
              svc: _sv.SecretsService = Depends(_sv.get_secrets)):
    rows = svc.inventory(stored_state(db))
    audit(db, user, "credentials_viewed", "inventory", f"{len(rows)} names, no values", request.client.host if request.client else None)
    db.commit()
    from .secrets_service import aws
    return {"environment": svc.environment, "provider": svc.provider.health(), "aws_adapter": {"prepared": True, "enabled": aws.ENABLED},
            "naming": "fastcc/<environment>/<domain>/<name>", "credentials": rows, "files": _sv.FILES,
            "recent_failures": svc.audit.failures[-20:],
            "summary": {"total": len(rows), "missing": sum(r["status"] == "missing" for r in rows),
                        "invalid": sum(r["status"] == "invalid" for r in rows)}}


@router.get("/secrets/sealed")
def sealed_state(request: Request, user: User = Depends(require("admin")), db: Session = Depends(get_db)):
    """9.3: what each saved secret is sealed with (current key, an earlier key, an old format, unreadable). States only, never values.
    Re-sealing is done on the server: sudo fastpay-blue rotate-key … (or python -m app.rotate --apply)."""
    from . import db as dbm
    from .rotate import scan
    with dbm.system_session() as sdb:
        r = scan(sdb, apply=False)
    mine = [x for x in r["items"] if x["where"].startswith(user.tenant_id + ":")]
    audit(db, user, "credentials_viewed", "sealed", f"{len(mine)} saved values, states only", request.client.host if request.client else None)
    db.commit()
    return {"summary": dict(__import__("collections").Counter(x["state"] for x in mine)), "to_reseal": sum(x["state"] != "current" for x in mine),
            "items": [x for x in mine if x["state"] != "current"], "how": "sudo fastpay-blue rotate-key platform|phone|recording, or python -m app.rotate --apply"}
