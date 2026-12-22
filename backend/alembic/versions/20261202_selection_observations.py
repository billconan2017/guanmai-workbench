"""Expose frozen, replayed and live discoveries to the same outcome review."""
from alembic import op

revision = '20261202_observations'
down_revision = '20261201_selection_samples'
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""CREATE VIEW wb_selection_observations AS
        SELECT study, trade_date, code, cohort, observed_at, evidence
        FROM wb_selection_samples
        UNION ALL
        SELECT (evidence->>'origin') || '-live', trade_date, code, 'outside', created_at,
               (evidence->'row') || jsonb_build_object('signal_id',id)
        FROM wb_paper_signals
        WHERE strategy='morning_dynamic_v2' AND evidence->>'origin'='intraday-strength-v1'
    """)


def downgrade():
    op.execute('DROP VIEW wb_selection_observations')
