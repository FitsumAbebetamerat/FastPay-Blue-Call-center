"""Alembic environment. Migrations run as the database owner role (CC_MIGRATION_DATABASE_URL);
the app itself connects as a restricted role (CC_DATABASE_URL)."""
import os

from alembic import context
from sqlalchemy import create_engine

from app.db import Base
from app import models  # noqa: F401  (registers tables)

url = os.environ.get("CC_MIGRATION_DATABASE_URL") or os.environ.get("CC_DATABASE_URL", "sqlite:///./cc_platform.db")


def run():
    engine = create_engine(url)
    with engine.connect() as conn:
        context.configure(connection=conn, target_metadata=Base.metadata, compare_type=True)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    context.configure(url=url, target_metadata=Base.metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()
else:
    run()
