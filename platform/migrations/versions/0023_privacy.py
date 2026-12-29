"""9.2: data requests, legal holds; the detected mood and reason of conversations

Revision ID: 0023
Revises: 0022
Create Date: 2026-12-30 14:00:00
"""
from alembic import op
import sqlalchemy as sa


revision = '0023'
down_revision = '0022'
branch_labels = None
depends_on = None

POLICY = ("(coalesce(current_setting('app.tenant', true), '') IN ('', '*') OR tenant_id = current_setting('app.tenant', true))")
TABLES = ('data_requests', 'legal_holds')


def _t():
    return sa.Column('tenant_id', sa.String(40), nullable=False, server_default='fastpay')


def upgrade():
    op.create_table('data_requests', sa.Column('id', sa.String(20), primary_key=True), _t(), sa.Column('customer_id', sa.String(20)),
                    sa.Column('kind', sa.String(12), nullable=False), sa.Column('channel', sa.String(12), nullable=False, server_default='phone'),
                    sa.Column('requester', sa.String(120)), sa.Column('details', sa.Text), sa.Column('corrections', sa.JSON),
                    sa.Column('status', sa.String(20), nullable=False, server_default='received'), sa.Column('received_at', sa.DateTime),
                    sa.Column('due_at', sa.DateTime, nullable=False), sa.Column('verified_by', sa.String(80)), sa.Column('verified_how', sa.String(200)),
                    sa.Column('assignee', sa.String(80)), sa.Column('prepared_by', sa.String(80)), sa.Column('outcome', sa.Text), sa.Column('refusal_reason', sa.Text),
                    sa.Column('export_file', sa.String(32)), sa.Column('closed_at', sa.DateTime), sa.Column('closed_by', sa.String(80)), sa.Column('history', sa.JSON))
    for c in ('tenant_id', 'customer_id', 'status', 'due_at'):
        op.create_index(f'ix_data_requests_{c}', 'data_requests', [c])
    op.create_table('legal_holds', sa.Column('id', sa.Integer, primary_key=True), _t(), sa.Column('scope', sa.String(14), nullable=False),
                    sa.Column('ref', sa.String(40), nullable=False), sa.Column('reason', sa.String(300), nullable=False), sa.Column('by', sa.String(80), nullable=False),
                    sa.Column('at', sa.DateTime), sa.Column('released_at', sa.DateTime), sa.Column('released_by', sa.String(80)))
    for c in ('tenant_id', 'ref'):
        op.create_index(f'ix_legal_holds_{c}', 'legal_holds', [c])
    op.add_column('conversations', sa.Column('intent', sa.String(40)))
    op.add_column('conversations', sa.Column('mood', sa.String(10)))
    if op.get_bind().dialect.name == 'postgresql':
        for t in TABLES:
            op.execute(f'ALTER TABLE {t} ENABLE ROW LEVEL SECURITY')
            op.execute(f'CREATE POLICY tenant_isolation ON {t} USING {POLICY} WITH CHECK {POLICY}')
            op.execute("DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cc_app') THEN "
                       f"GRANT SELECT, INSERT, UPDATE, DELETE ON {t} TO cc_app; END IF; END $$")


def downgrade():
    op.drop_column('conversations', 'mood')
    op.drop_column('conversations', 'intent')
    for t in reversed(TABLES):
        op.drop_table(t)
