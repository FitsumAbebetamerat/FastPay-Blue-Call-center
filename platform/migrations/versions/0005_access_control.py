"""access control (lockout, password policy, two-step sign-in, session version); adverse media; identity-verification sessions; AI voice agent sessions

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-17 17:00:00
"""
from alembic import op
import sqlalchemy as sa


revision = '0005'
down_revision = '0004'
branch_labels = None
depends_on = None

USER_COLS = [
    sa.Column('last_login_at', sa.DateTime(), nullable=True),
    sa.Column('failed_logins', sa.Integer(), nullable=False, server_default='0'),
    sa.Column('locked_until', sa.DateTime(), nullable=True),
    sa.Column('must_change_password', sa.Boolean(), nullable=False, server_default=sa.false()),
    sa.Column('password_changed_at', sa.DateTime(), nullable=True),
    sa.Column('password_history', sa.JSON(), nullable=True),
    sa.Column('mfa_secret', sa.String(length=200), nullable=True),
    sa.Column('mfa_enabled', sa.Boolean(), nullable=False, server_default=sa.false()),
    sa.Column('mfa_last_step', sa.Integer(), nullable=True),
    sa.Column('session_version', sa.Integer(), nullable=False, server_default='0'),
]


def upgrade():
    with op.batch_alter_table('users') as b:
        for c in USER_COLS:
            b.add_column(c)
    op.execute("UPDATE users SET password_changed_at = created_at WHERE password_changed_at IS NULL")
    with op.batch_alter_table('customers') as b:
        b.add_column(sa.Column('adverse_media_status', sa.String(length=20), nullable=False, server_default='not_screened'))
        b.add_column(sa.Column('adverse_media_checked_at', sa.DateTime(), nullable=True))
    op.create_table('adverse_media_findings',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('tenant_id', sa.String(length=40), nullable=False),
        sa.Column('customer_id', sa.String(length=20), sa.ForeignKey('customers.id'), nullable=False),
        sa.Column('source', sa.String(length=40), nullable=False),
        sa.Column('ref', sa.String(length=300), nullable=False),
        sa.Column('headline', sa.String(length=300), nullable=False),
        sa.Column('url', sa.String(length=500), nullable=True),
        sa.Column('publisher', sa.String(length=120), nullable=True),
        sa.Column('published_on', sa.Date(), nullable=True),
        sa.Column('category', sa.String(length=30), nullable=False),
        sa.Column('severity', sa.String(length=10), nullable=False),
        sa.Column('summary', sa.Text(), nullable=True),
        sa.Column('subject_name', sa.String(length=160), nullable=True),
        sa.Column('name_score', sa.Float(), nullable=True),
        sa.Column('status', sa.String(length=20), nullable=False),
        sa.Column('created_by', sa.String(length=80), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('reviewed_by', sa.String(length=80), nullable=True),
        sa.Column('reviewed_at', sa.DateTime(), nullable=True),
        sa.Column('review_note', sa.Text(), nullable=True),
        sa.Column('second_reviewer', sa.String(length=80), nullable=True),
        sa.Column('case_id', sa.String(length=20), sa.ForeignKey('cases.id'), nullable=True),
        sa.PrimaryKeyConstraint('id'))
    op.create_index('ix_adverse_media_findings_customer_id', 'adverse_media_findings', ['customer_id'])
    op.create_index('ix_adverse_media_ref', 'adverse_media_findings', ['customer_id', 'ref'], unique=True)
    op.create_table('idv_sessions',
        sa.Column('id', sa.String(length=30), nullable=False),
        sa.Column('tenant_id', sa.String(length=40), nullable=False),
        sa.Column('customer_id', sa.String(length=20), sa.ForeignKey('customers.id'), nullable=False),
        sa.Column('document_id', sa.Integer(), sa.ForeignKey('kyc_documents.id'), nullable=True),
        sa.Column('provider', sa.String(length=40), nullable=False),
        sa.Column('vendor_ref', sa.String(length=120), nullable=True),
        sa.Column('link', sa.String(length=500), nullable=True),
        sa.Column('status', sa.String(length=20), nullable=False),
        sa.Column('results', sa.JSON(), nullable=True),
        sa.Column('created_by', sa.String(length=80), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('completed_at', sa.DateTime(), nullable=True),
        sa.Column('case_id', sa.String(length=20), sa.ForeignKey('cases.id'), nullable=True),
        sa.PrimaryKeyConstraint('id'))
    op.create_index('ix_idv_sessions_customer_id', 'idv_sessions', ['customer_id'])
    op.create_table('voice_sessions',
        sa.Column('id', sa.String(length=40), nullable=False),
        sa.Column('tenant_id', sa.String(length=40), nullable=False),
        sa.Column('ivr_session_id', sa.String(length=40), nullable=True),
        sa.Column('call_external_id', sa.String(length=80), nullable=True),
        sa.Column('language', sa.String(length=20), nullable=False),
        sa.Column('customer_id', sa.String(length=20), sa.ForeignKey('customers.id'), nullable=True),
        sa.Column('intent', sa.String(length=60), nullable=True),
        sa.Column('state', sa.JSON(), nullable=False),
        sa.Column('transcript', sa.JSON(), nullable=False),
        sa.Column('status', sa.String(length=20), nullable=False),
        sa.Column('outcome', sa.String(length=30), nullable=True),
        sa.Column('handover_reason', sa.String(length=200), nullable=True),
        sa.Column('queue', sa.String(length=40), nullable=True),
        sa.Column('priority', sa.Integer(), nullable=False),
        sa.Column('test', sa.Boolean(), nullable=False),
        sa.Column('created_by', sa.String(length=80), nullable=True),
        sa.Column('started_at', sa.DateTime(), nullable=False),
        sa.Column('ended_at', sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint('id'))


def downgrade():
    op.drop_table('voice_sessions')
    op.drop_table('idv_sessions')
    op.drop_table('adverse_media_findings')
    with op.batch_alter_table('customers') as b:
        b.drop_column('adverse_media_checked_at')
        b.drop_column('adverse_media_status')
    with op.batch_alter_table('users') as b:
        for c in reversed(USER_COLS):
            b.drop_column(c.name)
