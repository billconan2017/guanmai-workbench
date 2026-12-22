"""Keep independently checked session endpoints alongside the model's observations."""
from alembic import op

revision = '20261203_selection_closes'
down_revision = '20261202_observations'
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""CREATE TABLE wb_selection_closes (
        trade_date date NOT NULL, code text NOT NULL, price numeric NOT NULL CHECK(price > 0),
        quote_at timestamptz NOT NULL, bar_at timestamptz NOT NULL,
        PRIMARY KEY(trade_date,code)
    )""")


def downgrade():
    op.drop_table('wb_selection_closes')
