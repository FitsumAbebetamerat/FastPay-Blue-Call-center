"""8.6.1: updates for everyone (notices: audience, person, link, details; read marks), system issues, customer events

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-28 16:00:00
"""
from alembic import op
import sqlalchemy as sa


revision = '0015'
down_revision = '0014'
branch_labels = None
depends_on = None

POLICY = ("(coalesce(current_setting('app.tenant', true), '') IN ('', '*') OR tenant_id = current_setting('app.tenant', true))")
TABLES = ('notice_reads', 'system_issues', 'customer_events')


def _rls(table):
    if op.get_bind().dialect.name == 'postgresql':
        op.execute(f'ALTER TABLE {table} ENABLE ROW LEVEL SECURITY')
        op.execute(f'CREATE POLICY tenant_isolation ON {table} USING {POLICY} WITH CHECK {POLICY}')
        op.execute("DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cc_app') THEN "
                   f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO cc_app; "
                   "GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO cc_app; END IF; END $$")


def _t():
    return sa.Column('tenant_id', sa.String(40), nullable=False, server_default='fastpay')


def upgrade():
    with op.batch_alter_table('notices') as b:
        b.add_column(sa.Column('category', sa.String(12)))
        b.add_column(sa.Column('audience', sa.String(80)))
        b.add_column(sa.Column('user_id', sa.Integer))
        b.add_column(sa.Column('link', sa.String(200)))
        b.add_column(sa.Column('details', sa.JSON))
    op.create_index('ix_notices_user_id', 'notices', ['user_id'])
    op.create_table('notice_reads', sa.Column('id', sa.Integer, primary_key=True), _t(), sa.Column('user_id', sa.Integer, nullable=False),
                    sa.Column('notice_id', sa.Integer, nullable=False), sa.Column('at', sa.DateTime))
    op.create_index('ix_notice_reads_tenant_id', 'notice_reads', ['tenant_id'])
    op.create_index('ix_notice_read', 'notice_reads', ['user_id', 'notice_id'], unique=True)
    op.create_table('system_issues', sa.Column('id', sa.Integer, primary_key=True), _t(), sa.Column('code', sa.String(30), nullable=False),
                    sa.Column('key', sa.String(80), server_default=''), sa.Column('system', sa.String(20), nullable=False), sa.Column('severity', sa.String(10), nullable=False),
                    sa.Column('ref', sa.String(8), nullable=False), sa.Column('status', sa.String(10), server_default='open'), sa.Column('count', sa.Integer, server_default='1'),
                    sa.Column('first_seen', sa.DateTime), sa.Column('last_seen', sa.DateTime), sa.Column('detail', sa.Text), sa.Column('context', sa.JSON),
                    sa.Column('resolved_at', sa.DateTime), sa.Column('resolved_by', sa.String(80)))
    for c in ('tenant_id', 'code', 'ref', 'status', 'last_seen'):
        op.create_index(f'ix_system_issues_{c}', 'system_issues', [c])
    op.create_table('customer_events', sa.Column('id', sa.Integer, primary_key=True), _t(), sa.Column('customer_id', sa.String(20), nullable=False),
                    sa.Column('at', sa.DateTime), sa.Column('field', sa.String(30), nullable=False), sa.Column('old', sa.String(60)), sa.Column('new', sa.String(60)),
                    sa.Column('by', sa.String(80)), sa.Column('audience', sa.String(12), server_default='staff'))
    for c in ('tenant_id', 'customer_id', 'at'):
        op.create_index(f'ix_customer_events_{c}', 'customer_events', [c])
    for t in TABLES:
        _rls(t)


def downgrade():
    for t in reversed(TABLES):
        op.drop_table(t)
    op.drop_index('ix_notices_user_id', 'notices')
    with op.batch_alter_table('notices') as b:
        for c in ('details', 'link', 'user_id', 'audience', 'category'):
            b.drop_column(c)
