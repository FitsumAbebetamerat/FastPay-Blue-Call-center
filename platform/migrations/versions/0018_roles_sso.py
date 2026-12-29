"""8.8: narrower roles (users.job_role) and single sign-on links (users.sso_subject)

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-29 18:00:00
"""
from alembic import op
import sqlalchemy as sa


revision = '0018'
down_revision = '0017'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('users', sa.Column('job_role', sa.String(30), nullable=True))
    op.add_column('users', sa.Column('sso_subject', sa.String(200), nullable=True))
    op.create_index('ix_users_sso_subject', 'users', ['sso_subject'])


def downgrade():
    op.drop_index('ix_users_sso_subject', 'users')
    op.drop_column('users', 'sso_subject')
    op.drop_column('users', 'job_role')
