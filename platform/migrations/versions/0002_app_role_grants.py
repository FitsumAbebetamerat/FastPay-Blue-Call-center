"""Least-privilege grants for the application role, and an append-only audit log.

The app connects as `cc_app`. It may read and write business tables but can only
INSERT and SELECT on audit_log, so nobody using the app's credentials can alter
or delete the audit trail. Runs only on PostgreSQL, and only if the role exists.

Revision ID: 0002
Revises: 0001
"""
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

TABLES = ["users", "customers", "calls", "cases", "transfer_snapshots", "service_requests"]


def upgrade():
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute(f"""
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cc_app') THEN
        GRANT USAGE ON SCHEMA public TO cc_app;
        GRANT SELECT, INSERT, UPDATE ON {", ".join(TABLES)} TO cc_app;
        GRANT SELECT, INSERT ON audit_log TO cc_app;
        REVOKE UPDATE, DELETE, TRUNCATE ON audit_log FROM cc_app;
        GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO cc_app;
        -- tables added by later migrations get the same rights automatically
        ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE ON TABLES TO cc_app;
        ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO cc_app;
      END IF;
    END $$;""")


def downgrade():
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute(f"""
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cc_app') THEN
        REVOKE ALL ON {", ".join(TABLES)}, audit_log FROM cc_app;
        ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE SELECT, INSERT, UPDATE ON TABLES FROM cc_app;
        ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE USAGE, SELECT ON SEQUENCES FROM cc_app;
      END IF;
    END $$;""")
