"""8.10: extension records, versions, templates and phone devices

Revision ID: 0020
Revises: 0019
Create Date: 2026-12-29 20:00:00
"""
from alembic import op
import sqlalchemy as sa


revision = '0020'
down_revision = '0019'
branch_labels = None
depends_on = None

POLICY = ("(coalesce(current_setting('app.tenant', true), '') IN ('', '*') OR tenant_id = current_setting('app.tenant', true))")
TABLES = ('extensions', 'extension_versions', 'extension_templates', 'phone_devices')


def _t():
    return sa.Column('tenant_id', sa.String(40), nullable=False, server_default='fastpay')


def upgrade():
    op.create_table('extensions', sa.Column('id', sa.Integer, primary_key=True), _t(), sa.Column('number', sa.String(10), nullable=False),
                    sa.Column('category', sa.String(20), nullable=False), sa.Column('user_id', sa.Integer), sa.Column('name', sa.String(80), nullable=False),
                    sa.Column('department', sa.String(60)), sa.Column('designation', sa.String(60)), sa.Column('location', sa.String(60)),
                    sa.Column('status', sa.String(12), nullable=False, server_default='active'), sa.Column('valid_until', sa.DateTime),
                    sa.Column('services', sa.JSON), sa.Column('limits', sa.JSON), sa.Column('params', sa.JSON), sa.Column('targets', sa.JSON),
                    sa.Column('cred_version', sa.Integer, server_default='0'), sa.Column('version', sa.Integer, server_default='1'),
                    sa.Column('notes', sa.String(300)), sa.Column('updated_by', sa.String(80)), sa.Column('updated_at', sa.DateTime))
    op.create_index('ix_extensions_tenant_id', 'extensions', ['tenant_id'])
    op.create_index('ix_extensions_number', 'extensions', ['number'], unique=True)
    op.create_index('ix_extensions_user_id', 'extensions', ['user_id'])
    op.create_table('extension_versions', sa.Column('id', sa.Integer, primary_key=True), _t(), sa.Column('extension_id', sa.Integer, nullable=False),
                    sa.Column('version', sa.Integer, nullable=False), sa.Column('snapshot', sa.JSON, nullable=False), sa.Column('reason', sa.String(200)),
                    sa.Column('by', sa.String(80), nullable=False), sa.Column('at', sa.DateTime))
    op.create_index('ix_extension_versions_tenant_id', 'extension_versions', ['tenant_id'])
    op.create_index('ix_extension_versions_extension_id', 'extension_versions', ['extension_id'])
    op.create_table('extension_templates', sa.Column('id', sa.Integer, primary_key=True), _t(), sa.Column('name', sa.String(60), nullable=False),
                    sa.Column('category', sa.String(20)), sa.Column('services', sa.JSON), sa.Column('limits', sa.JSON), sa.Column('params', sa.JSON),
                    sa.Column('by', sa.String(80), nullable=False), sa.Column('at', sa.DateTime))
    op.create_index('ix_extension_templates_tenant_id', 'extension_templates', ['tenant_id'])
    op.create_table('phone_devices', sa.Column('id', sa.Integer, primary_key=True), _t(), sa.Column('extension', sa.String(10), nullable=False),
                    sa.Column('device_key', sa.String(64), nullable=False), sa.Column('kind', sa.String(12), nullable=False), sa.Column('label', sa.String(120)),
                    sa.Column('first_ip', sa.String(45)), sa.Column('last_ip', sa.String(45)), sa.Column('first_seen', sa.DateTime), sa.Column('last_seen', sa.DateTime),
                    sa.Column('status', sa.String(12), nullable=False, server_default='approved'), sa.Column('decided_by', sa.String(80)))
    op.create_index('ix_phone_devices_tenant_id', 'phone_devices', ['tenant_id'])
    op.create_index('ix_phone_devices_extension', 'phone_devices', ['extension'])
    op.create_index('ix_phone_devices_device_key', 'phone_devices', ['device_key'])
    if op.get_bind().dialect.name == 'postgresql':
        for t in TABLES:
            op.execute(f'ALTER TABLE {t} ENABLE ROW LEVEL SECURITY')
            op.execute(f'CREATE POLICY tenant_isolation ON {t} USING {POLICY} WITH CHECK {POLICY}')
            op.execute("DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cc_app') THEN "
                       f"GRANT SELECT, INSERT, UPDATE, DELETE ON {t} TO cc_app; GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO cc_app; END IF; END $$")


def downgrade():
    for t in reversed(TABLES):
        op.drop_table(t)
