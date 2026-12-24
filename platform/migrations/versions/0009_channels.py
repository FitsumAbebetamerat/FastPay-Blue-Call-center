"""Messaging channels: conversations and messages for WhatsApp, Telegram and email

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-24 12:00:00
"""
from alembic import op
import sqlalchemy as sa


revision = '0009'
down_revision = '0008'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'conversations',
        sa.Column('id', sa.String(length=32), primary_key=True),
        sa.Column('tenant_id', sa.String(length=40), nullable=False),
        sa.Column('channel', sa.String(length=12), nullable=False),
        sa.Column('contact_key', sa.String(length=254), nullable=False),
        sa.Column('contact_name', sa.String(length=120), nullable=True),
        sa.Column('contact_handle', sa.String(length=254), nullable=True),
        sa.Column('customer_id', sa.String(length=20), nullable=True),
        sa.Column('subject', sa.String(length=250), nullable=True),
        sa.Column('status', sa.String(length=10), nullable=False),
        sa.Column('assigned_to', sa.String(length=80), nullable=True),
        sa.Column('unread', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('last_message_at', sa.DateTime(), nullable=False),
        sa.Column('last_inbound_at', sa.DateTime(), nullable=True),
        sa.Column('closed_at', sa.DateTime(), nullable=True),
        sa.Column('case_id', sa.String(length=20), nullable=True),
    )
    for col in ('tenant_id', 'channel', 'contact_key', 'customer_id', 'status', 'assigned_to', 'last_message_at'):
        op.create_index(f'ix_conversations_{col}', 'conversations', [col])
    op.create_table(
        'channel_messages',
        sa.Column('id', sa.String(length=32), primary_key=True),
        sa.Column('tenant_id', sa.String(length=40), nullable=False),
        sa.Column('conversation_id', sa.String(length=32), sa.ForeignKey('conversations.id'), nullable=False),
        sa.Column('direction', sa.String(length=3), nullable=False),
        sa.Column('body', sa.Text(), nullable=False),
        sa.Column('attachments', sa.JSON(), nullable=True),
        sa.Column('author', sa.String(length=80), nullable=True),
        sa.Column('template', sa.String(length=80), nullable=True),
        sa.Column('status', sa.String(length=10), nullable=False),
        sa.Column('external_id', sa.String(length=250), nullable=True),
        sa.Column('error', sa.String(length=300), nullable=True),
        sa.Column('attempts', sa.Integer(), nullable=False),
        sa.Column('next_attempt_at', sa.DateTime(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('sent_at', sa.DateTime(), nullable=True),
    )
    for col in ('tenant_id', 'conversation_id', 'status', 'external_id', 'next_attempt_at', 'created_at'):
        op.create_index(f'ix_channel_messages_{col}', 'channel_messages', [col])


def downgrade():
    op.drop_table('channel_messages')
    op.drop_table('conversations')
