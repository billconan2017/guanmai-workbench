"""Read-only blogger evidence. Keyword mentions are not sentiment or verified news."""
import json,sqlite3
from contextlib import closing
from pathlib import Path
from datetime import datetime,time
from zoneinfo import ZoneInfo
SH=ZoneInfo('Asia/Shanghai')
ROOT=Path.home()/'.local/share/guanmai/bloggers'
GROUPS={'市场与情绪':['情绪','量能','缩量','放量','退潮','分歧','轮动'], '资金与机构':['资金','机构','基金','外资','北向','持仓'], '国内外事件':['政策','降息','加息','美联储','关税','地缘','会议'], '操作与风险':['仓位','空仓','低吸','追高','止盈','止损','风险']}
THEMES=['半导体','芯片','算力','人工智能','机器人','商业航天','医药','地产','银行','证券','新能源','消费','军工','有色','黄金']

def stamp(value):
    try:
        d=datetime.fromisoformat(value)
        return d.replace(tzinfo=SH) if d.tzinfo is None else d.astimezone(SH)
    except (ValueError,TypeError): return None

def describe(r,cutoff,versioned=False):
    pub=stamp(r['published_at']);observed=stamp(r['observed_at'] if versioned else r['captured_at'])
    text=r['body'];age=(cutoff-pub).total_seconds()/3600 if pub else None
    usable=bool(versioned and pub and observed and pub<=cutoff and observed<=cutoff and 0<=age<=72)
    return dict(url=r['url'],title=r['title'],published_at=r['published_at'],observed_at=observed.isoformat() if observed else None,age_hours=round(age,1) if age is not None else None,eligible_as_evidence=usable,state='可核验的近期观点' if usable else '超过72小时，仅背景参考' if versioned and pub and observed and observed<=cutoff and age>72 else '当时可得版本未核验，仅存档',mentions={k:[w for w in words if w in text] for k,words in GROUPS.items()},themes=[w for w in THEMES if w in text],image_count=len(json.loads(r['images'] or '[]')))

def report(day,root=ROOT,now=None):
    now=now or datetime.now(SH);cutoff=min(datetime.combine(day,time.max,SH),now)
    result=dict(day=day.isoformat(),cutoff=cutoff.isoformat(),articles=[],collector={},available_count=0,notes=['关键词只表示正文提及，不代表看好、利空、实际基金持仓或已核实新闻。','文章涉及资金、基金或海外事件时，须再核对行情与原始公告；基金披露期和披露日期不能当成实时流向。','仅使用发布时间与本地版本首次观察时间均不晚于截止时刻的版本；超过72小时只作背景，不影响评分。','图片仅存链接，尚未OCR；当前仅配置jl韭菜抄家，非全站。观点不直接产生交易指令。'])
    status=root/'status.json'
    if status.exists():
        try: result['collector']=json.loads(status.read_text())
        except (ValueError,OSError): pass
    db=root/'articles.sqlite3'
    if not db.exists():return result
    with closing(sqlite3.connect(f'file:{db}?mode=ro',uri=True)) as c:
        c.row_factory=sqlite3.Row
        tables={x[0] for x in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        versions={}
        if 'article_versions' in tables:
            for r in c.execute('SELECT * FROM article_versions ORDER BY observed_at'):
                pub=stamp(r['published_at']);obs=stamp(r['observed_at'])
                if pub and obs and pub<=cutoff and obs<=cutoff: versions[r['url']]=dict(r)
        latest=[dict(r) for r in c.execute('SELECT * FROM articles WHERE published_at IS NOT NULL ORDER BY published_at DESC LIMIT 60')]
        candidates=[]
        for r in latest:
            pub=stamp(r['published_at'])
            if not pub or pub>cutoff:continue
            v=versions.get(r['url']);candidates.append(describe(v or r,cutoff,bool(v)))
        candidates.sort(key=lambda r:r['published_at'],reverse=True)
        result['articles']=candidates[:8];result['available_count']=sum(a['eligible_as_evidence'] for a in candidates)
        result['total']=c.execute('SELECT count(*) FROM articles').fetchone()[0]
    return result
