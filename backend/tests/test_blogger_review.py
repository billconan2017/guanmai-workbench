from datetime import datetime
from app.services.blogger_review import describe,SH

def row():return dict(url='https://www.tgb.cn/a/test',title='测试',body='不看好芯片，基金持仓未知，风险较大',published_at='2026-10-09T18:00:00+08:00',observed_at='2026-10-10T08:00:00+08:00',captured_at='2026-10-10T08:00:00+08:00',images='[]')
def test_later_capture_cannot_enter_earlier_backtest():
 assert not describe(row(),datetime(2026,10,9,23,tzinfo=SH),True)['eligible_as_evidence']
 assert describe(row(),datetime(2026,10,10,9,tzinfo=SH),True)['eligible_as_evidence']
def test_mentions_not_bullish_and_old_archive_not_verified():
 r=describe(row(),datetime(2026,10,10,9,tzinfo=SH))
 assert r['themes']==['芯片'] and not r['eligible_as_evidence'] and 'score' not in r
 assert not describe(row(),datetime(2026,10,14,9,tzinfo=SH),True)['eligible_as_evidence']
