"""K0 read-only dated source adapters; no application imports, remote calls or trading writes."""
from collections import Counter, defaultdict
from contextlib import closing
import csv
from datetime import date, datetime, time
from functools import lru_cache
from io import TextIOWrapper
import json
from math import isfinite
from pathlib import Path
import re
import sqlite3
import zipfile
from zoneinfo import ZoneInfo

ROOT=Path('/srv/guanmai/market')
BASICS=ROOT/'A股交易基础数据'
BOARDS=ROOT/'stock/A股数据_打板/行业概念板块'
WH=Path.home()/'.local/share/guanmai/warehouse'
REPORTS=WH/'history_repair/reports'
DAILY_REPORT = 'kline_vip_history_2026-09-22_2026-12-10'


def p1_gate(directory=REPORTS):
    """K0 uses daily features. Only the complete daily warehouse is its data prerequisite."""
    path=directory/(DAILY_REPORT+'.json')
    try:
        report=json.loads(path.read_text())
    except (FileNotFoundError,ValueError):
        return {}, [DAILY_REPORT+'：缺少全市场日线验收文件']
    if not isinstance(report,dict):
        return {}, ['日线验收文件结构错误']
    expected,start,end=DAILY_REPORT.rsplit('_',2)
    keys=('start','end','dataset','scope','processed_all','target_met','pending_jobs','series_at_end','complete_pct','checks')
    evidence={DAILY_REPORT:{k:report.get(k) for k in keys}}
    scope=report.get('scope') or 0
    reasons=[]
    if (report.get('dataset')!=expected or report.get('start')!=start or report.get('end')!=end or
            scope<5500 or report.get('processed_all') is not True or report.get('pending_jobs')!=0):
        reasons.append('日线全市场范围、日期或待处理数未达到要求')
    if (report.get('target_met') is not True or (report.get('series_at_end') or 0)!=scope or
            (report.get('complete_pct') or 0)<98):
        reasons.append('日线覆盖未达到全市场最新交易日或完整率不足98%')
    return evidence,reasons


def read_csv(path):
    with path.open(encoding='utf-8-sig',newline='') as f:
        return list(csv.DictReader(f))


def calendar():
    return sorted({r['日期'] for r in read_csv(BASICS/'交易日历.csv')
                   if r['交易所']=='SSE' and r['是否交易']=='交易'})


def dated(day,folder,prefix):
    return BASICS/folder/day[:7]/(prefix+'_'+day.replace('-','')+'.csv')


def date_field(raw):
    return date.fromisoformat(raw).isoformat() if raw else None


def listings():
    result={}
    # Use both listed and delisted files so delisted securities remain eligible historically.
    for f in ('股票列表.csv','退市股票列表.csv'):
        for r in read_csv(BASICS/f):
            code=r['TS代码']
            if re.fullmatch(r'(?:[036]\d{5}\.(?:SH|SZ)|[489]\d{5}\.BJ)',code):
                result[code]=(date_field(r['上市日期']),date_field(r['退市日期']))
    return result


def dated_rows(day,folder,prefix):
    rows=read_csv(dated(day,folder,prefix))
    if any(date_field(r.get('交易日期'))!=day for r in rows):
        raise ValueError('日期文件与交易日不一致：'+folder)
    return rows


def universe(day,master):
    # Full dated upper/lower limit file is the historical universe; a present-day
    # stock list alone would silently lose delisted names. Unknown symbol metadata is counted.
    universe=dated_rows(day,'涨跌停价格_每日更新','每日涨跌停价格')
    st=dated_rows(day,'ST股票列表_每日更新','ST股票列表')
    paused=dated_rows(day,'停复牌_每日更新','每日停复牌')
    if not st or not universe:
        raise ValueError('风险或证券范围文件为空')
    banned={r['股票代码'] for r in st} | {r['股票代码'] for r in paused if r['停复牌类型']=='停牌'}
    eligible=[]
    counts=Counter()
    for code in sorted({r['股票代码'] for r in universe}):
        if code not in master:
            counts['missing_listing_or_non_a']+=1
            continue
        since,until=master[code]
        if not since or since>day or (until and until<=day) or (date.fromisoformat(day)-date.fromisoformat(since)).days<400:
            counts['listing_age_or_inactive']+=1
        elif code in banned:
            counts['st_or_suspended']+=1
        else:
            eligible.append(code)
    return eligible,dict(counts)


def industries(day):
    folder=BOARDS/'板块成分_通达信'/day[:7]
    info=BOARDS/'增量数据/板块信息_通达信'/day[:7]/(day+'.csv')
    z=folder/('板块成分_TDX_'+day.replace('-','')+'.zip')
    if not z.is_file() or not info.is_file():
        return {}
    memberships=defaultdict(set)
    with zipfile.ZipFile(z) as src:
        for r in read_csv(info):
            if r['板块类型']!='行业板块' or date_field(r['交易日期'])!=day:
                continue
            key=r['板块代码']+'.csv'
            if key not in src.namelist():
                continue
            with TextIOWrapper(src.open(key),encoding='utf-8-sig') as member:
                for row in csv.DictReader(member):
                    if row['板块代码']==r['板块代码'] and date_field(row['交易日期'])==day:
                        memberships[row['成分股票代码']].add(r['板块名称'])
    return {s:next(iter(v)) for s,v in memberships.items() if len(v)==1}


def limit_up_observation(day):
    # The old importer writes every row of its date-specific closing-limit file,
    # then merges ladder metadata. A lone ladder is not a closing-limit universe.
    snapshots=[]
    basename='涨停_'+day.replace('-','')+'.csv'
    for f in ('market_cache_cold.db','market_cache_backup.db','market_cache.db'):
        path=WH/'legacy'/f
        if not path.is_file():
            continue
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as db:
            rows=db.execute("""SELECT code,source,source_file FROM stock_limit_history
                     WHERE trade_date=? AND limit_type='ZT'""",(day,)).fetchall()
        if rows and all(str(source).startswith('smb-涨停') and Path(file or '').name==basename for _,source,file in rows):
            snapshots.append({c.split('.')[0] for c,_,_ in rows})
    if snapshots and all(s==snapshots[0] for s in snapshots):
        return {'count':len(snapshots[0]),'source':'stock_limit_history / '+basename}
    return {'count':None,'source':None}


class Prices:
    def __init__(self):
        self.factors=zipfile.ZipFile(ROOT/'复权因子_tushare/复权因子.zip')

    def close(self):
        self.series.cache_clear()
        self.factors.close()

    @lru_cache(maxsize=64)
    def series(self,symbol):
        code=symbol.split('.')[0]
        try:
            with TextIOWrapper(self.factors.open(symbol+'.csv'),encoding='utf-8-sig') as stream:
                adj={date_field(r['交易日期']):float(r['复权因子']) for r in csv.DictReader(stream) if r['股票代码']==symbol}
            rows=read_csv(ROOT/'stock/A股数据'/code/(code+'_daily.csv'))
        except (FileNotFoundError,KeyError):
            return {}
        prices={}
        for r in rows:
            d=r['日期']
            if d not in adj or r['股票代码']!=code or not isfinite(adj[d]) or adj[d]<=0:
                continue
            try:
                o,h,l,c,v,a=(float(r[k]) for k in ('开盘','最高','最低','收盘','成交量','成交额'))
            except (ValueError,TypeError):
                continue
            if not all(map(isfinite,(o,h,l,c,v,a))) or not 0<l<=min(o,c)<=max(o,c)<=h or v<=0 or a<=0:
                continue
            prices[d]=(o,h,l,c,v,a,adj[d])
        return prices

    def features(self,symbol,day):
        bars=self.series(symbol)
        if day not in bars:
            raise ValueError('切点缺少已成交日线或当日复权因子')
        dates=sorted(d for d in bars if d<=day)[-400:]
        if len(dates)!=400:
            raise ValueError('前复权六字段有效历史不足400根')
        base=bars[day][-1]
        data=[]
        for d in dates:
            o,h,l,c,v,a,f=bars[d]
            # QFQ anchored at the cutoff: future splits/dividends cannot change these inputs.
            data.append([p*f/base for p in (o,h,l,c)]+[v,a])
        return dates,data

    def actual_path(self,symbol,day,future):
        bars=self.series(symbol)
        if day not in bars or not future or future[-1] not in bars:
            raise ValueError('标签到期日缺少交易日收盘或复权因子')
        # Missing intermediate closes leave chart gaps; a known horizon return remains measurable.
        return [bars[d][3]*bars[d][-1]/bars[day][-1] if d in bars else None for d in future]
