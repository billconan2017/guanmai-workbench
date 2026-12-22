"""Offline, retrospective mentions. Only a verified version can cross a cutoff."""
from collections import defaultdict
from contextlib import closing
from datetime import date, datetime, time, timedelta
import hashlib
import json
from pathlib import Path
import re
import sqlite3

from app.services.blogger_review import ROOT, SH

DB = ROOT / 'articles.sqlite3'
AGE = timedelta(hours=72)
LINK = re.compile(r'https://www\.(?:tgb|taoguba)\.cn/a/([A-Za-z0-9]+)/?')
THEMES = (
    '半导体', '芯片', '算力', '人工智能', '机器人', '量子科技', '华为链', '商业航天',
    '光伏', '新能源', '电力', '医药', '银行', '有色', '黄金', '军工', '低空经济',
    '竞价', '首板', '连板', '炸板', '修复', '分歧', '冰点', '退潮', '高潮', '高低切',
)
NOISE = re.compile(
    r'免责声明|不构成.{0,8}建议|不建议.{0,8}(?:贷款|杠杆|新人)|'
    r'攒票|投票|拉票|年度评选|参与竞猜|猜中题材|订阅任意题材|分享活动|分享题材|'
    r'积分购买评选|只在淘股吧发文|如果你觉得这篇|评论区环境|https?://|^[@＠]'
)


def _clock(stamp):
    if isinstance(stamp, str):
        try:
            parsed = datetime.fromisoformat(stamp)
            if parsed.tzinfo is not None:
                return parsed.astimezone(SH)
        except (OverflowError, ValueError):
            pass
    return None


def _board(stocks, day):
    # Day membership is a review overlay, not a universe known before the open.
    names = defaultdict(set)
    for row in stocks:
        if not isinstance(row, dict) or row.get('day', day) != day:
            continue
        code, name = row.get('code'), row.get('name')
        if (isinstance(code,str) and re.fullmatch('[0-9]{6}',code)
                and isinstance(name,str) and len(name.strip())>=2 and not name.strip().isdigit()):
            names[name.strip()].add(code)
    return {name:next(iter(codes)) for name,codes in names.items() if len(codes)==1}


def _entry(row, board, url, published, observed):
    title, body = row['title'], row['body']
    if not isinstance(title, str) or not isinstance(body,str) or not body.strip():
        return None
    try:
        images = json.loads(row['images'])
        if not isinstance(images,list):
            return None
        # Exact encoding in scripts/collect_blogger.py::save_public. Do not
        # normalize the raw publication timestamp before computing the digest.
        raw = json.dumps([title,body,row['published_at'],images],ensure_ascii=False).encode()
        digest = hashlib.sha256(raw).hexdigest()
    except (ValueError,TypeError,RecursionError):
        return None
    if digest != row['content_hash']:
        return None
    text = '\n'.join(re.sub(r'[@＠][\w.-]+','',line) for line in body.splitlines()
                     if not NOISE.search(line.strip()))
    matches = [dict(code=code,name=name,mentions=text.count(name))
               for name, code in board.items() if name in text]
    return dict(url=url, title=title, published_at=published.isoformat(), observed_at=observed.isoformat(),
                short=len(body.strip())<=200, themes=[t for t in THEMES if t in text],
                stocks=sorted(matches, key=lambda s:(-s['mentions'],s['code'])))


def _fill(result, board):
    windows = result['windows']
    cutoffs = [datetime.fromisoformat(w['cutoff']) for w in windows]
    visible = [{} for _ in windows]
    with closing(sqlite3.connect(DB.as_uri()+'?mode=ro', uri=True, timeout=.12)) as db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA query_only=ON')
        # Keep the final comparison at full timestamp precision, including
        # microseconds. Never join articles, which only holds today's revision.
        for row in db.execute("""SELECT url,content_hash,title,body,published_at,observed_at,images
                                  FROM article_versions
                                  WHERE julianday(published_at) BETWEEN julianday(?) AND julianday(?)""",
                              ((min(cutoffs)-AGE).isoformat(),max(cutoffs).isoformat())):
            m = LINK.fullmatch(row['url']) if isinstance(row['url'],str) else None
            pub, obs = _clock(row['published_at']),_clock(row['observed_at'])
            if not m or not pub or not obs or pub>obs:
                continue
            url = 'https://www.tgb.cn/a/' + m[1]
            for cutoff, group in zip(cutoffs, visible):
                if obs>cutoff or cutoff-pub>AGE:
                    continue
                # If the most recent eligible version is corrupt or two
                # revisions tie, never silently substitute an older article.
                old = group.get(url)
                if old is None or obs>old[0]:
                    group[url]=(obs,_entry(row,board,url,pub,obs))
                elif obs==old[0]:
                    group[url]=(obs,None)
    invalid = False
    for window, group in zip(windows,visible):
        items = [item for _,item in group.values() if item is not None]
        invalid |= len(items)!=len(group)
        window['items']=sorted(items,key=lambda r:(r['published_at'],r['observed_at']),reverse=True)
    if invalid:
        result['reason']='部分版本摘要或收件顺序未核实，已略过'
    elif not any(w['items'] for w in windows):
        result['reason']='各时点向前 72 小时内均无可核验版本'


def notes(day: str, stocks: list, now=None):
    """Expose only public links, dates, and neutral mentions. Never contact a host."""
    at = now or datetime.now(SH)
    at = at.astimezone(SH) if at.tzinfo else at.replace(tzinfo=SH)
    selected = date.fromisoformat(day)
    times = [('pre','早盘前',time(9,15)),('close','收盘时',time(15)),('latest','最新收件',time.max)]
    windows = [dict(key=k,label=label,cutoff=min(datetime.combine(selected,t,SH),at).isoformat(),
                    items=[]) for k,label,t in times]
    result = dict(at=windows[-1]['cutoff'], windows=windows, reason=None)
    if selected>at.date():
        result['reason']='所选日期尚未到达'
        return result
    try:
        _fill(result,_board(stocks,day))
    except (sqlite3.Error, OSError, ValueError, OverflowError, TypeError):
        result['reason']='本地文章版本库暂不可读'
    return result
