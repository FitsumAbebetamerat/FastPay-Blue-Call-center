"""9.1: quality evaluations and coaching, satisfaction surveys, leave requests and shift swaps

Revision ID: 0022
Revises: 0021
Create Date: 2026-12-30 09:00:00
"""
from alembic import op
import sqlalchemy as sa


revision = '0022'
down_revision = '0021'
branch_labels = None
depends_on = None

POLICY = ("(coalesce(current_setting('app.tenant', true), '') IN ('', '*') OR tenant_id = current_setting('app.tenant', true))")
TABLES = ('qa_forms', 'qa_evaluations', 'qa_coaching', 'survey_invites', 'leave_requests', 'shift_swaps')


def _t():
    return sa.Column('tenant_id', sa.String(40), nullable=False, server_default='fastpay')


def _ix(table, *cols):
    for c in cols:
        op.create_index(f'ix_{table}_{c}', table, [c])


def upgrade():
    op.create_table('qa_forms', sa.Column('id', sa.Integer, primary_key=True), _t(), sa.Column('family', sa.Integer), sa.Column('version', sa.Integer, nullable=False, server_default='1'),
                    sa.Column('name', sa.String(80), nullable=False), sa.Column('description', sa.String(300)), sa.Column('sections', sa.JSON),
                    sa.Column('pass_mark', sa.Integer, nullable=False, server_default='80'), sa.Column('channel', sa.String(12), nullable=False, server_default='any'),
                    sa.Column('active', sa.Boolean, nullable=False, server_default=sa.true()), sa.Column('created_by', sa.String(80), nullable=False),
                    sa.Column('created_at', sa.DateTime))
    _ix('qa_forms', 'tenant_id', 'family')
    op.create_table('qa_evaluations', sa.Column('id', sa.Integer, primary_key=True), _t(), sa.Column('form_id', sa.Integer, nullable=False),
                    sa.Column('agent_id', sa.Integer, nullable=False), sa.Column('evaluator_id', sa.Integer, nullable=False), sa.Column('call_id', sa.Integer),
                    sa.Column('conversation_id', sa.String(32)), sa.Column('answers', sa.JSON), sa.Column('section_scores', sa.JSON), sa.Column('score', sa.Float),
                    sa.Column('passed', sa.Boolean), sa.Column('critical_failed', sa.Boolean, nullable=False, server_default=sa.false()), sa.Column('comments', sa.Text),
                    sa.Column('status', sa.String(14), nullable=False, server_default='draft'), sa.Column('agent_comment', sa.Text), sa.Column('dispute_reason', sa.Text),
                    sa.Column('dispute_outcome', sa.Text), sa.Column('history', sa.JSON), sa.Column('created_at', sa.DateTime), sa.Column('submitted_at', sa.DateTime),
                    sa.Column('acknowledged_at', sa.DateTime), sa.Column('resolved_at', sa.DateTime), sa.Column('resolved_by', sa.String(80)))
    _ix('qa_evaluations', 'tenant_id', 'form_id', 'agent_id', 'evaluator_id', 'call_id', 'conversation_id', 'status', 'created_at')
    op.create_table('qa_coaching', sa.Column('id', sa.Integer, primary_key=True), _t(), sa.Column('agent_id', sa.Integer, nullable=False),
                    sa.Column('coach_id', sa.Integer, nullable=False), sa.Column('evaluation_id', sa.Integer), sa.Column('topic', sa.String(120), nullable=False),
                    sa.Column('notes', sa.Text), sa.Column('actions', sa.Text), sa.Column('due_day', sa.Date), sa.Column('status', sa.String(10), nullable=False, server_default='planned'),
                    sa.Column('outcome', sa.Text), sa.Column('agent_ack_at', sa.DateTime), sa.Column('created_at', sa.DateTime), sa.Column('done_at', sa.DateTime))
    _ix('qa_coaching', 'tenant_id', 'agent_id', 'evaluation_id')
    op.create_table('survey_invites', sa.Column('id', sa.String(24), primary_key=True), _t(), sa.Column('channel', sa.String(10), nullable=False),
                    sa.Column('source', sa.String(12), nullable=False), sa.Column('call_id', sa.Integer), sa.Column('conversation_id', sa.String(32)),
                    sa.Column('contact_key', sa.String(64)), sa.Column('to_masked', sa.String(40)), sa.Column('customer_id', sa.String(20)), sa.Column('agent_id', sa.Integer),
                    sa.Column('status', sa.String(10), nullable=False, server_default='sent'), sa.Column('error', sa.String(200)), sa.Column('sent_at', sa.DateTime),
                    sa.Column('expires_at', sa.DateTime, nullable=False), sa.Column('rating', sa.Integer), sa.Column('comment', sa.Text), sa.Column('answered_at', sa.DateTime),
                    sa.Column('answered_via', sa.String(10)), sa.Column('followup_case_id', sa.String(20)))
    _ix('survey_invites', 'tenant_id', 'channel', 'call_id', 'conversation_id', 'contact_key', 'customer_id', 'agent_id', 'status', 'sent_at')
    op.create_table('leave_requests', sa.Column('id', sa.Integer, primary_key=True), _t(), sa.Column('user_id', sa.Integer, nullable=False),
                    sa.Column('kind', sa.String(12), nullable=False), sa.Column('start_day', sa.Date, nullable=False), sa.Column('end_day', sa.Date, nullable=False),
                    sa.Column('days', sa.Float, nullable=False, server_default='0'), sa.Column('reason', sa.String(300)),
                    sa.Column('status', sa.String(10), nullable=False, server_default='pending'), sa.Column('decided_by', sa.String(80)), sa.Column('decided_at', sa.DateTime),
                    sa.Column('decision_note', sa.String(300)), sa.Column('replaced', sa.JSON), sa.Column('created_at', sa.DateTime))
    _ix('leave_requests', 'tenant_id', 'user_id', 'start_day', 'status')
    op.create_table('shift_swaps', sa.Column('id', sa.Integer, primary_key=True), _t(), sa.Column('requester_id', sa.Integer, nullable=False),
                    sa.Column('peer_id', sa.Integer, nullable=False), sa.Column('requester_day', sa.Date, nullable=False), sa.Column('peer_day', sa.Date),
                    sa.Column('note', sa.String(300)), sa.Column('status', sa.String(14), nullable=False, server_default='asked'), sa.Column('peer_answered_at', sa.DateTime),
                    sa.Column('decided_by', sa.String(80)), sa.Column('decided_at', sa.DateTime), sa.Column('decision_note', sa.String(300)), sa.Column('created_at', sa.DateTime))
    _ix('shift_swaps', 'tenant_id', 'requester_id', 'peer_id', 'status')
    if op.get_bind().dialect.name == 'postgresql':
        for t in TABLES:
            op.execute(f'ALTER TABLE {t} ENABLE ROW LEVEL SECURITY')
            op.execute(f'CREATE POLICY tenant_isolation ON {t} USING {POLICY} WITH CHECK {POLICY}')
            op.execute("DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cc_app') THEN "
                       f"GRANT SELECT, INSERT, UPDATE, DELETE ON {t} TO cc_app; GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO cc_app; END IF; END $$")


def downgrade():
    for t in reversed(TABLES):
        op.drop_table(t)
