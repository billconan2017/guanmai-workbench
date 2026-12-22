"""Read-only source-minute view. A carried price never contributes to fresh coverage."""
from alembic import op

revision = '20261210_minute_ok'
down_revision = '20261210_minute_provenance'
branch_labels = None
depends_on = None


def upgrade():
    # A set-operation view is read-only even to the owner. The empty arm is
    # pruned so stock/date predicates still use the minute index.
    op.execute("""CREATE VIEW v_minute_ok AS
        SELECT m.*, 0::double precision AS repeat_lag_seconds
        FROM wb_market_minute AS m WHERE quality='ok'
        UNION ALL SELECT m.*, 0::double precision FROM wb_market_minute AS m WHERE false""")


def downgrade():
    op.execute("DROP VIEW v_minute_ok")
