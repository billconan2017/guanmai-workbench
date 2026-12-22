"""filled_amount unit reconciliation: cents -> yuan for the sim-account ledger.

The shared order_record readers (old fupan trading_service monthly stats and
Portfolio.vue) treat filled_amount as YUAN. The third-batch ledger initially
wrote cents. This migration corrects ONLY the derived projection column of
account_id=1 rows (a deterministic function of price*quantity); it never
touches the JSON fills, cash, or any other account's rows. The exact
2-decimal gross is preserved in remark.gross_yuan. Idempotent: rows already
in yuan (filled_amount = round(price*quantity)) are left alone.
"""
from alembic import op

revision = '20261212_fill_amount_yuan'
down_revision = '20261212_auction_poll'
branch_labels = None
depends_on = None


def upgrade():
    # Only rows that provably carry cents (== round(price*qty*100) and
    # != round(price*qty)) are converted. remark keeps the exact gross.
    op.execute("""
        UPDATE order_record
        SET filled_amount = ROUND((price * quantity)::numeric)::bigint,
            remark = jsonb_set(remark::jsonb, '{gross_yuan}',
                       to_jsonb(ROUND((price * quantity)::numeric, 2)))::text
        WHERE account_id = 1
          AND filled_amount = ROUND((price * quantity * 100)::numeric)::bigint
          AND filled_amount <> ROUND((price * quantity)::numeric)::bigint
    """)


def downgrade():
    op.execute("""
        UPDATE order_record
        SET filled_amount = ROUND((price * quantity * 100)::numeric)::bigint
        WHERE account_id = 1
          AND filled_amount = ROUND((price * quantity)::numeric)::bigint
          AND (remark::jsonb ->> 'gross_yuan') IS NOT NULL
    """)
