"""Service line on call records (the FastPay number's service, Phone system > Numbers)

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-24 14:00:00
"""
from alembic import op
import sqlalchemy as sa


revision = '0010'
down_revision = '0009'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('calls') as b:
        b.add_column(sa.Column('service_line', sa.String(length=40), nullable=True))


def downgrade():
    with op.batch_alter_table('calls') as b:
        b.drop_column('service_line')
