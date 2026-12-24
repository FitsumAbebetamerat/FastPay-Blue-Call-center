"""Tenants (8.4.7): several companies, brands or business units on one installation, each fully separate.

What keeps them apart
- Database: every tenant-owned row has tenant_id; app/db.py adds `tenant_id = <signed-in tenant>` to every ORM query and refuses
  writes into another tenant. PostgreSQL row-level security (migration 0011) repeats the rule inside the database.
- Settings: one row per (tenant, key); numbers, carriers, queues, dialing rules, emergency set-up, email server, channels,
  branding, time zone, currency, hours and holidays are therefore all per tenant.
- Phone system: one shared Asterisk; each tenant's queues, ring groups and contexts are named apart, numbers carry the tenant,
  staff phones carry their tenant (set_var), and outbound policy is decided per tenant by the platform (app/dialing_policy.py).
- Files: each tenant has its own folder (storage/tenants/<id>/; the default tenant keeps storage/), reached only through
  its tenant-filtered database row.
- Live updates are polled per request through the same filtered session, so they carry no other tenant's data.
"""
from __future__ import annotations

import re
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import db as dbm
from .models import TENANT, Tenant

SLUG = re.compile(r"^[a-z][a-z0-9-]{1,38}[a-z0-9]$")
DOMAIN = re.compile(r"^(?=.{4,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
CURRENCIES = ("USD", "EUR", "GBP", "ETB", "KES", "UGX", "TZS", "RWF", "NGN", "GHS", "ZAR", "XOF", "XAF", "EGP", "MAD", "AED", "SAR",
              "SOS", "DJF", "SSP", "SDG", "ERN", "CAD", "INR", "CNY")


def root(tenant: str | None) -> "Path":
    """File storage root of a tenant. The default tenant keeps the original layout (no move on upgrade); every other tenant
    has its own folder storage/tenants/<id>/, and files are only ever reached through their tenant-filtered database row."""
    import os
    from pathlib import Path
    base = Path(os.environ.get("CC_STORAGE_DIR", "./storage"))
    return base if tenant in (None, "", TENANT) else base / "tenants" / tenant


def ensure_default(db: Session) -> None:
    if db.get(Tenant, TENANT) is None:
        db.add(Tenant(id=TENANT, name="FastPay", active=True, created_at=datetime.utcnow()))
        db.commit()
    # 8.4.7 rename: installs still showing the old default product name get the new one (a name an admin chose is kept)
    from . import settings_store
    for t in active_ids(db) or [TENANT]:
        b = settings_store.get(db, "branding", tenant=t)
        if b.get("product_name") in ("FastPay Blue CC VoIP Phone System", "FastPay Blue") and b.get("short_name") in ("FastPay Blue", ""):
            settings_store.put(db, "branding", {"product_name": "Fast Blue CC", "short_name": "Fast Blue CC"}, "upgrade-8.4.7", tenant=t)
    db.commit()


def active_ids(db: Session) -> list[str]:
    """Active tenants, the default tenant first (it keeps the original phone-system names)."""
    ids = list(db.scalars(select(Tenant.id).where(Tenant.active.is_(True)).order_by(Tenant.id)))
    return sorted(ids, key=lambda t: (t != TENANT, t))


def for_each(db: Session):
    """Jobs: run once per active tenant with the session scoped to it."""
    for t in active_ids(db) or [TENANT]:
        dbm.scope(db, t)
        yield t
    dbm.scope(db, None)


def check(slug: str, name: str, domain: str | None) -> dict:
    slug, name, domain = (slug or "").strip().lower(), (name or "").strip(), (domain or "").strip().lower() or None
    if not SLUG.match(slug):
        raise ValueError("Tenant id: 3-40 lower-case letters, digits or dashes, starting with a letter")
    if not 2 <= len(name) <= 120:
        raise ValueError("Name: 2 to 120 characters")
    if domain and not DOMAIN.match(domain):
        raise ValueError("Domain: a host name such as cc.example.com")
    return {"id": slug, "name": name, "domain": domain}
