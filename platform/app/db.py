from collections.abc import Iterator

from sqlalchemy import String, create_engine, event
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, Session, sessionmaker, with_loader_criteria

from .config import get_settings


class Base(DeclarativeBase):
    pass


# ---- Tenancy (8.4.7) -------------------------------------------------------------------------------------------
# Every tenant-owned table mixes in Tenanted. A session carries its tenant in session.info["tenant"]:
#   NONE  (web requests before sign-in)  -> every tenant-owned query returns nothing and nothing can be written
#   "<id>" (after sign-in, or a job/phone-system call working for one tenant) -> only that tenant's rows, new rows get it
#   ALL   (system work across tenants: the phone-system bundle, the migration tool) -> no filter; must be asked for
#   None  (sessions opened by code outside a request: jobs set a tenant before touching data)
# The filter is added to every ORM SELECT, UPDATE and DELETE, including db.get(), joins, subqueries and aliases.
# PostgreSQL also has row-level security on the same column (migration 0011) as a second wall.

class Tenanted:
    """Mixin: this table's rows belong to one tenant. Each table also declares its own tenant_id column (same type)."""
    tenant_id: Mapped[str] = mapped_column(String(40), default="fastpay", index=True)


class TenantError(PermissionError):
    pass


ALL = "*"
NONE = "-none-"                     # no real tenant id can start with a dash (tenants.SLUG)


def _guc(tenant: str | None) -> str:
    return NONE if tenant == NONE else "*" if tenant in (None, ALL) else tenant


def scope(db: Session, tenant: str | None) -> Session:
    db.info["tenant"] = tenant
    if db.in_transaction() and db.get_bind().dialect.name == "postgresql":
        db.connection().exec_driver_sql("SELECT set_config('app.tenant', %s, true)", (_guc(tenant),))
    return db


@event.listens_for(Session, "after_begin")
def _tenant_guc(session, transaction, connection):
    """PostgreSQL row-level security (migration 0011) reads app.tenant: set it at the start of every transaction."""
    if connection.dialect.name == "postgresql":
        connection.exec_driver_sql("SELECT set_config('app.tenant', %s, true)", (_guc(session.info.get("tenant")),))


class as_tenant:
    """Work for another tenant for a moment (platform administrator creating a tenant): flushes inside, then restores."""
    def __init__(self, db: Session, tenant: str):
        self.db, self.t = db, tenant

    def __enter__(self) -> Session:
        self.db.flush()
        self.old = self.db.info.get("tenant")
        scope(self.db, self.t)
        return self.db

    def __exit__(self, *exc):
        if exc[0] is None:
            self.db.flush()
        scope(self.db, self.old)


def tenant_of(db: Session, default: str | None = None) -> str | None:
    """The tenant this session works for, or `default` for system sessions."""
    t = db.info.get("tenant")
    return default if t in (None, ALL, NONE) else t


@event.listens_for(Session, "do_orm_execute")
def _tenant_filter(st):
    t = st.session.info.get("tenant")
    if st.execution_options.get("all_tenants") and t not in (None, ALL):
        # an explicit cross-tenant read (sign-in by user name, a signed link): PostgreSQL's row-level security must allow it too
        conn = st.session.connection()
        if conn.dialect.name == "postgresql":
            conn.exec_driver_sql("SELECT set_config('app.tenant', '*', true)")
            try:
                return st.invoke_statement().freeze()()      # fetched now, while the wider setting holds
            finally:
                conn.exec_driver_sql("SELECT set_config('app.tenant', %s, true)", (_guc(st.session.info.get("tenant")),))
        return
    if t is None or t == ALL or st.execution_options.get("all_tenants") or not (st.is_select or st.is_update or st.is_delete):
        return
    st.statement = st.statement.options(with_loader_criteria(Tenanted, lambda cls: cls.tenant_id == t, include_aliases=True))


@event.listens_for(Session, "before_flush")
def _tenant_stamp(session, ctx, instances):
    from sqlalchemy import inspect as _insp
    t = session.info.get("tenant")
    if t is None or t == ALL:
        return
    for o in session.new:
        if isinstance(o, Tenanted):
            if t == NONE:
                raise TenantError("No tenant: sign in first")
            if o.tenant_id is None:
                o.tenant_id = t
            elif o.tenant_id != t:
                raise TenantError(f"Row for another tenant refused ({type(o).__name__})")
    for o in session.dirty | session.deleted:
        if isinstance(o, Tenanted):
            h = _insp(o).attrs.tenant_id.history
            old = h.deleted[0] if h.deleted else o.tenant_id
            if old != t or (h.added and h.added[0] != t):
                raise TenantError(f"Row of another tenant can't be changed ({type(o).__name__})")


_engine = None
_Session = None


def engine():
    global _engine, _Session
    if _engine is None:
        from .secrets_service import secret
        url = secret("platform/database-url", "database") or get_settings().database_url   # 9.3: holds the DB password
        kw = {"connect_args": {"check_same_thread": False}} if url.startswith("sqlite") else {"pool_pre_ping": True, "pool_size": 10}
        _engine = create_engine(url, **kw)
        _Session = sessionmaker(_engine, expire_on_commit=False)
    return _engine


def reset_engine():
    """Tests: forget the cached engine after changing CC_DATABASE_URL."""
    global _engine, _Session
    if _engine is not None:
        _engine.dispose()
    _engine = _Session = None


def get_db() -> Iterator[Session]:
    """Web requests: no tenant until security.current_user (or a token check) sets one, so nothing leaks before sign-in."""
    engine()
    with _Session() as s:
        s.info["tenant"] = NONE
        yield s


def system_session(tenant: str | None = ALL) -> Session:
    engine()
    s = _Session()
    s.info["tenant"] = tenant
    return s


def upgrade_sqlite(eng) -> list[str]:
    """SQLite laptop installs: 8.4.7 made settings one row per (tenant, key). Rebuild the table once, keeping the values."""
    from sqlalchemy import inspect, text
    if eng.dialect.name != "sqlite":
        return []
    insp = inspect(eng)
    if not insp.has_table("settings"):
        return []
    pk = insp.get_pk_constraint("settings").get("constrained_columns") or []
    if "tenant_id" in pk:
        return []
    with eng.begin() as c:
        c.execute(text('ALTER TABLE settings RENAME TO settings_old'))
    from .models import Setting
    Setting.__table__.create(eng)
    with eng.begin() as c:
        c.execute(text("INSERT INTO settings (tenant_id, key, value, updated_by, updated_at) "
                       "SELECT COALESCE(tenant_id, 'fastpay'), key, value, updated_by, updated_at FROM settings_old"))
        c.execute(text('DROP TABLE settings_old'))
    return ["settings: one row per tenant and key"]


def add_missing_columns(eng) -> list[str]:
    """SQLite only (laptop installs): add columns that later releases put on existing tables, so an upgrade keeps its data.
    Servers use Alembic migrations instead."""
    from sqlalchemy import inspect, text

    from .models import Base
    if eng.dialect.name != "sqlite":
        return []
    added, insp = [], inspect(eng)
    with eng.begin() as c:
        for t in Base.metadata.sorted_tables:
            if not insp.has_table(t.name):
                continue
            have = {col["name"] for col in insp.get_columns(t.name)}
            for col in t.columns:
                if col.name in have:
                    continue
                ddl = col.type.compile(dialect=eng.dialect)
                default = col.server_default.arg if col.server_default is not None else None
                extra = f" DEFAULT '{default}'" if isinstance(default, str) else ""
                c.execute(text(f'ALTER TABLE "{t.name}" ADD COLUMN "{col.name}" {ddl}{extra}'))
                added.append(f"{t.name}.{col.name}")
    return added
