"""Tenants, tenant_id everywhere, settings per tenant, row-level security, outbound calls (spend) and notices (8.4.7)

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-24 18:00:00
"""
from alembic import op
import sqlalchemy as sa


revision = '0011'
down_revision = '0010'
branch_labels = None
depends_on = None

NEW_TID = ['case_notes', 'risk_assessments', 'kyc_documents', 'kyc_reviews', 'knowledge_chunks', 'ai_call_log', 'report_schedules',
           'report_runs', 'password_resets']
TENANTED = ['knowledge_chunks', 'screening_hits', 'voice_sessions', 'settings', 'risk_assessments', 'service_requests', 'channel_messages',
            'email_outbox', 'users', 'ivr_flows', 'ai_call_log', 'cases', 'adverse_media_findings', 'kyc_reviews', 'case_notes', 'kyc_documents',
            'password_resets', 'ivr_sessions', 'customers', 'audit_log', 'report_schedules', 'knowledge_docs', 'calls', 'watchlist_entries',
            'idv_sessions', 'transfer_snapshots', 'alerts', 'conversations', 'live_calls', 'report_runs', 'outbound_calls', 'notices']
# The app sets app.tenant for each transaction (app/db.py): a tenant id, '*' for system work across tenants, or '-none-'
# before sign-in. Unset (migrations, the admin shell) = no filter. The table owner (migration account) is not subject to it.
POLICY = ("(coalesce(current_setting('app.tenant', true), '') IN ('', '*') OR tenant_id = current_setting('app.tenant', true))")


def upgrade():
    with op.batch_alter_table('channel_messages') as b:          # internal notes ("note") didn't fit on PostgreSQL
        b.alter_column('direction', existing_type=sa.String(3), type_=sa.String(4), existing_nullable=False)
    op.create_table('tenants',
                    sa.Column('id', sa.String(40), primary_key=True), sa.Column('name', sa.String(120), nullable=False),
                    sa.Column('domain', sa.String(253), unique=True), sa.Column('active', sa.Boolean(), nullable=False, server_default=sa.true()),
                    sa.Column('created_at', sa.DateTime(), nullable=False, server_default=sa.func.now()))
    op.execute("INSERT INTO tenants (id, name, active) VALUES ('fastpay', 'FastPay', true)")
    for t in NEW_TID:
        with op.batch_alter_table(t) as b:
            b.add_column(sa.Column('tenant_id', sa.String(40), nullable=False, server_default='fastpay'))
        op.create_index(f'ix_{t}_tenant_id', t, ['tenant_id'])
    op.execute("UPDATE settings SET tenant_id = 'fastpay' WHERE tenant_id IS NULL")
    with op.batch_alter_table('settings') as b:
        b.alter_column('tenant_id', existing_type=sa.String(40), nullable=False, server_default='fastpay')
        b.drop_constraint('settings_pkey', type_='primary')
        b.create_primary_key('settings_pkey', ['tenant_id', 'key'])
    op.create_table('outbound_calls',
                    sa.Column('id', sa.Integer(), primary_key=True), sa.Column('tenant_id', sa.String(40), nullable=False, server_default='fastpay'),
                    sa.Column('uniqueid', sa.String(64), nullable=False), sa.Column('channel', sa.String(120)), sa.Column('username', sa.String(80)),
                    sa.Column('role', sa.String(20)), sa.Column('department', sa.String(60)), sa.Column('queues', sa.String(200)),
                    sa.Column('number', sa.String(20), nullable=False), sa.Column('country', sa.String(2)), sa.Column('prefix', sa.String(10)),
                    sa.Column('carrier', sa.String(80)), sa.Column('rate_per_min', sa.Float(), nullable=False, server_default='0'),
                    sa.Column('currency', sa.String(3), nullable=False, server_default='USD'),
                    sa.Column('max_seconds', sa.Integer(), nullable=False, server_default='0'),
                    sa.Column('emergency', sa.Boolean(), nullable=False, server_default=sa.false()),
                    sa.Column('status', sa.String(12), nullable=False, server_default='live'), sa.Column('reason', sa.String(200)),
                    sa.Column('started_at', sa.DateTime(), nullable=False), sa.Column('ended_at', sa.DateTime()),
                    sa.Column('billsec', sa.Integer(), nullable=False, server_default='0'), sa.Column('cost', sa.Float(), nullable=False, server_default='0'))
    op.create_index('ix_outbound_calls_tenant_id', 'outbound_calls', ['tenant_id'])
    op.create_index('ix_outbound_calls_uniqueid', 'outbound_calls', ['uniqueid'])
    op.create_index('ix_outbound_calls_username', 'outbound_calls', ['username'])
    op.create_index('ix_outbound_calls_started_at', 'outbound_calls', ['started_at'])
    op.create_index('ix_outbound_live', 'outbound_calls', ['tenant_id', 'status', 'started_at'])
    op.create_table('notices',
                    sa.Column('id', sa.Integer(), primary_key=True), sa.Column('tenant_id', sa.String(40), nullable=False, server_default='fastpay'),
                    sa.Column('kind', sa.String(20), nullable=False), sa.Column('severity', sa.String(10), nullable=False, server_default='warning'),
                    sa.Column('title', sa.String(200), nullable=False), sa.Column('body', sa.Text()), sa.Column('ref', sa.String(120)),
                    sa.Column('created_at', sa.DateTime(), nullable=False), sa.Column('acknowledged_by', sa.String(80)),
                    sa.Column('acknowledged_at', sa.DateTime()))
    op.create_index('ix_notices_tenant_id', 'notices', ['tenant_id'])
    op.create_index('ix_notices_ref', 'notices', ['ref'])
    op.create_index('ix_notices_created_at', 'notices', ['created_at'])
    if op.get_bind().dialect.name == 'postgresql':
        for t in TENANTED:
            op.execute(f'ALTER TABLE {t} ENABLE ROW LEVEL SECURITY')
            op.execute(f'CREATE POLICY tenant_isolation ON {t} USING {POLICY} WITH CHECK {POLICY}')
        op.execute("DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cc_app') THEN "
                   "GRANT SELECT, INSERT, UPDATE, DELETE ON tenants, outbound_calls, notices TO cc_app; "
                   "GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO cc_app; END IF; END $$")


def downgrade():
    if op.get_bind().dialect.name == 'postgresql':
        for t in TENANTED:
            if t in ('outbound_calls', 'notices'):
                continue
            op.execute(f'DROP POLICY IF EXISTS tenant_isolation ON {t}')
            op.execute(f'ALTER TABLE {t} DISABLE ROW LEVEL SECURITY')
    op.drop_table('notices')
    op.drop_table('outbound_calls')
    op.execute("DELETE FROM settings WHERE tenant_id <> 'fastpay'")
    with op.batch_alter_table('settings') as b:
        b.drop_constraint('settings_pkey', type_='primary')
        b.create_primary_key('settings_pkey', ['key'])
    for t in NEW_TID:
        op.drop_index(f'ix_{t}_tenant_id', t)
        with op.batch_alter_table(t) as b:
            b.drop_column('tenant_id')
    op.drop_table('tenants')
    op.execute("DELETE FROM channel_messages WHERE direction = 'note'")
    with op.batch_alter_table('channel_messages') as b:
        b.alter_column('direction', existing_type=sa.String(4), type_=sa.String(3), existing_nullable=False)
