"""Keep prospective research observations separate from trades and reconstructed tests."""
from alembic import op

revision='20261201_selection_samples'
down_revision='20261116_account_audit'
branch_labels=None
depends_on=None

def upgrade():
    op.execute("""CREATE TABLE wb_selection_samples (
        study text NOT NULL, trade_date text NOT NULL, code text NOT NULL, cohort text NOT NULL,
        observed_at timestamptz NOT NULL, evidence jsonb NOT NULL,
        PRIMARY KEY(study,trade_date,code))""")
    op.execute("""CREATE VIEW wb_model_candidates AS
        SELECT trade_date,code,name,created_at AS observed_at,id AS signal_id,
               coalesce(evidence->>'origin','prospective') AS origin,
               evidence->'row' AS features FROM wb_paper_signals
        WHERE strategy='morning_dynamic_v2'""")

def downgrade():
    op.execute('DROP VIEW wb_model_candidates')
    op.drop_table('wb_selection_samples')
