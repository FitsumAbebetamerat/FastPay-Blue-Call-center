"""Switchboard (8.4.8): pause reason and time in status on users, supervisor-agent chats

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-24 19:00:00
"""
from alembic import op
import sqlalchemy as sa


revision = '0012'
down_revision = '0011'
branch_labels = None
depends_on = None

POLICY = ("(coalesce(current_setting('app.tenant', true), '') IN ('', '*') OR tenant_id = current_setting('app.tenant', true))")


def upgrade():
    with op.batch_alter_table('users') as b:
        b.add_column(sa.Column('status_reason', sa.String(40)))
        b.add_column(sa.Column('status_since', sa.DateTime()))
    op.create_table('agent_chats',
                    sa.Column('id', sa.Integer(), primary_key=True),
                    sa.Column('tenant_id', sa.String(40), nullable=False, server_default='fastpay'),
                    sa.Column('agent_id', sa.Integer(), nullable=False), sa.Column('sender_id', sa.Integer(), nullable=False),
                    sa.Column('sender_name', sa.String(120), nullable=False), sa.Column('from_lead', sa.Boolean(), nullable=False),
                    sa.Column('body', sa.Text(), nullable=False), sa.Column('at', sa.DateTime(), nullable=False),
                    sa.Column('read_by_agent', sa.Boolean(), nullable=False), sa.Column('read_by_lead', sa.Boolean(), nullable=False))
    for c in ('tenant_id', 'agent_id', 'at'):
        op.create_index(f'ix_agent_chats_{c}', 'agent_chats', [c])
    if op.get_bind().dialect.name == 'postgresql':
        op.execute('ALTER TABLE agent_chats ENABLE ROW LEVEL SECURITY')
        op.execute(f'CREATE POLICY tenant_isolation ON agent_chats USING {POLICY} WITH CHECK {POLICY}')
        op.execute("DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cc_app') THEN "
                   "GRANT SELECT, INSERT, UPDATE, DELETE ON agent_chats TO cc_app; "
                   "GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO cc_app; END IF; END $$")


def downgrade():
    op.drop_table('agent_chats')
    with op.batch_alter_table('users') as b:
        b.drop_column('status_since')
        b.drop_column('status_reason')
