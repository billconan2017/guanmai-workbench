"""Sina public batch-quote leg: parsing, sweep discipline, screen merge."""
import json
from datetime import datetime, timedelta

import pytest

from app.chart_feed import sina_realtime as sr
from app.services.data_evidence import SH

DAY = '2026-12-15'


def at(stamp):
    return datetime.fromisoformat(stamp).replace(tzinfo=SH)


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv('GUANMAI_STATE', str(tmp_path))
    # fetch_batch dates its rows from the wall clock; pin it to the fixture day so
    # the suite does not silently expire the next calendar day.
    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return at(DAY + 'T09:35:10')
    monkeypatch.setattr(sr, 'datetime', _Clock)
    sr.reset()
    yield
    sr.reset()


def line(code='sh600519', price='1500.00', clock='09:35:00', day=DAY, prev='1490.00'):
    f = ['贵州茅台', '1495.00', prev, price, '1510.00', '1490.00', '1500', '1500',
         '1000000', '1500000000'] + ['0'] * 20 + [day, clock, '00']
    return f'var hq_str_{code}="{",".join(f)}";'


def test_parse_stock_row_fields():
    row = sr.parse_line(line(), DAY)
    assert row['dm'] == '600519' and row['p'] == 1500.0
    assert row['pc'] == round((1500 - 1490) / 1490 * 100, 4)
    assert row['t'] == DAY + ' 09:35:00' and row['_quote_api'] == 'sina_hq_batch'
    assert row['v'] == 1000000 and row['cje'] == 1500000000


def test_parse_rejects_other_day_zero_price_and_short_lines():
    assert sr.parse_line(line(day='2026-12-14'), DAY) is None
    assert sr.parse_line(line(price='0.000'), DAY) is None  # suspended stays absent
    assert sr.parse_line('var hq_str_sh600519="a,b,c";', DAY) is None
    assert sr.parse_line('garbage', DAY) is None


def test_parse_rejects_future_clock_via_sweep_only():
    # parse_line itself keeps the exchange stamp; the screen merge rejects future.
    row = sr.parse_line(line(clock='15:00:00'), DAY)
    assert row is not None and row['t'].endswith('15:00:00')


def test_symbol_mapping():
    assert sr._symbol('600519') == 'sh600519'
    assert sr._symbol('002594') == 'sz002594'
    assert sr._symbol('301699') == 'sz301699'
    assert sr._symbol('920038') == 'bj920038'
    assert sr._symbol('999999') is None


class FakeResponse:
    def __init__(self, text, status=200):
        self.content = text.encode('gb18030')
        self.status_code = status

    def raise_for_status(self):
        if self.status_code != 200:
            import httpx
            raise httpx.HTTPStatusError('x', request=None, response=None)


class FakeClient:
    def __init__(self, batches):
        self.batches = batches
        self.calls = []

    async def get(self, url, headers=None):
        self.calls.append(url)
        assert headers['Referer'] == 'https://finance.sina.com.cn'
        return FakeResponse(self.batches.get(url, ''))


async def test_fetch_batch_parses_and_tolerates_faults(monkeypatch):
    url = sr.HQ_URL.format(codes='sh600519,sz002594')
    client = FakeClient({url: line() + '\n' + line(code='sz002594', price='300.00', prev='295.00')})
    rows = await sr.fetch_batch(client, ['600519', '002594'])
    assert set(rows) == {'600519', '002594'}
    empty = await sr.fetch_batch(FakeClient({}), ['600519'])
    assert empty == {}


def _patch_session(monkeypatch, state='open', phase=True):
    import app.chart_feed.collector as collector
    import app.services.market_session as ms
    monkeypatch.setattr(collector, 'trading_phase', lambda now: phase)
    monkeypatch.setattr(ms, 'session_state', lambda day, cal: {'state': state})
    async def calendar():
        return [DAY]
    monkeypatch.setattr(ms, 'stored_calendar', calendar)


async def test_sweep_keeps_fresh_vendor_and_fills_missing(tmp_path, monkeypatch):
    now = at(DAY + 'T09:35:10')
    _patch_session(monkeypatch)
    async def universe(day):
        return ['600519', '002594', '301699']
    async def vendor(day):
        return {'600519': {'dm': '600519', 'p': 1501.0, 't': DAY + ' 09:35:05'}}
    monkeypatch.setattr(sr, '_universe', universe)
    monkeypatch.setattr(sr, '_vendor_rows', vendor)
    seen = {}

    class Client:
        def __init__(self, **kw):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False
        async def get(self, url, headers=None):
            seen['url'] = url
            return FakeResponse(line(code='sz002594', price='300.00', prev='295.00', clock='09:35:08')
                                + '\n' + line(code='sz301699', price='50.00', prev='49.00', clock='09:35:08'))
    import httpx
    monkeypatch.setattr(httpx, 'AsyncClient', Client)
    added = await sr.sweep(now)
    assert added == 2
    assert 'sh600519' not in seen['url']  # fresh vendor code never re-fetched
    receipt = sr.load_receipt(DAY)
    assert receipt['600519']['p'] == 1501.0  # vendor row kept verbatim
    assert receipt['002594']['p'] == 300.0 and receipt['301699']['p'] == 50.0
    meta = json.loads((tmp_path / 'reference' / 'sina_quotes' / (DAY + '.json')).read_text())['meta']
    assert meta['vendor_kept'] == 1 and meta['sina_rows'] == 2


async def test_sweep_rate_limit_and_off_session(monkeypatch):
    now = at(DAY + 'T09:35:10')
    _patch_session(monkeypatch)
    async def universe(day):
        return ['600519']
    async def vendor(day):
        return {}
    monkeypatch.setattr(sr, '_universe', universe)
    monkeypatch.setattr(sr, '_vendor_rows', vendor)
    calls = []

    class Client:
        def __init__(self, **kw):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False
        async def get(self, url, headers=None):
            calls.append(url)
            return FakeResponse(line(clock='09:35:08'))
    import httpx
    monkeypatch.setattr(httpx, 'AsyncClient', Client)
    assert await sr.sweep(now) == 1
    assert await sr.sweep(now + timedelta(seconds=30)) == 0  # rate limited
    assert len(calls) == 1
    _patch_session(monkeypatch, phase=False)
    sr.reset()
    assert await sr.sweep(now + timedelta(seconds=61)) == 0  # outside session
    _patch_session(monkeypatch, state='closed')
    assert await sr.sweep(now + timedelta(seconds=61)) == 0  # holiday


async def test_sweep_stale_vendor_gets_refreshed(monkeypatch):
    now = at(DAY + 'T09:40:00')
    _patch_session(monkeypatch)
    async def universe(day):
        return ['600519']
    async def vendor(day):
        return {'600519': {'dm': '600519', 'p': 1400.0, 't': DAY + ' 09:30:00'}}
    monkeypatch.setattr(sr, '_universe', universe)
    monkeypatch.setattr(sr, '_vendor_rows', vendor)

    class Client:
        def __init__(self, **kw):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False
        async def get(self, url, headers=None):
            return FakeResponse(line(price='1500.00', clock='09:39:58'))
    import httpx
    monkeypatch.setattr(httpx, 'AsyncClient', Client)
    assert await sr.sweep(now) == 1
    assert sr.load_receipt(DAY)['600519']['p'] == 1500.0


def test_screen_merge_public_only_fills_and_never_overrides_newer_vendor(tmp_path, monkeypatch):
    from app.services import workbench as wb
    monkeypatch.setattr(wb, 'screen_health', lambda ev: [])
    monkeypatch.setenv('GUANMAI_STATE', str(tmp_path))
    # write a receipt into the isolated root
    now = at(DAY + 'T09:35:10')
    rows = {'002594': {'dm': '002594', 'mc': '比亚迪', 'p': 300.0, 'pc': 1.7, 'cje': 9e8,
                       't': DAY + ' 09:35:08', '_quote_api': 'sina_hq_batch'},
            '600519': {'dm': '600519', 'mc': '贵州茅台', 'p': 9999.0, 'pc': 0.0, 'cje': 1e8,
                       't': DAY + ' 09:31:00', '_quote_api': 'sina_hq_batch'},
            '301699': {'dm': '301699', 'mc': '未来', 'p': 50.0, 'pc': 1.0, 'cje': 1e8,
                       't': DAY + ' 15:00:00', '_quote_api': 'sina_hq_batch'}}
    sr._save(DAY, rows, {'swept_at': now.isoformat()})
    ev = {
        'basic_stock_list': {'status': 'ready', 'payload': [
            {'dm': '600519', 'mc': '贵州茅台'}, {'dm': '002594', 'mc': '比亚迪'}, {'dm': '301699', 'mc': '未来'}]},
        'market_snapshot_all': {'status': 'ready', 'payload': [
            {'dm': '600519', 'mc': '贵州茅台', 'p': 1500, 'pc': 1.2, 'cje': 5e8, 't': DAY + ' 09:35:05'}]},
        'basic_trade_calendar': {'status': 'ready', 'payload': [DAY]},
    }
    class Clock:
        @staticmethod
        def now(tz=None):
            return now
    monkeypatch.setattr(wb, 'datetime', Clock)
    report, _ = wb._score_screen(DAY, 'live', 'short', ev, ev, [], None, [DAY], None)
    rows_by_code = {r['code']: r for r in report['rows']}
    assert rows_by_code['002594']['price'] == 300.0  # hole filled from public leg
    assert rows_by_code['002594']['quote_api'] == 'sina_hq_batch'
    assert rows_by_code['600519']['price'] == 1500  # newer vendor wins over stale public
    assert '301699' not in rows_by_code  # future-stamped public row rejected
