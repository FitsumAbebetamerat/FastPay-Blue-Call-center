from collections.abc import Iterator

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .config import get_settings


class Base(DeclarativeBase):
    pass


_engine = None
_Session = None


def engine():
    global _engine, _Session
    if _engine is None:
        url = get_settings().database_url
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
    engine()
    with _Session() as s:
        yield s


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
