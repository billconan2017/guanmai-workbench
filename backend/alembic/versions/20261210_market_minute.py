"""Sampled market minutes and explicit local data gaps."""
from alembic import op

revision = '20261210_market_minute'
down_revision = '20261209_quote_observations'
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""CREATE TABLE wb_market_minute (
        trade_date date NOT NULL, minute timestamptz NOT NULL, code varchar(6) NOT NULL,
        open numeric(32,8), high numeric(32,8), low numeric(32,8), price numeric(32,8),
        prev_close numeric(32,8), pct numeric(32,8), volume numeric(32,8), amount numeric(32,8),
        source_at timestamptz NOT NULL, batch_id varchar(24) NOT NULL,
        quality varchar(8) NOT NULL DEFAULT 'ok',
        first_source_at timestamptz NOT NULL, first_seen_at timestamptz NOT NULL,
        observed_at timestamptz NOT NULL,
        PRIMARY KEY (trade_date,minute,code),
        CHECK (code ~ '^[0-9]{6}$'), CHECK (quality IN ('ok','invalid')),
        CHECK (source_at >= minute AND source_at < minute + interval '1 minute'),
        CHECK (first_source_at BETWEEN minute AND source_at),
        CHECK (first_seen_at <= observed_at AND source_at <= observed_at)
    )""")
    op.create_index('wb_market_minute_day_code_minute','wb_market_minute',['trade_date','code','minute'])
    op.execute("""CREATE TABLE data_gaps (
        dataset text NOT NULL, key text NOT NULL, first_seen timestamptz NOT NULL DEFAULT now(),
        last_try timestamptz NOT NULL DEFAULT now(), next_retry timestamptz,
        reason text NOT NULL, backfillable boolean NOT NULL, available_from date,
        PRIMARY KEY (dataset,key)
    )""")


def downgrade():
    op.drop_table('data_gaps')
    op.drop_table('wb_market_minute')
