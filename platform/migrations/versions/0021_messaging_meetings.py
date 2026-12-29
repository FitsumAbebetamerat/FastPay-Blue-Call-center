"""9.0: staff messaging (conversations, members, messages) and video meetings (meetings, participants)

Revision ID: 0021
Revises: 0020
Create Date: 2026-12-29 22:00:00
"""
from alembic import op
import sqlalchemy as sa


revision = '0021'
down_revision = '0020'
branch_labels = None
depends_on = None

POLICY = ("(coalesce(current_setting('app.tenant', true), '') IN ('', '*') OR tenant_id = current_setting('app.tenant', true))")
TABLES = ('msg_channels', 'msg_members', 'messages', 'meetings', 'meeting_participants')


def _t():
    return sa.Column('tenant_id', sa.String(40), nullable=False, server_default='fastpay')


def _ix(table, *cols):
    for c in cols:
        op.create_index(f'ix_{table}_{c}', table, [c])


def upgrade():
    op.create_table('msg_channels', sa.Column('id', sa.Integer, primary_key=True), _t(), sa.Column('kind', sa.String(12), nullable=False),
                    sa.Column('name', sa.String(80)), sa.Column('department', sa.String(60)), sa.Column('direct_key', sa.String(40)),
                    sa.Column('created_by', sa.Integer), sa.Column('created_at', sa.DateTime), sa.Column('last_message_at', sa.DateTime),
                    sa.Column('archived', sa.Boolean, nullable=False, server_default=sa.false()))
    _ix('msg_channels', 'tenant_id', 'department', 'direct_key', 'last_message_at')
    op.create_table('msg_members', sa.Column('id', sa.Integer, primary_key=True), _t(), sa.Column('channel_id', sa.Integer, nullable=False),
                    sa.Column('user_id', sa.Integer, nullable=False), sa.Column('role', sa.String(10), nullable=False, server_default='member'),
                    sa.Column('last_read_id', sa.Integer, nullable=False, server_default='0'), sa.Column('last_delivered_id', sa.Integer, nullable=False, server_default='0'),
                    sa.Column('muted', sa.Boolean, nullable=False, server_default=sa.false()), sa.Column('joined_at', sa.DateTime))
    _ix('msg_members', 'tenant_id', 'channel_id', 'user_id')
    op.create_table('messages', sa.Column('id', sa.Integer, primary_key=True), _t(), sa.Column('channel_id', sa.Integer, nullable=False),
                    sa.Column('sender_id', sa.Integer, nullable=False), sa.Column('body', sa.Text, nullable=False, server_default=''),
                    sa.Column('file_id', sa.String(32)), sa.Column('reply_to', sa.Integer), sa.Column('created_at', sa.DateTime),
                    sa.Column('edited_at', sa.DateTime), sa.Column('deleted_at', sa.DateTime), sa.Column('deleted_by', sa.String(80)))
    _ix('messages', 'tenant_id', 'channel_id', 'sender_id', 'created_at')
    op.create_table('meetings', sa.Column('id', sa.String(24), primary_key=True), _t(), sa.Column('kind', sa.String(10), nullable=False),
                    sa.Column('title', sa.String(120), nullable=False), sa.Column('host_id', sa.Integer, nullable=False), sa.Column('scheduled_for', sa.DateTime),
                    sa.Column('minutes', sa.Integer, nullable=False, server_default='30'), sa.Column('waiting_room', sa.Boolean, nullable=False, server_default=sa.true()),
                    sa.Column('status', sa.String(12), nullable=False, server_default='scheduled'), sa.Column('created_at', sa.DateTime),
                    sa.Column('started_at', sa.DateTime), sa.Column('ended_at', sa.DateTime), sa.Column('agenda', sa.Text))
    _ix('meetings', 'tenant_id', 'host_id', 'scheduled_for')
    op.create_table('meeting_participants', sa.Column('id', sa.Integer, primary_key=True), _t(), sa.Column('meeting_id', sa.String(24), nullable=False),
                    sa.Column('user_id', sa.Integer, nullable=False), sa.Column('role', sa.String(10), nullable=False, server_default='attendee'),
                    sa.Column('state', sa.String(10), nullable=False, server_default='invited'), sa.Column('asked_at', sa.DateTime),
                    sa.Column('joined_at', sa.DateTime), sa.Column('left_at', sa.DateTime), sa.Column('seconds', sa.Integer, nullable=False, server_default='0'),
                    sa.Column('joins', sa.Integer, nullable=False, server_default='0'))
    _ix('meeting_participants', 'tenant_id', 'meeting_id', 'user_id')
    if op.get_bind().dialect.name == 'postgresql':
        for t in TABLES:
            op.execute(f'ALTER TABLE {t} ENABLE ROW LEVEL SECURITY')
            op.execute(f'CREATE POLICY tenant_isolation ON {t} USING {POLICY} WITH CHECK {POLICY}')
            op.execute("DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cc_app') THEN "
                       f"GRANT SELECT, INSERT, UPDATE, DELETE ON {t} TO cc_app; GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO cc_app; END IF; END $$")


def downgrade():
    for t in reversed(TABLES):
        op.drop_table(t)
