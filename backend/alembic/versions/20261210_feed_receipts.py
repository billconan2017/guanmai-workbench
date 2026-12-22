"""Keep independent provider receipt evidence alongside canonical market minutes."""
from alembic import op

revision = '20261210_feed_receipts'
down_revision = '20261210_minute_types'
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""CREATE TABLE wb_feed_receipt (
        evidence_id bigint PRIMARY KEY REFERENCES wb_evidence_history(id) ON DELETE CASCADE,
        trade_date date NOT NULL, observed_at timestamptz NOT NULL, attempted_at timestamptz UNIQUE, source_at timestamptz,
        qualified_codes integer NOT NULL, quality text NOT NULL
            CHECK (quality IN ('ok','repeat','failed','unqualified')),
        batch_id text GENERATED ALWAYS AS
            ((CASE WHEN quality='repeat' THEN 'repeated:' ELSE 'batch:' END) || evidence_id::text) STORED,
        error_code text, repeat_count integer)""")
    op.create_index('wb_feed_receipt_day_at','wb_feed_receipt',['trade_date','observed_at'])
    op.execute("""CREATE TABLE wb_feed_observation (
        evidence_id bigint NOT NULL REFERENCES wb_feed_receipt(evidence_id) ON DELETE CASCADE,
        code varchar(6) NOT NULL, source_at timestamptz NOT NULL, minute timestamptz NOT NULL,
        quality text NOT NULL CHECK (quality IN ('ok','repeat','invalid')),
        batch_id text GENERATED ALWAYS AS
            ((CASE WHEN quality='repeat' THEN 'repeated:' ELSE 'batch:' END) || evidence_id::text) STORED,
        PRIMARY KEY (evidence_id,code,source_at),
        CHECK(source_at>=minute AND source_at<minute+interval '1 minute'))""")
    op.execute("""CREATE INDEX wb_feed_observation_source ON wb_feed_observation(code,source_at)
        WHERE quality IN ('ok','repeat')""")


def downgrade():
    op.drop_table('wb_feed_observation')
    op.drop_table('wb_feed_receipt')
