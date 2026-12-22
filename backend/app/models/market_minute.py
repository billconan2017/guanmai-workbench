"""SQLAlchemy metadata for the local market-minute warehouse."""
from sqlalchemy import BigInteger, Boolean, CheckConstraint, Column, Date, DateTime, Index, Integer, Numeric, String, Table, Text, func, text
from app.database import Base

minute = Table(
    'wb_market_minute', Base.metadata,
    Column('trade_date', Date, primary_key=True),
    Column('minute', DateTime(timezone=True), primary_key=True),
    Column('code', String(6), primary_key=True),
    *(Column(name, Numeric(32, 8)) for name in
      ('open', 'high', 'low', 'price', 'prev_close', 'pct', 'volume', 'amount')),
    Column('source_at', DateTime(timezone=True), nullable=False),
    Column('batch_id', String(24), nullable=False),
    Column('quality', String(10), server_default=text("'ok'"), nullable=False),
    *(Column(name, DateTime(timezone=True), nullable=False) for name in
      ('first_source_at', 'first_seen_at', 'observed_at')),
    Index('wb_market_minute_day_code_minute', 'trade_date', 'code', 'minute'),
)

gaps = Table(
    'data_gaps', Base.metadata,
    Column('dataset', Text, primary_key=True), Column('key', Text, primary_key=True),
    Column('first_seen', DateTime(timezone=True), server_default=func.now(), nullable=False),
    Column('last_try', DateTime(timezone=True), server_default=func.now(), nullable=False),
    Column('next_retry', DateTime(timezone=True)), Column('reason', Text, nullable=False),
    Column('backfillable', Boolean, nullable=False), Column('available_from', Date),
)

calibration = Table(
    'wb_market_minute_calibration', Base.metadata,
    Column('trade_date', Date, primary_key=True),
    Column('code', String(6), primary_key=True),
    Column('minute', DateTime(timezone=True), primary_key=True),
    Column('observed_at', DateTime(timezone=True), primary_key=True),
    *(Column(key, Numeric(32,8), nullable=False) for key in ('open','high','low','price','volume_native')),
    Column('volume_lots', Numeric(32,8)), Column('amount', Numeric(32,8)), Column('source_api', Text, nullable=False),
    Column('evidence_id', BigInteger), Column('quality', String(10), nullable=False, server_default=text("'calibrated'")),
    CheckConstraint("minute<=observed_at"), CheckConstraint("quality='calibrated'"),
)
tick_pulse = Table(
    'wb_tick_pulse', Base.metadata,
    Column('trade_date', Date, primary_key=True), Column('code', String(6), primary_key=True),
    Column('at', DateTime(timezone=True), primary_key=True), Column('observed_at', DateTime(timezone=True), primary_key=True),
    Column('source_at', DateTime(timezone=True)), *(Column(key,Numeric(32,8)) for key in ('big_buy','big_sell','net')),
    Column('quality',Text,nullable=False), Column('reason',Text), Column('source_api',Text,nullable=False),
    Column('trades',Integer,nullable=False),
    CheckConstraint("quality<>'verified' OR net IS NOT NULL",name='wb_tick_pulse_verified_net'),
    CheckConstraint("(quality='verified' AND big_buy IS NOT NULL AND big_sell IS NOT NULL AND net=big_buy-big_sell)"
                    " OR (quality='unverified' AND big_buy IS NULL AND big_sell IS NULL AND net IS NULL)"),
)
