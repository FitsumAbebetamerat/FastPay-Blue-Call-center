"""8.6: staff planning (shift types, shifts), outbound campaigns (campaigns, contacts), do-not-call, consent; AI state on
conversations (AI agent on WhatsApp, Telegram, email and SMS)

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-28 14:00:00
"""
from alembic import op
import sqlalchemy as sa


revision = '0014'
down_revision = '0013'
branch_labels = None
depends_on = None

POLICY = ("(coalesce(current_setting('app.tenant', true), '') IN ('', '*') OR tenant_id = current_setting('app.tenant', true))")
TABLES = ('shift_templates', 'shifts', 'campaigns', 'campaign_contacts', 'do_not_call', 'consents')


def _rls(table):
    if op.get_bind().dialect.name == 'postgresql':
        op.execute(f'ALTER TABLE {table} ENABLE ROW LEVEL SECURITY')
        op.execute(f'CREATE POLICY tenant_isolation ON {table} USING {POLICY} WITH CHECK {POLICY}')
        op.execute("DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cc_app') THEN "
                   f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO cc_app; "
                   "GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO cc_app; END IF; END $$")


def _tenant():
    return sa.Column('tenant_id', sa.String(40), nullable=False, server_default='fastpay')


def upgrade():
    op.create_table('shift_templates', sa.Column('id', sa.Integer, primary_key=True), _tenant(), sa.Column('name', sa.String(40), nullable=False),
                    sa.Column('start', sa.String(5), nullable=False), sa.Column('minutes', sa.Integer, nullable=False), sa.Column('breaks', sa.JSON),
                    sa.Column('color', sa.String(9)), sa.Column('active', sa.Boolean, server_default=sa.true()))
    op.create_index('ix_shift_templates_tenant_id', 'shift_templates', ['tenant_id'])
    op.create_table('shifts', sa.Column('id', sa.Integer, primary_key=True), _tenant(), sa.Column('user_id', sa.Integer, nullable=False),
                    sa.Column('day', sa.Date, nullable=False), sa.Column('start_at', sa.DateTime, nullable=False), sa.Column('end_at', sa.DateTime, nullable=False),
                    sa.Column('template_id', sa.Integer), sa.Column('breaks', sa.JSON), sa.Column('kind', sa.String(12), server_default='work'),
                    sa.Column('note', sa.String(120)), sa.Column('updated_by', sa.String(80)), sa.Column('updated_at', sa.DateTime))
    op.create_index('ix_shifts_tenant_id', 'shifts', ['tenant_id'])
    op.create_index('ix_shifts_user_id', 'shifts', ['user_id'])
    op.create_index('ix_shifts_day', 'shifts', ['day'])
    op.create_index('ix_shift_user_day', 'shifts', ['tenant_id', 'user_id', 'day'], unique=True)
    op.create_table('campaigns', sa.Column('id', sa.Integer, primary_key=True), _tenant(), sa.Column('name', sa.String(80), nullable=False),
                    sa.Column('purpose', sa.String(20), nullable=False), sa.Column('status', sa.String(10), server_default='draft'),
                    sa.Column('mode', sa.String(12), server_default='preview'), sa.Column('settings', sa.JSON), sa.Column('created_by', sa.String(80)),
                    sa.Column('created_at', sa.DateTime), sa.Column('updated_at', sa.DateTime))
    op.create_index('ix_campaigns_tenant_id', 'campaigns', ['tenant_id'])
    op.create_index('ix_campaigns_status', 'campaigns', ['status'])
    op.create_table('campaign_contacts', sa.Column('id', sa.Integer, primary_key=True), _tenant(), sa.Column('campaign_id', sa.Integer, nullable=False),
                    sa.Column('customer_id', sa.String(20)), sa.Column('phone', sa.String(30), nullable=False), sa.Column('name', sa.String(120)),
                    sa.Column('data', sa.JSON), sa.Column('status', sa.String(12), server_default='pending'), sa.Column('outcome', sa.String(20)),
                    sa.Column('attempts', sa.Integer, server_default='0'), sa.Column('next_at', sa.DateTime), sa.Column('last_at', sa.DateTime),
                    sa.Column('agent_id', sa.Integer), sa.Column('claimed_at', sa.DateTime), sa.Column('skip_reason', sa.String(60)),
                    sa.Column('note', sa.String(300)), sa.Column('promise', sa.JSON))
    for c in ('tenant_id', 'campaign_id', 'status', 'next_at'):
        op.create_index(f'ix_campaign_contacts_{c}', 'campaign_contacts', [c])
    op.create_table('do_not_call', sa.Column('id', sa.Integer, primary_key=True), _tenant(), sa.Column('digits', sa.String(20), nullable=False),
                    sa.Column('scope', sa.String(12), server_default='all'), sa.Column('reason', sa.String(120)), sa.Column('source', sa.String(20)),
                    sa.Column('added_by', sa.String(80)), sa.Column('added_at', sa.DateTime), sa.Column('expires_at', sa.DateTime))
    op.create_index('ix_do_not_call_tenant_id', 'do_not_call', ['tenant_id'])
    op.create_index('ix_do_not_call_digits', 'do_not_call', ['digits'])
    op.create_table('consents', sa.Column('id', sa.Integer, primary_key=True), _tenant(), sa.Column('customer_id', sa.String(20)),
                    sa.Column('digits', sa.String(20)), sa.Column('purpose', sa.String(20), nullable=False), sa.Column('channel', sa.String(12)),
                    sa.Column('status', sa.String(10), nullable=False), sa.Column('source', sa.String(40)), sa.Column('at', sa.DateTime), sa.Column('by', sa.String(80)))
    for c in ('tenant_id', 'customer_id', 'digits', 'at'):
        op.create_index(f'ix_consents_{c}', 'consents', [c])
    with op.batch_alter_table('conversations') as b:
        b.add_column(sa.Column('ai_state', sa.String(12)))
        b.add_column(sa.Column('ai_turns', sa.Integer, nullable=False, server_default='0'))
    for t in TABLES:
        _rls(t)


def downgrade():
    with op.batch_alter_table('conversations') as b:
        b.drop_column('ai_turns')
        b.drop_column('ai_state')
    for t in reversed(TABLES):
        op.drop_table(t)
