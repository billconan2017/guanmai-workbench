"""A single cash-constrained prospective virtual account and daily audit trail."""
from alembic import op
revision='20261116_account'
down_revision='20260917_execution'
branch_labels=None
depends_on=None

def upgrade():
    op.execute('CREATE TABLE wb_sim_account (id INTEGER PRIMARY KEY CHECK(id=1), state JSONB NOT NULL, updated_at TIMESTAMPTZ NOT NULL DEFAULT now())')
    op.execute('CREATE TABLE wb_sim_days (day TEXT PRIMARY KEY, payload JSONB NOT NULL, updated_at TIMESTAMPTZ NOT NULL DEFAULT now())')

def downgrade():
    op.drop_table('wb_sim_days')
    op.drop_table('wb_sim_account')
