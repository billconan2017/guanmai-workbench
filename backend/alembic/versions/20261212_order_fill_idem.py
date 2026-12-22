"""Unique idempotency key for the virtual-account fill ledger.

order_record is shared with other strategy tables; scope the uniqueness to the
sim account (account_id=1) so live fills can never be inserted twice even under
retry, concurrency or a crash between statement and commit.
"""
from alembic import op

revision = '20261212_order_fill_idem'
down_revision = '20261210_minute_ok'
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""CREATE UNIQUE INDEX IF NOT EXISTS ux_order_record_account_order_id
        ON order_record(account_id, order_id)""")


def downgrade():
    op.execute("DROP INDEX IF EXISTS ux_order_record_account_order_id")
