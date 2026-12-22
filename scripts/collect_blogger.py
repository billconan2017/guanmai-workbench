"""Private, resumable public article archive. No login or notifications.
Import only legacy Markdown with explicit original-link metadata, never reports.
"""
import hashlib
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from datetime import datetime
from urllib.parse import urljoin
import httpx
from bs4 import BeautifulSoup

HOME = 'https://www.tgb.cn/blog/7737030'
ROOT = Path.home() / '.local/share/guanmai/bloggers'
LINK = re.compile(r'https://www\.(?:tgb|taoguba)\.cn/a/([A-Za-z0-9]+)')

def now():
    return datetime.now().astimezone().isoformat()

def canonical(value):
    m = LINK.fullmatch(value.rstrip('/'))
    return 'https://www.tgb.cn/a/' + m[1] if m else None

def parse_article(html):
    soup = BeautifulSoup(html, 'html.parser')
    meta = soup.select_one('.article-data')
    body = soup.select_one('.article-text.p_coten')
    if not meta or not meta.select_one('a[data-user-id="7737030"]') or not body:
        raise ValueError('正文或作者核验失败（可能需要登录）')
    match = re.search(r'20\d{2}-\d{2}-\d{2}\s+\d{2}:\d{2}', meta.get_text(' ', strip=True))
    images = [i.get('data-original') or i.get('src') for i in body.select('img')]
    for hidden in body.select('script,style,[style*="display:none"],[style*="display: none"]'):
        hidden.decompose()
    text = body.get_text('\n', strip=True)
    if len(text) < 100:
        raise ValueError('公开正文过短，保留旧存档')
    title = soup.title.get_text().split('_jl韭菜抄家')[0] if soup.title else ''
    return title, text, match[0] + ':00+08:00' if match else None, images

def connect(root):
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    c = sqlite3.connect(root / 'articles.sqlite3')
    c.execute('CREATE TABLE IF NOT EXISTS articles (url TEXT PRIMARY KEY,title TEXT,body TEXT,published_at TEXT,captured_at TEXT,origin TEXT,images TEXT,last_error TEXT)')
    c.execute('CREATE TABLE IF NOT EXISTS article_versions (url TEXT,content_hash TEXT,title TEXT,body TEXT,published_at TEXT,observed_at TEXT,images TEXT, PRIMARY KEY(url,content_hash))')
    c.commit()
    return c

def save_public(c,url,title,body,pub,images):
    observed=now()
    digest=hashlib.sha256(json.dumps([title,body,pub,images],ensure_ascii=False).encode()).hexdigest()
    c.execute('INSERT OR IGNORE INTO article_versions VALUES (?,?,?,?,?,?,?)',(url,digest,title,body,pub,observed,json.dumps(images)))
    c.execute('INSERT OR REPLACE INTO articles VALUES (?,?,?,?,?,?,?,?)',(url,title,body,pub,observed,'public',json.dumps(images),None))

def import_legacy(c, roots):
    examined = accepted = 0
    for root in roots:
        for path in Path(root).rglob('*.md'):
            examined += 1
            if path.stat().st_size > 2_000_000:
                continue
            text = path.read_text(errors='replace')
            m = re.search(r'\*\*原文链接\*\*[:：]\s*(https://[^\s]+)', text[:2000])
            url = canonical(m[1]) if m else None
            if not url or '\n---\n' not in text:
                continue
            body = text.split('\n---\n', 1)[1].strip()
            if len(body) < 100:
                continue
            old = c.execute('SELECT length(body),origin FROM articles WHERE url=?',(url,)).fetchone()
            if old and (old[1] == 'public' or old[0] >= len(body)):
                continue
            title = text.splitlines()[0].lstrip('# ')
            c.execute('INSERT OR REPLACE INTO articles VALUES (?,?,?,?,?,?,?,?)',
                      (url,title,body,None,now(),str(path),'[]',None))
            accepted += 1
    c.commit()
    return examined, accepted

def save_status(c, root, report):
    report['count'] = c.execute('SELECT count(*) FROM articles').fetchone()[0]
    report['verified_time_count'] = c.execute('SELECT count(*) FROM articles WHERE published_at IS NOT NULL').fetchone()[0]
    report['articles'] = [dict(zip(['url','title','published_at','captured_at'],r)) for r in c.execute('SELECT url,title,published_at,captured_at FROM articles ORDER BY published_at DESC LIMIT 10')]
    target = root / 'status.json'; tmp = target.with_suffix('.tmp')
    tmp.write_text(json.dumps(report,ensure_ascii=False,indent=2)); tmp.replace(target)

def run(args):
    os.umask(0o077)
    root = ROOT
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (root / 'collector.lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        c = connect(root)
        examined, imported = import_legacy(c,args.import_root)
        report = {'checked_at':now(),'examined_files':examined,'import_updates':imported,'fetched':0,'errors':0,'failed_urls':[],'scope':'仅已配置博主 jl韭菜抄家；公开正文及本地原文存档，非全站。图片仅记录链接，未OCR。','history_complete':False}
        with httpx.Client(timeout=25,headers={'User-Agent':'Mozilla/5.0'},follow_redirects=True) as client:
            response = client.get(HOME); response.raise_for_status()
            soup = BeautifulSoup(response.text,'html.parser')
            urls = list(dict.fromkeys(filter(None,(canonical(urljoin(HOME,a.get('href',''))) for a in soup.select('.allblog_article .tittle_data a')))))
            if not urls: raise RuntimeError('首页无文章，不能当作采集成功')
            report['homepage_count'] = len(urls)
            time.sleep(2)
            more = client.get('https://www.tgb.cn/user/blog/moreTopic?userID=7737030')
            more_soup = BeautifulSoup(more.text,'html.parser')
            report['history_index_status'] = '需要登录，未遍历全历史' if more_soup.title and '登录' in more_soup.title.get_text() else '尚未核验历史分页'
            if args.refresh_history:
                urls += [r[0] for r in c.execute("SELECT url FROM articles WHERE origin!='public' ORDER BY url") if r[0] not in urls]
            report["queued"] = min(len(urls),args.limit)
            report["running"] = True
            save_status(c,root,report)
            for url in urls[:args.limit]:
                time.sleep(2)
                try:
                    r = client.get(url); r.raise_for_status()
                    title,body,pub,images = parse_article(r.text)
                    save_public(c,url,title,body,pub,images)
                    report['fetched'] += 1
                except (httpx.HTTPError, ValueError) as e:
                    c.execute('UPDATE articles SET last_error=? WHERE url=?',(type(e).__name__,url))
                    report['errors'] += 1
                    report['failed_urls'].append({'url':url,'error':type(e).__name__})
                c.commit()
                report["checked_at"] = now()
                save_status(c,root,report)
        report["running"] = False
        save_status(c,root,report)
        print(json.dumps({k:v for k,v in report.items() if k!='articles'},ensure_ascii=False))

if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--import-root',action='append',default=[])
    p.add_argument('--refresh-history',action='store_true')
    p.add_argument('--limit',type=int,default=30)
    try:
        run(p.parse_args())
    except BlockingIOError:
        raise SystemExit('已有采集任务运行，本次跳过')
    except Exception as exc:
        os.umask(0o077)
        c = connect(ROOT)
        report = {'checked_at':now(),'running':False,'history_complete':False,
                  'errors':1,'fetched':0,'history_index_status':'本次采集失败：'+type(exc).__name__}
        save_status(c,ROOT,report)
        raise SystemExit('采集失败：'+type(exc).__name__)
