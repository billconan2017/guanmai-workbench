"""Observed intraday quotes, keyed by source timestamp."""
from alembic import op

revision = '20261209_quote_observations'
down_revision = '20261203_selection_closes'
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""CREATE TABLE wb_quote_observations (
        code text NOT NULL, quote_at timestamptz NOT NULL, trade_date date NOT NULL,
        observed_at timestamptz NOT NULL, price numeric NOT NULL CHECK(price>0),
        prev_close numeric NOT NULL CHECK(prev_close>0), pct numeric NOT NULL,
        day_open numeric, day_high numeric, day_low numeric, source text NOT NULL,
        PRIMARY KEY(code,quote_at),
        CHECK(observed_at >= quote_at)
    )""")
    op.execute('CREATE INDEX wb_quote_obs_day_code ON wb_quote_observations(trade_date,code,quote_at)')


def downgrade():
    op.drop_table('wb_quote_observations')
