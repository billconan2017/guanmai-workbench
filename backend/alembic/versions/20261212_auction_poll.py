"""Opening-auction poll ledger: frozen 50-code universe, per-round receipts,
backoff count and the independent final-match verification. Append-only
observation evidence; never rewrites the paper ledger or the quote archive.
"""
from alembic import op

revision = '20261212_auction_poll'
down_revision = '20261212_order_fill_idem'
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""CREATE TABLE wb_auction_poll_days (
        trade_date text PRIMARY KEY,
        codes jsonb NOT NULL,
        groups jsonb NOT NULL,
        provenance jsonb NOT NULL,
        state text NOT NULL,
        started_at timestamptz,
        stopped_at timestamptz,
        rounds integer NOT NULL DEFAULT 0,
        backoff_count integer NOT NULL DEFAULT 0,
        cadence integer NOT NULL DEFAULT 15,
        final_verification jsonb
    )""")
    op.execute("""CREATE TABLE wb_auction_poll_rounds (
        trade_date text NOT NULL,
        round integer NOT NULL,
        started_at timestamptz NOT NULL,
        received_at timestamptz NOT NULL,
        cadence integer NOT NULL,
        ok boolean NOT NULL,
        code text,
        rate_error boolean NOT NULL DEFAULT false,
        timeout boolean NOT NULL DEFAULT false,
        received_count integer NOT NULL,
        missing_codes jsonb NOT NULL,
        source_fresh_count integer NOT NULL,
        price_valid_count integer NOT NULL,
        fields_valid_total integer NOT NULL,
        remote_calls integer,
        elapsed_ms integer,
        per_code jsonb NOT NULL,
        PRIMARY KEY (trade_date, round),
        CHECK (received_at >= started_at)
    )""")


def downgrade():
    op.execute('DROP TABLE IF EXISTS wb_auction_poll_rounds')
    op.execute('DROP TABLE IF EXISTS wb_auction_poll_days')
