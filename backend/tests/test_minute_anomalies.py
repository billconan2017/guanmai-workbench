from datetime import date, datetime, timedelta
from decimal import Decimal

from fastapi import FastAPI
import httpx
import pyarrow as pa
import pyarrow.parquet as pq
from sqlalchemy import text

from test_datahub import hub, postgres  # disposable PostgreSQL and Unix socket
from app.routers.minute_watch import router
from app.services import minute_anomalies as anomalies
from app.services.data_evidence import SH
from app.services.market_minute_archive import archive_path, archive_schema

DAY = date(2026, 12, 10)


def sample(hm, code, *, quality='invalid', price=None):
    minute = datetime.fromisoformat(f'{DAY}T{hm}:00').replace(tzinfo=SH)
    return dict(trade_date=DAY, minute=minute, code=code, quality=quality,
                price=price, source_at=minute, first_source_at=minute, batch_id='test',
                first_seen_at=minute, observed_at=minute, open=None, high=None, low=None)


async def test_daily_invalid_list_identical_after_archiving(hub, monkeypatch, tmp_path):
    monkeypatch.setattr(anomalies, 'engine', hub)
    monkeypatch.setenv('GUANMAI_MARKET_MINUTE_ROOT', str(tmp_path))
    rows = [sample('09:30', '001111'), sample('09:30', '689999', price=Decimal('10')),
            sample('09:31', '601111'), sample('10:02', '601111', price=Decimal('2')),
            sample('11:02', '602222'), sample('13:02', '430001'),
            sample('13:03', '601111', quality='ok', price=Decimal('3'))]
    columns = list(rows[0])
    insert = text(f"INSERT INTO wb_market_minute ({','.join(columns)}) VALUES ({','.join(':'+k for k in columns)})")
    async with hub.begin() as db:
        await db.execute(insert, rows)
    app = FastAPI()
    app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://local') as client:
        url = '/api/workbench/minute-anomalies'
        reply = await client.get(url, params={'day': DAY})
        assert reply.status_code == 200
        expected = dict(day=DAY.isoformat(), status='ready', source='wb_market_minute', invalid_total=6,
                        auction_excluded=2, all_null_ohlc=4, by_kind=dict(invalid_auction=2, invalid_no_ohlc=4),
                        items=[
                            dict(board='60', kind='invalid_no_ohlc', rows=3, symbols=2, all_null_ohlc=2,
                                 first_minute='09:31', last_minute='11:02'),
                            dict(board='其他', kind='invalid_no_ohlc', rows=1, symbols=1, all_null_ohlc=1,
                                 first_minute='13:02', last_minute='13:02')])
        assert reply.json() == expected
        path = archive_path(DAY)
        path.parent.mkdir()
        pq.write_table(pa.Table.from_pylist(rows, schema=archive_schema()), path)
        assert (await client.get(url, params={'day': DAY})).json()['source'] == 'wb_market_minute'
        async with hub.begin() as db:
            await db.execute(text("DELETE FROM wb_market_minute WHERE trade_date=:day"), {'day': DAY})
        assert (await client.get(url, params={'day': DAY})).json() == {**expected, 'source': 'minutes_market'}
        missing = (await client.get(url, params={'day': DAY-timedelta(days=1)})).json()
        assert missing['status'] == 'missing' and missing['invalid_total'] is None
        pq.write_table(pa.Table.from_pylist([rows[-1]], schema=archive_schema()), path)
        clean = (await client.get(url, params={'day': DAY})).json()
        assert clean['status'] == 'ready' and clean['invalid_total'] == 0 and clean['items'] == []
        path.write_bytes(b'corrupt')
        bad = (await client.get(url, params={'day': DAY})).json()
        assert bad['status'] == 'unavailable' and bad['invalid_total'] is None


async def test_offline_sql_uses_verified_archive_without_misreporting_missing(tmp_path, monkeypatch):
    class Offline:
        def connect(self):
            raise ConnectionRefusedError('offline')

    monkeypatch.setattr(anomalies, 'engine', Offline())
    monkeypatch.setenv('GUANMAI_MARKET_MINUTE_ROOT', str(tmp_path))
    assert (await anomalies.report(DAY))['status'] == 'unavailable'
    path = archive_path(DAY)
    path.parent.mkdir()
    pq.write_table(pa.Table.from_pylist([sample('09:30','001111')], schema=archive_schema()), path)
    report = await anomalies.report(DAY)
    assert report['status'] == 'ready' and report['source'] == 'minutes_market'
    assert report['by_kind'] == {'invalid_auction':1, 'invalid_no_ohlc':0} and not report['items']
