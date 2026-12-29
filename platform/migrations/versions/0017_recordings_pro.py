"""8.7: recordings after the call (compressed, encrypted, fingerprinted, waveform, transcript, legal hold), pauses, notes

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-29 11:00:00
"""
from alembic import op
import sqlalchemy as sa


revision = '0017'
down_revision = '0016'
branch_labels = None
depends_on = None

POLICY = ("(coalesce(current_setting('app.tenant', true), '') IN ('', '*') OR tenant_id = current_setting('app.tenant', true))")
TABLES = ('recordings', 'recording_pauses', 'recording_notes')


def _t():
    return sa.Column('tenant_id', sa.String(40), nullable=False, server_default='fastpay')


def upgrade():
    op.create_table('recordings', sa.Column('id', sa.Integer, primary_key=True), _t(), sa.Column('call_id', sa.Integer, nullable=False),
                    sa.Column('file', sa.String(180), nullable=False), sa.Column('original', sa.String(180)), sa.Column('fmt', sa.String(10)),
                    sa.Column('encrypted', sa.Boolean), sa.Column('channels', sa.Integer), sa.Column('seconds', sa.Float), sa.Column('bytes', sa.Integer),
                    sa.Column('sha256', sa.String(64)), sa.Column('audio_sha256', sa.String(64)), sa.Column('peaks', sa.JSON),
                    sa.Column('processed_at', sa.DateTime), sa.Column('error', sa.String(300)), sa.Column('legal_hold', sa.Boolean),
                    sa.Column('hold_reason', sa.String(200)), sa.Column('hold_by', sa.String(80)), sa.Column('hold_at', sa.DateTime),
                    sa.Column('transcript_status', sa.String(16)), sa.Column('transcript', sa.JSON), sa.Column('transcript_text', sa.Text), sa.Column('summary', sa.Text))
    op.create_index('ix_recordings_call_id', 'recordings', ['call_id'], unique=True)
    op.create_index('ix_recordings_tenant_id', 'recordings', ['tenant_id'])
    op.create_table('recording_pauses', sa.Column('id', sa.Integer, primary_key=True), _t(), sa.Column('call_uid', sa.String(80), nullable=False),
                    sa.Column('started_at', sa.DateTime), sa.Column('ended_at', sa.DateTime), sa.Column('by', sa.String(80), nullable=False),
                    sa.Column('reason', sa.String(80)), sa.Column('ended_by', sa.String(80)), sa.Column('offset_s', sa.Float))
    op.create_index('ix_recording_pauses_call_uid', 'recording_pauses', ['call_uid'])
    op.create_index('ix_recording_pauses_tenant_id', 'recording_pauses', ['tenant_id'])
    op.create_table('recording_notes', sa.Column('id', sa.Integer, primary_key=True), _t(), sa.Column('call_id', sa.Integer, nullable=False),
                    sa.Column('at_s', sa.Float), sa.Column('text', sa.String(500), nullable=False), sa.Column('by', sa.String(80), nullable=False),
                    sa.Column('created_at', sa.DateTime))
    op.create_index('ix_recording_notes_call_id', 'recording_notes', ['call_id'])
    op.create_index('ix_recording_notes_tenant_id', 'recording_notes', ['tenant_id'])
    if op.get_bind().dialect.name == 'postgresql':
        for t in TABLES:
            op.execute(f'ALTER TABLE {t} ENABLE ROW LEVEL SECURITY')
            op.execute(f'CREATE POLICY tenant_isolation ON {t} USING {POLICY} WITH CHECK {POLICY}')
            op.execute("DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cc_app') THEN "
                       f"GRANT SELECT, INSERT, UPDATE, DELETE ON {t} TO cc_app; GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO cc_app; END IF; END $$")


def downgrade():
    for t in reversed(TABLES):
        op.drop_table(t)
