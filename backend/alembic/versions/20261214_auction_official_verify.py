"""Post-close official verification column for the auction poll day record.

The 09:26 four-ranking snapshot carries no match price in this environment (only
qczf/qccje/qcwtje/openAmt), so the independent final check is split: the in-window
check stays read-only against the stored snapshot, and a separate post-close check
compares the last polled price with the official opening auction match price
(daily_kline.open of that day). Stored separately so re-running the official check
later never overwrites the in-window verdict.
"""
from alembic import op

revision = '20261214_auction_official_verify'
down_revision = '20261212_order_key_sim2'
branch_labels = None
depends_on = None


def upgrade():
    op.execute('ALTER TABLE wb_auction_poll_days ADD COLUMN IF NOT EXISTS official_verification jsonb')


def downgrade():
    op.execute('ALTER TABLE wb_auction_poll_days DROP COLUMN IF EXISTS official_verification')
