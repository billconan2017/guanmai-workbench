"""Local, read-only inputs for the diary study. Never use the next day's winners
to decide where to look for an auction print. Price files are raw, not adjusted.
"""
import argparse
import csv
import json
import os
import sqlite3
import subprocess
import zipfile
import zlib
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

from app.services import limit_diary as diary
from app.services.sector_evolution import LIMIT, BROKEN
from app.liangmai.parsing import records

START = '2024-01-02'
OLD_END = '2026-06-05'
RECENT_START = '2026-09-17'
EXCLUDED = {'超跌', 'ST板块', 'ST摘帽'}
GROUPS = {
    'repair': ('冰点后修复', '昨日冰点，今天涨停数和封板率双升。板块至少两只涨停且数量增加，观察板块涨停股。'),
    'second': ('热点二进三', '板块连续三天有涨停，今天至少两只。只看今天的二板股，不要求明天晋级。'),
    'new': ('退潮中新封板', '今天退潮。板块昨日有涨停、今天至少两只涨停，观察其中首次封板的股票。'),
    'leader': ('高潮后转强', '前天高潮，昨日分歧或退潮。今日板块涨停数回升至至少两只，观察其中连续两板及以上的最高板，含并列。'),
}


def database(path):
    conn = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)
    conn.execute('pragma query_only=on')
    return conn


def tuples(query):
    env = dict(os.environ, PGOPTIONS='-c default_transaction_read_only=on -c statement_timeout=45000')
    text = subprocess.check_output(['psql', '-XAtq', '-v', 'ON_ERROR_STOP=1', '-c', query],
                                   env=env, text=True)
    return [json.loads(line) for line in text.splitlines()]


def pool(day, up, broken, levels=None, received=None):
    valid = bool(up and broken and not up.keys() & broken)
    info = dict(day=day, limit_up=len(up), broken=len(broken), final=valid, gaps=[],
                seal_rate=diary._pct(len(up), len(up)+len(broken)) if valid else None)
    return dict(info=info, stocks=up, levels=levels, received=received)


def read_old(root):
    up, broken = defaultdict(dict), defaultdict(set)
    for name in ('market_cache_cold.db', 'market_cache_backup.db'):
        with database(root/name) as db:
            for d, code, title, kind, labels in db.execute("""
                SELECT trade_date, code, name, limit_type, sector FROM stock_limit_history
                WHERE trade_date BETWEEN '2023-11-01' AND '2026-06-05' AND limit_type IN ('ZT','ZB')
                  AND upper(name) NOT LIKE '%ST%' """):
                code = code.split('.')[0]
                if kind == 'ZB':
                    broken[d].add(code)
                else:
                    if code in up[d]:
                        raise ValueError(f'重复股票 {d} {code}')
                    tags = {s.strip() for s in (labels or '').split('、') if s.strip()}
                    up[d][code] = (title, sorted(tags - EXCLUDED))
    return {d:pool(d, stocks, broken[d]) for d, stocks in up.items()}


def read_new(days, end, warehouse):
    sessions = defaultdict(lambda: ({}, {}))
    ranks = {}
    # Use the first pre-open rank receipt only as an independent cross-check.
    for d, api, at, payload in tuples("""
        SELECT json_build_array(trade_date,api,fetched_at,payload) FROM (
          SELECT DISTINCT ON (trade_date,api) trade_date,api,fetched_at,payload
          FROM wb_evidence_history WHERE status='ready'
          AND api IN ('stockpool_limit_up','stockpool_broken_board','auction_morning_grab_amount')
          AND trade_date>='2026-09-17' AND trade_date=(fetched_at AT TIME ZONE 'Asia/Shanghai')::date::text
          AND (api!='auction_morning_grab_amount' OR
               (fetched_at AT TIME ZONE 'Asia/Shanghai')::time >= '09:25' AND
               (fetched_at AT TIME ZONE 'Asia/Shanghai')::time < '09:30')
          ORDER BY trade_date,api,CASE WHEN api='auction_morning_grab_amount' THEN fetched_at END,
                   fetched_at DESC,id DESC) h"""):
        if d>end:
            continue
        if api == 'auction_morning_grab_amount':
            for r in records(payload):
                if r.get('time') == d and str(r.get('period')) == '0':
                    ranks[d, r.get('code')] = [at, r.get('openAmt'), r.get('qczf')]
        else:
            sessions[d][0][api] = records(payload)
            sessions[d][1][api] = at
    asof = datetime.fromisoformat(end+'T23:59:59+08:00')
    data = diary._with_archives(days, sessions, asof, diary.SnapshotStore(warehouse/'snapshots'))
    result = {}
    for d in days:
        frame = diary._frame(d, data[d], asof)
        if not frame.info['final'] or not frame.reliable:
            continue
        up = {k: (v['name'], [v['industry']] if v['industry'] else []) for k,v in frame.up.items()}
        result[d] = pool(d, up, set(frame.broken), {k:v['height'] for k,v in frame.up.items()},
                         frame.info['received_at'])
    return result, ranks


def classify(today, before, earlier):
    """Only information dated through the signal close is passed in."""
    g = defaultdict(set)
    t, p = today['info'], before['info']
    for name, codes in today['sectors'].items():
        if len(codes)<2:
            continue
        n = len(before['sectors'].get(name, ()))
        rising = len(codes)>n
        top = max(today['levels'][code] for code in codes)
        for code in codes:
            h = today['levels'][code]
            if (before['info']['phase']=='冰点' and t['limit_up']>p['limit_up']
                    and t['seal_rate']>p['seal_rate'] and rising):
                g['repair',code].add(name)
            if h==2 and n and earlier['sectors'].get(name):
                g['second',code].add(name)
            if h==1 and t['phase']=='退潮' and n:
                g['new',code].add(name)
            if (earlier['info']['phase']=='高潮' and p['phase'] in ('分歧','退潮')
                    and rising and h==top and top>=2):
                g['leader',code].add(name)
    return g


def signals(days, sessions, source):
    history, candidates = [], []
    for day in days:
        cur = sessions.get(day) or pool(day, {}, set())
        prev = history[-1]['levels'] if history else {}
        if cur['levels'] is None:
            cur['levels'] = {k:prev.get(k,0)+1 for k in cur['stocks']}
        sectors = defaultdict(set)
        for code, (_, tags) in cur['stocks'].items():
            for name in tags:
                sectors[name].add(code)
        cur['sectors'] = sectors
        diary._phase(cur['info'],[s['info'] for s in history[-20:]])
        history.append(cur)
        if day < START or len(history)<3 or any(not x['info']['final'] for x in history[-3:]):
            continue
        for (group,code), labels in sorted(classify(cur,history[-2],history[-3]).items()):
            title=cur['stocks'][code][0]
            if not code.startswith(('000','001','002','003','300','301','600','601','603','605','688')):
                continue
            if 'ST' in title.upper() or '退' in title:
                continue
            # A claimed streak without the prior close is not confirmed.
            h=cur['levels'][code]
            if h != prev.get(code,0)+1:
                continue
            candidates.append(dict(group=group, source=source, day=day, code=code, name=title,
                                   height=h, tags=sorted(labels), phase=cur['info']['phase'],
                                   received=cur['received']))
    return candidates


def get_inputs(root, end):
    with database(root/'legacy/market_cache.db') as db:
        days = [d for d, in db.execute("""SELECT trade_date FROM stock_trade_calendar
            WHERE is_open=1 AND trade_date BETWEEN '2023-11-01' AND ? ORDER BY trade_date""",(end,))]
    current = [d for d in days if d>=RECENT_START]
    new, ranks = read_new(current,end,root)
    out = signals([d for d in days if d<=OLD_END],read_old(root/'legacy'),'archive')
    out += signals(current,new,'diary')
    return days, out, ranks


def minute_rows(archive, day, codes):
    try:
        return read_bars(archive,day,codes,False)
    except (zipfile.BadZipFile, zlib.error, UnicodeError, EOFError, FileNotFoundError):
        print(day, '日包不可读，改核年包',flush=True)
        return read_bars(archive,day,codes,True)


def read_bars(archive, day, codes, yearly):
    d = day.replace('-','')
    root = archive/'stock/A股分钟数据'
    paths = [root/'沪深股票/每日更新/1分钟', root/'A股_分时数据_沪深/1分钟_按月归档']
    for parent in paths:
        path = parent/day[:7]/(d+'_1min.zip')
        if path.exists():
            break
    if yearly:
        path=root/'沪深股票/1分钟_按年汇总'/(day[:4]+'_1min.zip')
    result = {}
    with zipfile.ZipFile(path) as z:
        for code in sorted(codes):
            member = ('sh' if code.startswith('6') else 'sz')+code+(('_'+day[:4]) if yearly else '')+'.csv'
            if member not in z.NameToInfo:
                continue
            bars = {}
            try:
                text=z.read(member).decode('utf-8-sig')
            except (zipfile.BadZipFile, zlib.error, UnicodeError, EOFError):
                if yearly:
                    print(day,code,'年包缺口')
                    continue
                raise
            lines=text.splitlines()
            if yearly:
                lines=[lines[0]]+[s for s in lines[1:] if s.startswith((day,day.replace('-','/')))]
            rows=csv.DictReader(lines)
            for row in rows:
                stamp, time = row['时间'].split()
                if time[:5] not in ('09:30','09:31','09:32','14:57','15:00'):
                    continue
                if (stamp.replace('/','-')!=day or row['代码'].lower()!=member[:8] or time[:5] in bars):
                    bars={}
                    break
                try:
                    bars[time[:5]]=[float(row[k]) for k in ('开盘价','收盘价','最高价','最低价','成交量','成交额')]
                except (TypeError,ValueError):
                    continue
            result[code] = bars
    return result


def limits(archive, day, codes):
    d=day.replace('-','')
    root=archive/'base/A股交易基础数据'
    p=root/'涨跌停价格_每日更新'/day[:7]/f'每日涨跌停价格_{d}.csv'
    s=root/'停复牌_每日更新'/day[:7]/f'每日停复牌_{d}.csv'
    if not p.exists() or not s.exists():
        return {}
    blocked=set()
    with s.open(encoding='utf-8-sig') as stream:
        for code, stamp, interval, kind, *_ in list(csv.reader(stream))[1:]:
            if stamp==d and kind=='停牌' and not interval.strip():
                blocked.add(code[:6])
    allowed=codes-blocked
    result = {code: {'halt':True} for code in codes&blocked}
    with p.open(encoding='utf-8-sig') as stream:
        for row in csv.reader(stream):
            if len(row)<5 or row[1]!=d or row[0][:6] not in allowed:
                continue
            try:
                pc,up,down=map(float,row[2:5])
            except ValueError:
                continue
            result[row[0][:6]]=dict(pc=pc,up=up,down=down)
    return result



def complete_bands(archive,prices):
    """Some daily exports omit the reference field. Compare against the by-symbol
    archive first. Only recover a missing reference when the two actual limits
    and the raw close minus absolute change agree, never from tomorrow's return.
    """
    needs=defaultdict(set)
    for day,batch in prices.items():
        for code,row in batch.items():
            if not row.get('halt') and not row.get('pc'):
                needs[code].add(day)
    checked=Counter()
    with zipfile.ZipFile(archive/'base/A股交易基础数据/每日涨跌停价格.zip') as z:
        for code, dates in sorted(needs.items()):
            label=code+('.SH' if code.startswith('6') else '.SZ')
            if label+'.csv' not in z.NameToInfo:
                continue
            targets={d.replace('-',''):d for d in dates}
            fallback={}
            for item in csv.reader(z.read(label+'.csv').decode('utf-8-sig').splitlines()):
                if len(item)<5 or item[0]!=label or item[1] not in targets:
                    continue
                d=targets[item[1]]
                try:
                    up,down=map(float,item[3:5])
                    pc=float(item[2] or 0)
                except ValueError:
                    continue
                if pc>0:
                    prices[d][code].update(pc=pc,up=up,down=down,band_source='symbol')
                    checked['symbol']+=1
                elif up>down>0:
                    fallback[d]=(up,down)
            if fallback:
                path=archive/'stock/A股数据'/code/(code+'_daily.csv')
                if not path.exists():
                    continue
                with path.open(encoding='utf-8-sig') as stream:
                    for item in csv.reader(stream):
                        if len(item)<11 or item[0] not in fallback or item[1]!=code:
                            continue
                        up,down=fallback[item[0]]
                        try:
                            pc=round(float(item[3])-float(item[10]),2)
                        except ValueError:
                            continue
                        if abs(pc-(up+down)/2)<=.0051:
                            prices[item[0]][code].update(pc=pc,up=up,down=down,band_source='implied')
                            checked['implied']+=1
    print('band verification',checked)

def collect(archive, days, candidates, ranks, cache):
    wanted = defaultdict(set)
    for r in candidates:
        ix=days.index(r['day'])
        for day in days[ix:ix+15]:
            wanted[day].add(r['code'])
    prices={}
    for i,(day,codes) in enumerate(sorted(wanted.items())):
        # This cache is private to the study. No writes to the application warehouse.
        part=cache/(day+'.json')
        if part.exists():
            prices[day]=json.loads(part.read_text())
            if codes<=prices[day].keys():
                continue
        bands=limits(archive,day,codes)
        minutes=minute_rows(archive,day,codes)
        prices[day]={c:{**bands.get(c,{}),'bars':minutes.get(c,{})} for c in sorted(codes)}
        tmp=part.with_suffix('.tmp')
        tmp.write_text(json.dumps(prices[day],allow_nan=False))
        tmp.replace(part)
        if i%50==0:
            print(i,day,len(codes),len(minutes),len(bands),flush=True)
    # Cross-check with OHLC from unadjusted security files. Missing data never becomes a fill.
    code_days=defaultdict(set)
    for day,codes in wanted.items():
        for code in codes:
            code_days[code].add(day)
    for code,dates in sorted(code_days.items()):
        p=archive/'stock/A股数据'/code/(code+'_daily.csv')
        if not p.is_file():
            continue
        with p.open(encoding='utf-8-sig') as f:
            for row in csv.reader(f):
                if len(row)<8 or row[0] not in dates or row[1]!=code:
                    continue
                try:
                    prices[row[0]][code]['raw']=list(map(float,row[2:8]))
                except ValueError:
                    continue
    for (d,code),rank in ranks.items():
        if code in prices.get(d,{}):
            prices[d][code]['rank']=rank
    complete_bands(archive,prices)
    return prices


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--end',required=True,type=lambda d:datetime.strptime(d,'%Y-%m-%d').date().isoformat())
    parser.add_argument('--out',required=True,type=Path)
    parser.add_argument('--archive',type=Path,default=Path('/srv/guanmai/market'))
    parser.add_argument('--warehouse',type=Path,default=Path.home()/'.local/share/guanmai/warehouse')
    args=parser.parse_args()
    args.out.mkdir(parents=True,exist_ok=True)
    days, candidates, ranks = get_inputs(args.warehouse,args.end)
    print(len(candidates),Counter((r['source'],r['group']) for r in candidates),flush=True)
    cache=args.out/'prices'
    cache.mkdir(exist_ok=True)
    (args.out/'input.json').write_text(json.dumps(dict(days=days,candidates=candidates),ensure_ascii=False))
    prices=collect(args.archive,days,candidates,ranks,cache)
    (args.out/'prices.json').write_text(json.dumps(prices,allow_nan=False))
    print('days',len(prices),'stock days',sum(len(row) for row in prices.values()))
