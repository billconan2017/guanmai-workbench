"""Match the sample quality field width and reject NULL net on a verified pulse."""
from alembic import op

revision = "20261210_minute_types"
down_revision = "20261210_calibration"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout='3s'")
    op.execute("ALTER TABLE wb_market_minute ALTER COLUMN quality TYPE varchar(10)")
    op.execute("""ALTER TABLE wb_tick_pulse ADD CONSTRAINT wb_tick_pulse_verified_net
                  CHECK(quality<>'verified' OR net IS NOT NULL)""")


def downgrade():
    op.execute("ALTER TABLE wb_tick_pulse DROP CONSTRAINT wb_tick_pulse_verified_net")
    op.execute("ALTER TABLE wb_market_minute ALTER COLUMN quality TYPE varchar(8)")
