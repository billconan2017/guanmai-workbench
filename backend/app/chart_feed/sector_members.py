"""Dated, read-only drill-down. Keep auction, BK and industry names distinct."""
import asyncio
from datetime import datetime
import logging
import re
import time

import pyarrow as pa
import pyarrow.parquet as pq

from app.liangmai.parsing import records
from app.services import audit_samples
from app.services.data_evidence import SH, quote_time
from .market_snapshots import SnapshotStore
from .period_cache import request_background_source
from .period_store import _replacement

log = logging.getLogger(__name__)
API = 'auction_morning_sector_members_pro'
POOLS = ('stockpool_limit_up', 'stockpool_broken_board', 'stockpool_strong')


def _item(code, name):
    if isinstance(code, str) and re.fullmatch('[0-9]{6}', code) and isinstance(name, str) and name.strip():
        return {'code': code, 'name': name.strip()}


async def _day_names(day):
    from .market_snapshots import read_evidence
    result = await read_evidence(day, ['basic_stock_list'])
    rows, stamp = result.get('basic_stock_list', ([], None))
    if not quote_time(stamp) or quote_time(stamp).date().isoformat() != day:
        return {}
    return {r['dm'].split('.')[0]: r['mc'] for r in records(rows)
            if isinstance(r.get('dm'), str) and r.get('mc')}


def _auction_rows(rows, day, board, names=None):
    valid = {}
    for row in rows:
        if row.get('date') != day or str(row.get('bkCode')) != board:
            continue
        code = row.get('code')
        if not isinstance(code, str) or not re.fullmatch('[0-9]{6}', code):
            continue
        name = row.get('name') or (names or {}).get(code)
        item = {'code':code, 'name':str(name or '').strip(),
                'name_source': API if row.get('name') else ('basic_stock_list' if name else None)}
        if item:
            valid[item['code']] = item
    return list(valid.values())


def _path(store, day):
    return store.path('auction-review', day).with_name('auction-members.parquet')


def _archive(store, day):
    path = _path(store, day)
    if not path.is_file():
        return {}
    try:
        data = pq.ParquetFile(path).read().to_pylist()
    except (OSError, pa.ArrowInvalid):
        log.warning('竞价成员归档无法读取 %s', day)
        return {}
    return {row['board']: row for row in data if row.get('day') == day and row.get('board')
            and row.get('items') and quote_time(row.get('received_at'))}


def _save(store, day, snapshot):
    # One small table per trading day. An interrupted run resumes at the first
    # unverified board; the old file remains readable throughout publication.
    path = _path(store, day)
    path.parent.mkdir(exist_ok=True, parents=True)
    with _replacement(path) as tmp:
        pq.write_table(pa.Table.from_pylist(list(snapshot.values())), tmp, compression='zstd')


def _sample(day, board):
    sample = audit_samples.read(API, {'tradeDate': day, 'bkCode': board}, day) or {}
    items = _auction_rows(sample.get('rows', ()), day, board)
    if not items or not quote_time(sample.get('fetched_at')):
        return None
    complete = not sample.get('truncated') and len(items) == sample.get('total_rows')
    return dict(day=day, board=board, received_at=sample['fetched_at'], items=items,
                source=API, complete=complete, capture='audit')


def get_members(day, kind, code, store=None):
    store = store or SnapshotStore()
    base = dict(day=day, kind=kind, code=code)
    missing = dict(**base, status='missing', items=[], reason='该日未留存同口径成分', source_at=None)
    if kind == 'auction':
        saved = _archive(store, day).get(code) or _sample(day, code)
        if not saved:
            return missing
        return dict(**base, status='ready' if saved['complete'] else 'partial',
                    label='当日竞价成员', items=saved['items'], source=API,
                    received_at=saved['received_at'], source_at=None,
                    reason=None if saved['complete'] else '仅有部分成员回执')
    # A BK concept cannot be substituted with a similarly named provider leaf.
    if kind != 'industry':
        return missing
    capital = store.read('capital-flow', day)
    if not capital:
        return missing
    sectors = capital.body.get('sectors', [])
    names = [s.get('name') for s in sectors if s.get('kind') == kind and s.get('code') == code]
    if len(names) != 1 or not names[0] or sum(s.get('kind') == kind and s.get('name') == names[0] for s in sectors) != 1:
        return missing
    mood = store.read('mood-snapshot', day)
    if not mood:
        return missing
    matches, capture = {}, {}
    for api in POOLS:
        rows, at = mood.sources.get(api, ([], None))
        if not quote_time(at):
            continue
        for row in records(rows):
            if row.get('hy') != names[0] or row.get('date', day) != day:
                continue
            item = _item(row.get('dm'), row.get('mc'))
            if item:
                matches[item['code']] = item
                capture[api] = at
    if not matches:
        return missing
    return dict(**base, status='partial', items=list(matches.values()), label='同名行业 · 当日股池',
                source_at=None, received_at=max(capture.values()), sources=capture,
                reason='仅列涨停、炸板、强势池中的同名行业样本')


async def capture(day, store=None, request=request_background_source, *, interval=3, budget=120):
    """One elected collector, outside the 09:15–09:25 observation period.
    At most 20 background requests/minute at the normal 3s spacing, also
    subject to the shared gateway budget. Stop on throttling or outage.
    """
    store = store or SnapshotStore()
    panel = await asyncio.to_thread(store.read, 'auction-review', day)
    rows = panel.body.get('sectors', []) if panel else []
    rows = [*rows, *await asyncio.to_thread(late_boards, day, rows, store)]
    boards = list(dict.fromkeys(str(r['code']) for r in rows
                                if re.fullmatch('[0-9]{6,8}', str(r.get('code', '')))))
    saved = await asyncio.to_thread(_archive, store, day)
    names = None
    deadline, calls, failures = time.monotonic()+budget, 0, 0
    for board in boards:
        if saved.get(board, {}).get('complete'):
            continue
        receipt = await asyncio.to_thread(_sample, day, board)
        if not receipt or not receipt['complete']:
            if calls:
                await asyncio.sleep(interval)
            if time.monotonic()+18 > deadline or calls >= 30:
                break
            calls += 1
            try:
                result = await request(API, {'tradeDate': day, 'bkCode': board})
            except (TimeoutError, OSError):
                break
            if str(result.get('code')) in ('429','rate_limited','timeout','502','503'):
                break
            rows = records(result.get('data')) if result.get('ok') else []
            if names is None and any(not row.get('name') for row in rows):
                names = await _day_names(day)
            items = _auction_rows(rows, day, board, names)
            if not items or len(items) != len(rows):
                failures += 1
                if failures >= 2:
                    break
                continue
            failures = 0
            receipt = dict(day=day, board=board, received_at=datetime.now(SH).isoformat(),
                           items=items, source=API, complete=True, capture='gateway')
        saved[board] = receipt
        await asyncio.to_thread(_save, store, day, saved)
    gaps = [b for b in boards if not saved.get(b, {}).get('complete')]
    summary = dict(day=day, boards=len(boards), verified=len(boards)-len(gaps),
                   calls=calls, missing=gaps, status='missing' if not boards else 'partial' if gaps else 'ready')
    log.log(logging.INFO if summary['status']=='ready' else logging.WARNING, '竞价成员 %s', summary)
    return summary


def _late_path(store, day):
    return store.path('auction-review', day).with_name('auction-supplement.parquet')


def late_boards(day, primary, store=None):
    """Never mix an after-open receipt into the original 09:26 leaderboard."""
    path = _late_path(store or SnapshotStore(), day)
    if not path.is_file():
        return []
    listed = {str(row.get('code')) for row in primary}
    try:
        rows = pq.ParquetFile(path).read().to_pylist()
    except (OSError, pa.ArrowInvalid):
        log.warning('竞价补充截面无法读取 %s', day)
        return []
    return [r for r in rows if r.get('day') == day and r.get('code') not in listed
            and re.fullmatch('[0-9]{6,8}', str(r.get('code',''))) and quote_time(r.get('received_at'))]


async def preserve_late_boards(day, store=None):
    """Project the first same-day receipt of each additional board to a separate file."""
    from sqlalchemy import text
    from app.database import engine
    from app.liangmai.parsing import number
    store = store or SnapshotStore()
    opening = await asyncio.to_thread(store.read, 'auction-review', day)
    if not opening:
        return 0
    known = {str(r.get('code')) for r in opening.body.get('sectors', [])}
    start = datetime.fromisoformat(day + 'T09:30:00').replace(tzinfo=SH)
    async with engine.connect() as c:
        rows = (await c.execute(text("""
            SELECT fetched_at, payload FROM wb_evidence_history
            WHERE trade_date=:day AND api='auction_morning_sector_pro' AND status='ready'
              AND fetched_at >= :start AND fetched_at < :end
            ORDER BY fetched_at, id
        """), dict(day=day,start=start,end=start.replace(hour=23, minute=59, second=59, microsecond=999999)))).all()
    additions = {}
    for at, batch in rows:
        for r in records(batch):
            key = str(r.get('bkCode',''))
            pct = number(r.get('jjzf'))
            if (key in known or key in additions or not re.fullmatch('[0-9]{6,8}',key)
                    or r.get('date') != day or not r.get('bkName') or pct is None):
                continue
            additions[key] = dict(day=day,code=key,name=r['bkName'],auction_change=pct,
                                  up=number(r.get('szjs')),down=number(r.get('xdjs')),
                                  received_at=at.astimezone(SH).isoformat(),late=True)
    def publish():
        retained = {r['code']:r for r in late_boards(day, opening.body.get('sectors', []),store)}
        for key, row in additions.items():
            if key not in retained or row['received_at'] < retained[key]['received_at']:
                retained[key] = row
        if retained:
            with _replacement(_late_path(store, day)) as tmp:
                pq.write_table(pa.Table.from_pylist(list(retained.values())),tmp,compression='zstd')
        return len(retained)
    return await asyncio.to_thread(publish)
