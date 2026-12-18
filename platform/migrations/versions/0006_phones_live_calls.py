"""browser phones (users.phone_type) and live calls on FastPay Blue

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-18 11:00:00
"""
from alembic import op
import sqlalchemy as sa


revision = '0006'
down_revision = '0005'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('users') as b:
        b.add_column(sa.Column('phone_type', sa.String(length=10), nullable=False, server_default='browser'))
    op.create_table(
        'live_calls',
        sa.Column('uniqueid', sa.String(length=80), primary_key=True),
        sa.Column('tenant_id', sa.String(length=40), nullable=False),
        sa.Column('direction', sa.String(length=10), nullable=False),
        sa.Column('state', sa.String(length=12), nullable=False),
        sa.Column('caller', sa.String(length=30), nullable=True),
        sa.Column('queue', sa.String(length=40), nullable=True),
        sa.Column('language', sa.String(length=20), nullable=True),
        sa.Column('intent', sa.String(length=60), nullable=True),
        sa.Column('priority', sa.Integer(), nullable=False),
        sa.Column('customer_id', sa.String(length=20), nullable=True),
        sa.Column('ivr_session', sa.String(length=40), nullable=True),
        sa.Column('agent_ext', sa.String(length=10), nullable=True),
        sa.Column('agent_id', sa.Integer(), nullable=True),
        sa.Column('started_at', sa.DateTime(), nullable=False),
        sa.Column('queued_at', sa.DateTime(), nullable=True),
        sa.Column('answered_at', sa.DateTime(), nullable=True),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
    )
    op.create_index('ix_live_calls_agent_ext', 'live_calls', ['agent_ext'])


def downgrade():
    op.drop_index('ix_live_calls_agent_ext', table_name='live_calls')
    op.drop_table('live_calls')
    with op.batch_alter_table('users') as b:
        b.drop_column('phone_type')
