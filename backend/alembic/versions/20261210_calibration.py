"""Immutable native minute corrections and evidence-only large trade pulses."""
from alembic import op

revision = "20261210_calibration"
down_revision = "20261210_market_minute"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""CREATE TABLE wb_market_minute_calibration(
        trade_date date NOT NULL,code varchar(6) NOT NULL,minute timestamptz NOT NULL,
        observed_at timestamptz NOT NULL,open numeric(32,8) NOT NULL,high numeric(32,8) NOT NULL,
        low numeric(32,8) NOT NULL,price numeric(32,8) NOT NULL,volume_native numeric(32,8) NOT NULL,
        volume_lots numeric(32,8),amount numeric(32,8),source_api text NOT NULL,evidence_id bigint,
        quality varchar(10) NOT NULL DEFAULT 'calibrated',
        PRIMARY KEY(trade_date,code,minute,observed_at),CHECK(minute<=observed_at),
        CHECK(quality='calibrated'))""")
    op.execute("""CREATE TABLE wb_tick_pulse(trade_date date NOT NULL,code varchar(6) NOT NULL,
        at timestamptz NOT NULL,observed_at timestamptz NOT NULL,source_at timestamptz,big_buy numeric(32,8),big_sell numeric(32,8),
        net numeric(32,8),quality text NOT NULL,reason text,source_api text NOT NULL,
        trades integer NOT NULL,primary key(trade_date,code,at,observed_at),
        CHECK ((quality='verified' AND big_buy IS NOT NULL AND big_sell IS NOT NULL AND net=big_buy-big_sell)
          OR (quality='unverified' AND big_buy IS NULL AND big_sell IS NULL AND net IS NULL)))""")


def downgrade():
    op.drop_table("wb_tick_pulse")
    op.drop_table("wb_market_minute_calibration")
