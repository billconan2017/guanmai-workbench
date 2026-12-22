"""Immutable minute decisions, separate from the latest daily account summary."""
from alembic import op
revision='20261116_account_audit'
down_revision='20261116_account'
branch_labels=None
depends_on=None

def upgrade():
    op.execute('CREATE TABLE wb_sim_audit (id BIGSERIAL PRIMARY KEY, day TEXT NOT NULL, payload JSONB NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT now())')
    op.execute('CREATE INDEX wb_sim_audit_day ON wb_sim_audit(day,id)')

def downgrade():op.drop_table('wb_sim_audit')
