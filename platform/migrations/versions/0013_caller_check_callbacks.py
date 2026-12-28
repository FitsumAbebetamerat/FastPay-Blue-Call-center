"""8.5: customer title (agent greeting), call-backs, text messages

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-28 12:00:00
"""
from alembic import op
import sqlalchemy as sa


revision = '0013'
down_revision = '0012'
branch_labels = None
depends_on = None

POLICY = ("(coalesce(current_setting('app.tenant', true), '') IN ('', '*') OR tenant_id = current_setting('app.tenant', true))")


def _rls(table):
    if op.get_bind().dialect.name == 'postgresql':
        op.execute(f'ALTER TABLE {table} ENABLE ROW LEVEL SECURITY')
        op.execute(f'CREATE POLICY tenant_isolation ON {table} USING {POLICY} WITH CHECK {POLICY}')
        op.execute("DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cc_app') THEN "
                   f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO cc_app; "
                   "GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO cc_app; END IF; END $$")


def upgrade():
    with op.batch_alter_table('customers') as b:
        b.add_column(sa.Column('title', sa.String(16)))
    with op.batch_alter_table('calls') as b:
        b.add_column(sa.Column('is_test', sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_table('callbacks',
                    sa.Column('id', sa.Integer(), primary_key=True),
                    sa.Column('tenant_id', sa.String(40), nullable=False, server_default='fastpay'),
                    sa.Column('phone', sa.String(30), nullable=False), sa.Column('customer_id', sa.String(20)),
                    sa.Column('queue', sa.String(40)), sa.Column('language', sa.String(20)), sa.Column('reason', sa.String(60)),
                    sa.Column('source', sa.String(20), nullable=False), sa.Column('call_external_id', sa.String(80)),
                    sa.Column('waited_s', sa.Integer(), nullable=False, server_default='0'),
                    sa.Column('status', sa.String(12), nullable=False, server_default='due'),
                    sa.Column('attempts', sa.Integer(), nullable=False, server_default='0'),
                    sa.Column('due_at', sa.DateTime(), nullable=False), sa.Column('created_at', sa.DateTime(), nullable=False),
                    sa.Column('claimed_by', sa.Integer()), sa.Column('claimed_at', sa.DateTime()), sa.Column('done_at', sa.DateTime()),
                    sa.Column('note', sa.String(200)), sa.Column('notified', sa.Boolean(), nullable=False, server_default=sa.false()))
    for c in ('tenant_id', 'call_external_id', 'status', 'due_at', 'created_at'):
        op.create_index(f'ix_callbacks_{c}', 'callbacks', [c])
    op.create_table('sms_messages',
                    sa.Column('id', sa.Integer(), primary_key=True),
                    sa.Column('tenant_id', sa.String(40), nullable=False, server_default='fastpay'),
                    sa.Column('to_masked', sa.String(30), nullable=False), sa.Column('purpose', sa.String(20), nullable=False),
                    sa.Column('channel', sa.String(10), nullable=False, server_default='sms'), sa.Column('provider', sa.String(20), nullable=False),
                    sa.Column('status', sa.String(10), nullable=False), sa.Column('error', sa.String(200)), sa.Column('provider_id', sa.String(80)),
                    sa.Column('created_at', sa.DateTime(), nullable=False))
    for c in ('tenant_id', 'created_at'):
        op.create_index(f'ix_sms_messages_{c}', 'sms_messages', [c])
    _rls('callbacks')
    _rls('sms_messages')


def downgrade():
    op.drop_table('sms_messages')
    op.drop_table('callbacks')
    with op.batch_alter_table('calls') as b:
        b.drop_column('is_test')
    with op.batch_alter_table('customers') as b:
        b.drop_column('title')
