"""Email: outbox with retries and delivery log, password reset links, staff email addresses

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-24 10:00:00
"""
from alembic import op
import sqlalchemy as sa


revision = '0008'
down_revision = '0007'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('users') as b:
        b.add_column(sa.Column('email', sa.String(length=254), nullable=True))
    op.create_table(
        'email_outbox',
        sa.Column('id', sa.String(length=32), primary_key=True),
        sa.Column('tenant_id', sa.String(length=40), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('kind', sa.String(length=20), nullable=False),
        sa.Column('to_addr', sa.String(length=1000), nullable=False),
        sa.Column('subject', sa.String(length=250), nullable=False),
        sa.Column('body', sa.Text(), nullable=False),
        sa.Column('attachments', sa.JSON(), nullable=True),
        sa.Column('status', sa.String(length=10), nullable=False),
        sa.Column('attempts', sa.Integer(), nullable=False),
        sa.Column('next_attempt_at', sa.DateTime(), nullable=True),
        sa.Column('last_error', sa.String(length=300), nullable=True),
        sa.Column('sent_at', sa.DateTime(), nullable=True),
        sa.Column('ref', sa.String(length=120), nullable=True),
    )
    for col in ('tenant_id', 'created_at', 'status', 'next_attempt_at'):
        op.create_index(f'ix_email_outbox_{col}', 'email_outbox', [col])
    op.create_table(
        'password_resets',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('token_hash', sa.String(length=64), nullable=False, unique=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('expires_at', sa.DateTime(), nullable=False),
        sa.Column('used_at', sa.DateTime(), nullable=True),
        sa.Column('ip', sa.String(length=45), nullable=True),
    )
    op.create_index('ix_password_resets_user_id', 'password_resets', ['user_id'])


def downgrade():
    op.drop_table('password_resets')
    for col in ('tenant_id', 'created_at', 'status', 'next_attempt_at'):
        op.drop_index(f'ix_email_outbox_{col}', table_name='email_outbox')
    op.drop_table('email_outbox')
    with op.batch_alter_table('users') as b:
        b.drop_column('email')
