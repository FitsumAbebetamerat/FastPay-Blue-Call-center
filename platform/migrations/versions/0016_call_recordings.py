"""8.6.3: each call's recording (played from the platform) and when the keep-recordings rule deleted it

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-29 10:00:00
"""
from alembic import op
import sqlalchemy as sa


revision = '0016'
down_revision = '0015'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('calls') as b:
        b.add_column(sa.Column('caller', sa.String(32)))
        b.add_column(sa.Column('recording', sa.String(160)))
        b.add_column(sa.Column('recording_purged_at', sa.DateTime))


def downgrade():
    with op.batch_alter_table('calls') as b:
        b.drop_column('recording_purged_at')
        b.drop_column('recording')
        b.drop_column('caller')
