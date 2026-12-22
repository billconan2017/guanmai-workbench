"""Offline article versions only. No production archives or public requests."""
from contextlib import closing
from datetime import datetime
import hashlib
import json
import sqlite3

import pytest

from app.services import diary_notes as dn

DAY = '2026-12-11'
URL = 'https://www.tgb.cn/a/Abc123'
STOCK = dict(day=DAY,code='000123',name='样本电力')
NOW = datetime.fromisoformat('2026-12-13T12:00:00+08:00')


@pytest.fixture
def db(monkeypatch,tmp_path):
    path=tmp_path/'纸面 股票.sqlite3'
    monkeypatch.setattr(dn,'DB',path)
    with closing(sqlite3.connect(path)) as c:
        c.execute('CREATE TABLE article_versions(url,content_hash,title,body,published_at,observed_at,images)')
        c.execute('CREATE TABLE articles(url,title,body,published_at,captured_at)')
        c.execute('INSERT INTO articles VALUES (?,?,?,?,?)',
                  (URL,'未留版本','样本电力',DAY+'T08:00:00+08:00',DAY+'T08:30:00+08:00'))
        c.commit()
        yield c


def save(db, body, *, url=URL, title='复盘测试', published=DAY+' 09:00:00+08:00',
         observed=DAY+'T09:15:00+08:00', tampered=False):
    digest=hashlib.sha256(json.dumps([title,body,published,[]],ensure_ascii=False).encode()).hexdigest()
    db.execute('INSERT INTO article_versions VALUES (?,?,?,?,?,?,?)',
               (url,digest,title,body+'被篡改' if tampered else body,published,observed,'[]'))
    db.commit()


def read(stocks=None,now=NOW):
    return dn.notes(DAY,stocks if stocks is not None else [STOCK],now)


def articles(result):
    return [w['items'] for w in result['windows']]


def test_no_unversioned_fallback_or_writes(db):
    before=dn.DB.read_bytes()
    result=read()
    assert not any(articles(result)) and result['reason']
    assert dn.DB.read_bytes()==before


def test_exact_cutoffs_latest_eligible_revision_and_version_appearance(db):
    save(db,'样本电力，竞价')
    save(db,'机器人，分歧',observed=DAY+'T09:15:00.000001+08:00')
    save(db,'商业航天',observed=DAY+'T15:00:00.000001+08:00')
    save(db,'电力',observed='2026-12-12T00:00:00+08:00')
    result=read()
    assert result['reason'] is None
    assert [r['key'] for r in result['windows']]==['pre','close','latest']
    p,c,l=articles(result)
    assert len(p)==len(c)==len(l)==1
    assert p[0]['themes']==['电力','竞价']
    assert c[0]['themes']==['机器人','分歧']
    assert l[0]['themes']==['商业航天']
    assert p[0]['short'] and p[0]['url']==URL
    assert p[0]['stocks']==[dict(code=STOCK['code'],name=STOCK['name'],mentions=1)]
    assert not c[0]['stocks'] and 'body' not in p[0]


def test_preclose_queries_do_not_expose_later_versions_or_titles(db):
    save(db,'机器人',title='晚间才收到',observed=DAY+'T23:00:05.848495+08:00',
         published=DAY+' 19:22:00+08:00')
    for hm in ('09:16:00','15:00:00','17:50:00','23:00:05.848494'):
        result=read(now=datetime.fromisoformat(DAY+'T'+hm+'+08:00'))
        assert not any(articles(result))
        assert '晚间才收到' not in str(result)
    p,c,l=articles(read(now=datetime.fromisoformat(DAY+'T23:55:00+08:00')))
    assert not p and not c and l[0]['title']=='晚间才收到'


def test_publication_age_not_capture_age_and_timezone(db):
    save(db,'竞价',published='2026-12-08T01:15:00Z',observed='2026-12-11T01:14:59Z')
    p,c,l=articles(read())
    assert len(p)==1 and not c and not l
    assert p[0]['published_at']=='2026-12-08T09:15:00+08:00'
    assert p[0]['observed_at']=='2026-12-11T09:14:59+08:00'


def test_corrupt_latest_version_not_replaced_by_earlier_revision(db):
    save(db,'首板')
    save(db,'后续',observed=DAY+'T10:00:00+08:00',tampered=True)
    result=read()
    p,c,l=articles(result)
    assert p and not c and not l
    assert result['reason']


def test_ambiguous_receipts_and_unsafe_urls_are_excluded(db):
    save(db,'行业板块')
    save(db,'直播新版本',url='https://www.taoguba.cn/a/Abc123')
    save(db,'恶意链接',url=URL+'?redirect=1')
    save(db,'过早观察',url=URL+'z',observed=DAY+'T08:00:00+08:00')
    save(db,'超前发布',url=URL+'y',published=DAY+'T10:00:00+08:00')
    save(db,'时区未知',url=URL+'n',observed=DAY+'T09:11:00')
    assert not any(articles(read()))


def test_activity_lines_and_ambiguous_names_filtered(db):
    names=[STOCK,STOCK,dict(code='300001',name='重复名'),dict(code='300002',name='重复名'),
           dict(code='600003',name='样本工业',day='2026-12-10'),dict(code='600004',name='600004')]
    save(db,'投票：样本电力，量子科技\n@样本电力\n样本工业、重复名、600004\n'
            '样本电力风险，样本电力调整，机器人\n'+'测试'*110)
    p=articles(read(names))[0][0]
    assert not p['short']
    assert p['themes']==['机器人','电力']
    assert p['stocks']==[dict(code='000123',name='样本电力',mentions=2)]


@pytest.mark.parametrize('state',['no_db','no_table','malformed'])
def test_missing_archive_returns_stable_empty_windows(monkeypatch,tmp_path,state):
    target=tmp_path/'missing.db'
    if state=='no_table':
        with closing(sqlite3.connect(target)) as c:
            c.execute('CREATE TABLE archive(id)')
    elif state=='malformed':
        target.write_bytes(b'not sqlite')
    monkeypatch.setattr(dn,'DB',target)
    result=read()
    assert len(result['windows'])==3 and not any(articles(result)) and result['reason']
    if state=='no_db':
        assert not target.exists()


def test_each_window_capped_at_now_and_future_days_closed(db):
    save(db,'竞价')
    result=read(now=datetime.fromisoformat(DAY+'T08:00:00+08:00'))
    assert result['at']==DAY+'T08:00:00+08:00'
    assert all(row['cutoff']==result['at'] for row in result['windows'])
    assert not any(articles(result))
    assert not any(articles(dn.notes('2026-12-14',[],NOW)))
