"""Rebuild chart-period responses from matching local bar revisions, filling real gaps only."""
import asyncio
from datetime import date, datetime, time, timedelta

from sqlalchemy import text

from app.chart_feed.store import ParquetStore
from app.database import engine
from app.liangmai.parsing import number, records, source_date
from app.market_hours import time_grid
from app.services import daily_warehouse, five_day_chart as minutes, hour_chart as hours
from app.services import history_catalog, period_chart as periods
from app.services.data_evidence import SH
from app.services.market_session import stored_calendar


def gap_days(body):
    days = set(body.get('cache', {}).get('missing_days', []))
    days.update(body.get('coverage', {}).get('missing', []))
    days.update(s['day'] for s in body.get('days', []) if s.get('missing_times'))
    for name in ('missing_times', 'forming_missing_times'):
        days.update(t[:10] for t in body.get(name, []))
    return sorted(days)


def local_bars(code, days, frequency):
    """The minute warehouse stores daily yc separately from each candle's pc."""
    store = ParquetStore()
    rows, baselines = [], {}
    grid = time_grid({'1m': 1, '5m': 5, '60m': 60}[frequency])
    for d in days:
        prior_time, prior_close = None, None
        for r in store.read_frequency(code, d, frequency):
            t = r['time']
            hm = t[11:16]
            if r.get('code') != code or r.get('date') != d or r.get('frequency') != frequency or hm not in grid:
                continue
            if r.get('previous_close'):
                baselines[d] = r['previous_close']
            index = grid.index(hm)
            pc = r.get('previous_close') if index == 0 else prior_close if grid[index-1] == prior_time else None
            rows.append(dict(t=t, o=r['open'], h=r['high'], l=r['low'], c=r['close'],
                             pc=pc, v=r.get('volume_lots'), a=r.get('amount_yuan'), source_api=r.get('source'),
                             volume_basis='native_lots', **{k:r[k] for k in (
                                 'turnover_evidence','turnover_received_at','reported_lots','candidate_shares') if k in r}))
            prior_time, prior_close = hm, r['close']
    return rows, baselines


async def intraday_pull(upstream, code, days, end, interval):
    api, full = hours.kline_market(code)
    if interval == 1:
        from app.liangmai.minute_windows import fetch_minutes
        return await fetch_minutes(upstream,full,days,end.strftime('%Y%m%d%H%M%S'),15 if days[-1]==datetime.now(SH).date().isoformat() else 3600)
    et = min(end, datetime.combine(date.fromisoformat(days[-1]), time(15), SH))
    params = dict(full_code=full, interval=str(interval), cq='n',
                  st=days[0].replace('-', '')+'093000', et=et.strftime('%Y%m%d%H%M%S'),
                  lt=len(days)*{1:241, 5:48, 60:4}[interval])
    response = await upstream(api, params, ttl=15 if days[-1] == end.date().isoformat() and
                              end.date() == datetime.now(SH).date() else 3600)
    return records(response.get('data')) if response.get('ok') else []


async def previous_closes(code, days):
    """Read same-session independent baselines without loading historical minute bars."""
    async with engine.connect() as conn:
        rows = (await conn.execute(text("""SELECT DISTINCT ON(trade_date) trade_date,prev_close
            FROM wb_quote_observations WHERE code=:code AND trade_date=ANY(:days) AND prev_close>0
            ORDER BY trade_date,quote_at"""),dict(code=code, days=[date.fromisoformat(d) for d in days]))).all()
        spot = {d.isoformat():float(pc) for d, pc in rows}
        missing = [d for d in days if d not in spot]
        if missing:
            snapshots = (await conn.execute(text("""SELECT trade_date,jsonb_path_query_first(
                payload,'$[*] ? (@.dm == $code || @.code == $code)',jsonb_build_object('code',CAST(:code AS text)))
                FROM wb_evidence WHERE trade_date=ANY(:days) AND api IN ('market_snapshot_all',:api)
                AND status IN ('ready','local') ORDER BY fetched_at DESC"""),
                dict(code=code,days=missing,api='market_quote:'+code))).all()
            for d,row in snapshots:
                if row and source_date(row.get('t')) == d and (number(row.get('yc')) or 0) > 0:
                    spot.setdefault(d, number(row['yc']))
    return spot


async def minute_panel(code, day, count, now, upstream):
    state, days, previous, covered = await minutes.chart_sessions(day, count)
    status = 'calendar_unknown' if state == 'unknown' else 'closed' if state == 'closed' and count == 1 else 'ready' if covered else 'calendar_incomplete'
    body = dict(code=code, day=day, days=[], anchor_close=None, requested_session=state,
                status=status, through_day=days[-1] if days else None)
    if not days:
        return body, 'chart_bars', []
    api = hours.kline_market(code)[0]
    interval = 5 if api == 'market_bj_kline' else 1
    source_api = api if interval == 5 else 'kline_vip_history'
    # One range request obtains one provider revision. Historical minute archives are
    # intentionally never used to silently replace the provider's five-session package.
    raw, spot = await asyncio.gather(intraday_pull(upstream, code, days, now, interval),
                                     previous_closes(code, days))
    bars = minutes.bars_by_day(raw, days, interval, now)
    supplemented = [d for d in days if bars[d]]
    today = now.date().isoformat()
    if today in days and interval == 1 and raw:
        recent, bases = await asyncio.to_thread(local_bars, code, [today], '1m')
        local = minutes.bars_by_day(recent, [today], 1, now)[today]
        if local and (newest := max(local)) > max(bars[today], default=''):
            bars[today][newest] = local[newest]
        if today in bases:
            spot.setdefault(today,bases[today])
    # The previous full session's final trade cross-checks the opening candle's
    # pc. A missing closing print does not establish that session's close.
    closes = {d:{'c':rows['15:00']['c']} for d, rows in bars.items() if '15:00' in rows}
    for prior_day, d in zip([previous, *days[:-1]], days):
        prior, label = minutes.baseline(d, prior_day, spot.get(d), closes, bars[d])
        session = minutes.session_rows(d, bars[d], interval, now, prior, label)
        session['source'] = source_api
        body['days'].append(session)
    if status == 'ready' and any(s['status'] != 'ready' for s in body['days']):
        body['status'] = ('partial' if any(s['items'] for s in body['days']) else
                          'missing' if any(s['available_through'] for s in body['days']) else 'pending')
    body['anchor_close'] = body['days'][0]['previous_close']
    return body, source_api, supplemented


def day_from_hours(base):
    """A four-hour candle covers one complete A-share session, never the lunch break."""
    days = base['trade_days']
    end = datetime.fromisoformat(base['cutoff'])
    hourly = {r['t']:r for r in base['items']}
    body = hours.build(days, 240, end, {}, hourly)
    for bar in body['items']:
        d = bar['t'][:10]
        native = sum(hourly[d+' '+hm+':00']['source'] == '量脉原生60分钟' for hm in hours.SIXTY)
        if native == 4:
            bar['source'] = '4根量脉原生60分钟合成'
        elif native == 0:
            bar['source'] = '48根5分钟线合成'
        else:
            bar['source'] = f'{native}根原生60分钟＋{4-native}根由完整5分钟线合成的小时线'
    active = end.date().isoformat()
    if active in days and end.time() < time(15):
        # A forming 4h candle advances on completed exchange hours. A missing
        # minute in the next hour cannot retract the hours already observed.
        pending = [t for t in base['missing_times'] if t[:10] == active]
        pending.extend(base['forming_missing_times'])
        body['forming_missing_times'] = sorted(set(pending))
        parts = [hourly[k] for hm in hours.SIXTY if (k := active+' '+hm+':00') in hourly
                 and hourly[k].get('complete') and k <= end.strftime('%Y-%m-%d %H:%M:%S')]
        if parts:
            forming = hours.aggregate(parts, '已收盘1小时线合成')
            forming.update(complete=False, asof=parts[-1]['t'], scheduled_end=active+' 15:00:00',
                           completed_hours=len(parts), input_times=[r['t'] for r in parts])
            body['forming'] = forming
        else:
            body['forming'] = None
            body['forming_reason'] = '尚无已收盘的本交易日小时线'
        has_bars = bool(body['items'] or body['forming'])
        body['status'] = (('partial' if has_bars else 'missing') if body['missing_times'] or pending
                          else 'ready' if has_bars else 'pending')
    if base.get('status') in ('calendar_unknown','calendar_incomplete'):
        body['status'] = base['status']
    if base.get('gaps'):
        body['gaps'] = base['gaps']
    return {**{k:base[k] for k in ('code','trade_days','cutoff','adjustment','note')},
            'interval':240, **body}


async def bars_panel(code, day, period, now, upstream, get_base5):
    interval = {'5m':5, '1h':60, '4h':240}[period]
    if interval == 240:
        base = await get_base5(code, day, '1h')
        return day_from_hours(base), 'local_1h', []
    state, days, _, covered = await minutes.chart_sessions(day, 5 if interval == 5 else 10)
    end = min(now, datetime.combine(date.fromisoformat(day), time(15), SH))
    meta = dict(code=code, interval=interval, trade_days=days, cutoff=end.isoformat(), adjustment='n',
                note='5分钟与60分钟按交易时段收盘，4小时按一个A股交易日合成。成交量、成交额沿用源单位。')
    if not days:
        return {**meta, **hours.build([], interval, end, {}, {}), 'status':'calendar_unknown'}, 'chart_bars', []
    api = hours.kline_market(code)[0]
    supplemented = []
    hourly = {}
    if interval == 5:
        (native, _base), archived = await asyncio.gather(asyncio.to_thread(local_bars, code, days, '5m'),
                                                         hours.cached(days, code, 5, end))
        bars = hours.read_bars(native, days, 5, end)
        # The raw archive retains each native candle's pc and unnormalized size units.
        bars.update(archived)
        cutoff = end.strftime('%Y-%m-%d %H:%M:%S')
        need = [d for d in days if any((ts:=d+' '+hm+':00') <= cutoff and ts not in bars for hm in hours.FIVE)]
        if need:
            window = [d for d in days if need[0] <= d <= need[-1]]
            raw = await intraday_pull(upstream, code, window, end, 5)
            new = hours.read_bars(raw, set(need), 5, end)
            supplemented = sorted({t[:10] for t in new.keys()-bars.keys()})
            for r in new.values():
                r['source_api'] = api
            bars.update(new)
    else:
        cutoff = end.strftime('%Y-%m-%d %H:%M:%S')
        hourly = await hours.cached(days, code, 60, end)
        need = [d for d in days if any((t:=d+' '+hm+':00') <= cutoff and t not in hourly for hm in hours.SIXTY)]
        if need:
            window = [d for d in days if need[0] <= d <= need[-1]]
            raw = await intraday_pull(upstream, code, window, end, 60)
            found = hours.read_bars(raw, set(need), 60, end)
            supplemented = sorted({t[:10] for t in found.keys()-hourly.keys()})
            for t, row in found.items():
                row['source_api'] = api
                hourly.setdefault(t, row)
        # Read 5m only for blocks without a native hour, including the active,
        # unfinished block. Resolve the same two five-session keys as direct 5m.
        fallback_days = {d for d in days for block in hours.HOURS
                         if d+' '+block[0]+':00' <= cutoff and d+' '+block[-1]+':00' not in hourly}
        windows = [(days[:-5], days[-6])] if len(days) > 5 else []
        windows.append((days[-5:], day))
        anchors = [anchor for window, anchor in windows if fallback_days.intersection(window)]
        sources = await asyncio.gather(*(get_base5(code, anchor) for anchor in anchors))
        bars = {r['t']:r for src in sources for r in src.get('items', []) if r['t'][:10] in fallback_days}
    body = {**meta, **hours.build(days, interval, end, bars, hourly)}
    if interval > 5:
        source_gaps = []
        for d in days:
            for block in hours.HOURS:
                if d+' '+block[-1]+':00' in hourly:
                    continue
                source_gaps.extend(t for hm in block if (t:=d+' '+hm+':00') <= cutoff and t not in bars)
        if source_gaps:
            body['gaps'] = {'missing_times':source_gaps}
    if state == 'unknown' or not covered:
        body['status'] = 'calendar_incomplete'
    return body, api, supplemented


async def chart_day_evidence(day, code):
    """Only fetch source tables the existing history renderer actually inspects."""
    keys = ['basic_trade_calendar','calendar_previous_year','basic_stock_list','market_snapshot_all',
            'stockpool_strong','stockpool_broken_board','stockpool_subnew','sector_of_stock:'+code,
            'limit_prices:'+code,'paper_live_limits:'+code,'market_quote:'+code]
    async with engine.connect() as conn:
        rows = (await conn.execute(text("""SELECT api,status,fetched_at,payload FROM wb_evidence
              WHERE trade_date=:day AND api=ANY(:keys)"""),dict(day=day,keys=keys))).mappings().all()
    return {r['api']:dict(r) for r in rows}


def calendar_bars(daily, native, period, end, sessions):
    """Preserve each genuine completed native candle, even across differing daily revisions."""
    aggregates, _, _ = periods.build_periods(daily, [], period, end, sessions)
    candles = {b['period_start']:b for b in aggregates}
    originals, ambiguous = {}, set()
    for row in native:
        stamp = source_date(row.get('t'))
        if not stamp or stamp > end or not periods.valid_prices(row) or number(row.get('sf')) == 1:
            continue
        if any(row.get(k) is not None and (number(row[k]) is None or number(row[k]) < 0) for k in ('v','a')):
            continue
        start, finish = periods.period_bounds(date.fromisoformat(stamp), period)
        lo, hi = start.isoformat(), finish.isoformat()
        # Liangmai labels native candles at period-end. Some archived series label
        # the last trading session; accept that only with calendar corroboration.
        trading_days = [d for d in sessions if lo <= d <= hi]
        if stamp != hi and (not trading_days or max(trading_days) != stamp):
            continue
        if hi > end and (not trading_days or any(end < d <= hi for d in sessions)
                         or not any(d >= hi for d in sessions)):
            continue
        if lo in originals and originals[lo] != row:
            ambiguous.add(lo)
        originals[lo] = row
    verified = mismatches = 0
    for lo, row in originals.items():
        if lo in ambiguous:
            continue
        existing = candles.get(lo)
        stamp = source_date(row['t'])
        if existing is not None:
            if '周期未结束' in existing['partial_reason'] or stamp < existing['t']:
                continue
            if not existing['partial']:
                if periods.matches(row, existing):
                    verified += 1
                else:
                    mismatches += 1
        else:
            _, finish = periods.period_bounds(date.fromisoformat(stamp), period)
            existing = dict(t=stamp, period_start=lo, period_end=finish.isoformat(), first_trade_date=None, sessions=None)
            candles[lo] = existing
        existing.update({k:number(row.get(k)) for k in hours.FIELDS},
                        source='native', partial=False, partial_reason='')
    return [candles[k] for k in sorted(candles)], verified, mismatches


async def calendar_panel(code, day, period, view, now, upstream):
    api = 'market_bj_kline' if code.startswith(('4', '8', '92')) else 'kline_history'
    full = code+'.BJ' if api == 'market_bj_kline' else code

    async def retrieve(end, limit):
        response = await upstream(api, dict(full_code=full, interval='d', cq='f',
                                  et=end.replace('-', ''), lt=limit), ttl=3600)
        return records(response.get('data')) if response.get('ok') else []

    if period == 'day':
        async def supplement(symbol, end, sessions):
            limit = await asyncio.to_thread(daily_warehouse.snapshot_length, symbol, end, sessions)
            source = await retrieve(end, limit)
            checked = daily_warehouse.inspect(source, sessions, min(sessions), end)
            if checked['conflict_dates'] or checked['invalid_dates'] or not checked['items']:
                return None
            items = checked['items']
            return dict(key='unified',items=items,adjustment='前复权',status='ready',
                        end=items[-1]['t'],count=len(items),fetched_at=now.isoformat())

        async def evidence(selected):
            return await chart_day_evidence(selected, code)
        body = await history_catalog.history_chart(code, day, view, refresh=supplement, load_evidence=evidence)
        if body['items'] and body['coverage']['missing']:
            body['status'] = 'partial'
        return body, 'managed_history' if body['source_kind'] == 'managed_history' else api, []

    cutoff = history_catalog.chart_cutoff(day, view, today=now)
    end = (date.fromisoformat(cutoff)-timedelta(days=1)).isoformat()
    sessions, local, native = await asyncio.gather(stored_calendar(), asyncio.to_thread(daily_warehouse.read_series, code, cutoff),
        upstream(api, dict(full_code=full, interval=periods.INTERVAL[period], cq='f',
                           et=end.replace('-', ''), lt=periods.DAILY_LIMIT), ttl=3600))
    native_rows = records(native.get('data')) if native.get('ok') else []
    expected = sorted(d for d in sessions if d <= end)
    source = (local or {}).get('items', [])
    local_only = True
    observed = {row['t'] for row in source}
    # Local data and upstream data are two separate forward-adjustment revisions.
    # Never insert isolated prices from one revision into the other.
    need = not source or not expected or expected[-1] not in observed or any(
        d not in observed for d in expected if d >= source[0]['t'])
    # Native earlier periods reveal when the local daily revision is only a trailing window.
    earliest_native = min((d for r in native_rows if (d:=source_date(r.get('t'))) and d<=end), default=None)
    if need or (earliest_native and observed and earliest_native < min(observed)):
        remote = await retrieve(end, periods.DAILY_LIMIT)
        remote_days = {d for r in remote if (d:=source_date(r.get('t'))) and d <= end}
        if remote_days and max(remote_days) >= max(observed, default='') and not remote_days < observed:
            source, local_only = remote, False
    items, verified, mismatches = await asyncio.to_thread(calendar_bars, source, native_rows, period, end, sessions)
    partial = [dict(t=r['t'], reason=r['partial_reason']) for r in items if r['partial']]
    observed_rows, invalid = {}, set()
    for row in source:
        d = source_date(row.get('t'))
        if not d or d > end:
            continue
        if d in observed_rows and observed_rows[d] != row:
            invalid.add(d)
        observed_rows[d] = row
        if number(row.get('sf')) != 1 and (not periods.valid_prices(row) or number(row.get('v')) == 0):
            invalid.add(d)
    first = min(observed_rows, default=end)
    raw_gaps = invalid | {d for d in expected if d >= first and d not in observed_rows}
    native_periods = {b['period_start'] for b in items if b['source']=='native'}
    missing = sorted(d for d in raw_gaps if
                     periods.period_bounds(date.fromisoformat(d), period)[0].isoformat() not in native_periods)
    body = dict(period=period, view=view, signal_date=day, bar_cutoff_exclusive=cutoff, adjustment='前复权',
                source_kind=('native_checked' if verified and not mismatches else 'native') if native_periods else 'daily_aggregate', local_only=local_only, native_verified=verified,
                native_mismatches=mismatches, items=items, count=len(items),
                start=(items[0]['first_trade_date'] or items[0]['t']) if items else None, end=items[-1]['t'] if items else None,
                partial_periods=partial, status=('partial' if missing else 'ready') if items else 'missing')
    if missing:
        body['cache'] = {'missing_days':missing}
    return body, api, []
