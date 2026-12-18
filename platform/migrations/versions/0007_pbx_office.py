"""PBX: per-person phone settings (forwarding, do not disturb, follow-me, voicemail); Office role needs no schema change

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-18 12:00:00
"""
from alembic import op
import sqlalchemy as sa


revision = '0007'
down_revision = '0006'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('users') as b:
        b.add_column(sa.Column('phone_settings', sa.JSON(), nullable=True))


def downgrade():
    with op.batch_alter_table('users') as b:
        b.drop_column('phone_settings')
