"""Allow explicit carried quotes and native after-close prices alongside sampled prices."""
from alembic import op

revision='20261210_minute_provenance'
down_revision='20261210_feed_receipts'
branch_labels=None
depends_on=None


def upgrade():
    conn=op.get_bind()
    constraints=conn.exec_driver_sql("""SELECT conname,pg_get_constraintdef(oid)
        FROM pg_constraint WHERE conrelid='wb_market_minute'::regclass AND contype='c'""").all()
    for name,expr in constraints:
        if 'quality' in expr or ('source_at' in expr and 'minute' in expr):
            op.drop_constraint(name,'wb_market_minute',type_='check')
    op.create_check_constraint('wb_minute_quality','wb_market_minute',"quality IN ('ok','invalid','repeat','backfill')")
    op.create_check_constraint('wb_minute_timestamp','wb_market_minute',
        "(quality='repeat' AND source_at<minute OR quality='backfill' AND source_at=minute+interval '1 minute' OR quality NOT IN ('repeat','backfill') AND source_at>=minute AND source_at<minute+interval '1 minute') AND first_source_at<=source_at AND (quality='repeat' OR first_source_at>=minute)")


def downgrade():
    op.drop_constraint('wb_minute_timestamp','wb_market_minute')
    op.drop_constraint('wb_minute_quality','wb_market_minute')
    op.create_check_constraint('wb_minute_quality','wb_market_minute',"quality IN ('ok','invalid')")
    op.create_check_constraint('wb_minute_timestamp','wb_market_minute',"source_at>=minute AND source_at<minute+interval '1 minute' AND first_source_at BETWEEN minute AND source_at")
