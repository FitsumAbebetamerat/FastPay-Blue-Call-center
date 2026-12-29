"""8.9 CRM: contacts, files, merges; case lifecycle fields; relationship officer and merged-into on customers

Revision ID: 0019
Revises: 0018
Create Date: 2026-12-29 19:00:00
"""
from alembic import op
import sqlalchemy as sa


revision = '0019'
down_revision = '0018'
branch_labels = None
depends_on = None

POLICY = ("(coalesce(current_setting('app.tenant', true), '') IN ('', '*') OR tenant_id = current_setting('app.tenant', true))")
TABLES = ('customer_contacts', 'crm_files', 'customer_merges')


def _t():
    return sa.Column('tenant_id', sa.String(40), nullable=False, server_default='fastpay')


def upgrade():
    op.create_table('customer_contacts', sa.Column('id', sa.Integer, primary_key=True), _t(), sa.Column('customer_id', sa.String(20), nullable=False),
                    sa.Column('kind', sa.String(12), nullable=False), sa.Column('value', sa.String(300), nullable=False), sa.Column('norm', sa.String(300), nullable=False),
                    sa.Column('label', sa.String(40)), sa.Column('is_primary', sa.Boolean, server_default=sa.false()), sa.Column('verified', sa.Boolean, server_default=sa.false()),
                    sa.Column('source', sa.String(20)), sa.Column('created_by', sa.String(80)), sa.Column('created_at', sa.DateTime))
    for c in ('tenant_id', 'customer_id', 'norm'):
        op.create_index(f'ix_customer_contacts_{c}', 'customer_contacts', [c])
    op.create_table('crm_files', sa.Column('id', sa.String(32), primary_key=True), _t(), sa.Column('case_id', sa.String(20)), sa.Column('customer_id', sa.String(20)),
                    sa.Column('kind', sa.String(20), nullable=False), sa.Column('doc_type', sa.String(40)), sa.Column('filename', sa.String(200), nullable=False),
                    sa.Column('content_type', sa.String(100), nullable=False), sa.Column('size', sa.Integer, nullable=False), sa.Column('sha256', sa.String(64), nullable=False),
                    sa.Column('note', sa.String(300)), sa.Column('uploaded_by', sa.String(80), nullable=False), sa.Column('uploaded_at', sa.DateTime), sa.Column('deleted_at', sa.DateTime))
    for c in ('tenant_id', 'case_id', 'customer_id'):
        op.create_index(f'ix_crm_files_{c}', 'crm_files', [c])
    op.create_table('customer_merges', sa.Column('id', sa.Integer, primary_key=True), _t(), sa.Column('survivor_id', sa.String(20), nullable=False),
                    sa.Column('merged_id', sa.String(20), nullable=False), sa.Column('reason', sa.String(300), nullable=False), sa.Column('moved', sa.JSON, nullable=False),
                    sa.Column('by', sa.String(80), nullable=False), sa.Column('at', sa.DateTime), sa.Column('undone_at', sa.DateTime), sa.Column('undone_by', sa.String(80)))
    for c in ('tenant_id', 'survivor_id', 'merged_id'):
        op.create_index(f'ix_customer_merges_{c}', 'customer_merges', [c])
    op.add_column('customers', sa.Column('relationship_officer_id', sa.Integer, nullable=True))
    op.add_column('customers', sa.Column('merged_into', sa.String(20), nullable=True))
    for name, typ in (('subject', sa.String(200)), ('channel', sa.String(20)), ('created_by', sa.String(80)), ('first_response_at', sa.DateTime),
                      ('resolution', sa.Text), ('resolution_code', sa.String(60)), ('closed_at', sa.DateTime), ('reopened_count', sa.Integer)):
        op.add_column('cases', sa.Column(name, typ, nullable=True))
    if op.get_bind().dialect.name == 'postgresql':
        for t in TABLES:
            op.execute(f'ALTER TABLE {t} ENABLE ROW LEVEL SECURITY')
            op.execute(f'CREATE POLICY tenant_isolation ON {t} USING {POLICY} WITH CHECK {POLICY}')
            op.execute("DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cc_app') THEN "
                       f"GRANT SELECT, INSERT, UPDATE, DELETE ON {t} TO cc_app; GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO cc_app; END IF; END $$")


def downgrade():
    for name in ('reopened_count', 'closed_at', 'resolution_code', 'resolution', 'first_response_at', 'created_by', 'channel', 'subject'):
        op.drop_column('cases', name)
    op.drop_column('customers', 'merged_into')
    op.drop_column('customers', 'relationship_officer_id')
    for t in reversed(TABLES):
        op.drop_table(t)
