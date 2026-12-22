from datetime import datetime
from unittest.mock import AsyncMock
import pytest
from app.services.market_session import session_state
from app.services.data_evidence import SH
from app.services.research import trading_window

CAL=['2026-09-18','2026-09-21','2026-09-24','2026-09-28','2026-09-29','2026-09-30','2026-10-08','2026-10-09','2026-10-12',
      '2026-12-07','2026-12-08','2026-12-09','2026-12-10','2026-12-11','2026-12-14','2026-12-15']

def test_weekend_and_civil_makeup_days_are_closed_even_if_calendar_wrong():
 for d in ['2026-09-19','2026-09-20','2026-10-10']:
  assert session_state(d,CAL+[d])['state']=='closed'
 r=session_state('2026-09-19',CAL)
 assert r['display_date']=='2026-09-18' and r['next_trade_date']=='2026-09-21'

def test_exchange_holiday_and_unknown_calendar_fail_closed():
 for d in ['2026-09-25','2026-10-01','2026-10-07']:
  assert session_state(d,CAL)['state']=='closed'
 assert session_state('2026-10-08',CAL)['is_trade_day']
 assert session_state('2027-01-04',CAL)['state']=='unknown'
 assert session_state('2026-09-21',[])['state']=='unknown'

def test_october_golden_week_rolls_forward_and_resumes_on_08():
 # 10-01~10-07 长假：全部 closed，display 一直停在上个交易日 09-30，next 指向 10-08。
 for d in ['2026-10-01','2026-10-02','2026-10-03','2026-10-04','2026-10-05','2026-10-06','2026-10-07']:
  r=session_state(d,CAL)
  assert r['state']=='closed' and not r['is_trade_day']
  assert r['display_date']=='2026-09-30' and r['next_trade_date']=='2026-10-08'
 # 10-08 恢复交易，10-09 也是交易日，next 跨周末到 10-12。
 r=session_state('2026-10-08',CAL)
 assert r['state']=='open' and r['display_date']=='2026-10-08' and r['next_trade_date']=='2026-10-09'
 r=session_state('2026-10-09',CAL)
 assert r['state']=='open' and r['display_date']=='2026-10-09' and r['next_trade_date']=='2026-10-12'
 # 10-10（周六调休补班）仍休市：display=10-09，next=10-12。
 r=session_state('2026-10-10',CAL)
 assert r['state']=='closed' and r['display_date']=='2026-10-09' and r['next_trade_date']=='2026-10-12'

def test_december_weekend_rolls_back_to_friday_and_resumes_on_monday():
 # 12-12(周六)/12-13(周日)：display=12-11，next=12-14。
 for d in ['2026-12-12','2026-12-13']:
  r=session_state(d,CAL)
  assert r['state']=='closed' and not r['is_trade_day']
  assert r['display_date']=='2026-12-11' and r['next_trade_date']=='2026-12-14'
 # 12-14(周一) 恢复交易，12-11(周五) 为交易日。
 assert session_state('2026-12-14',CAL)['state']=='open'
 assert session_state('2026-12-11',CAL)['is_trade_day']

def test_tplusone_spans_weekend_and_holidays():
 assert trading_window('2026-09-18',CAL)['buy_date']=='2026-09-21'
 r=trading_window('2026-09-24',CAL)
 assert r['buy_date']=='2026-09-28' and r['earliest_sell_date']=='2026-09-29'
 r=trading_window('2026-09-30',CAL)
 assert r['buy_date']=='2026-10-08' and r['earliest_sell_date']=='2026-10-09'

@pytest.mark.asyncio
async def test_manual_weekend_admission_never_calls_provider(monkeypatch):
 from app.services import workbench as wb
 remote=AsyncMock(side_effect=AssertionError('provider must not be called'))
 monkeypatch.setattr(wb.liangmai,'call',remote)
 r=await wb.start_job('2026-09-19','live',[])
 assert not r['ok'] and r['state']=='closed'
 remote.assert_not_called()

@pytest.mark.asyncio
async def test_manual_holiday_admission_uses_calendar(monkeypatch):
 from app.services import market_session as ms,workbench as wb
 monkeypatch.setattr(ms,'stored_calendar',AsyncMock(return_value=CAL))
 for stage in ['pre','review','paper','paper_live','history']:
  r=await wb.start_job('2026-10-01',stage,[])
  assert not r['ok'] and r['state']=='closed'

def test_trade_day_open_always_shows_today_even_before_first_bar():
 # 交易日当天（含集合竞价/开盘前）state=open：chartDay 必须用 today，绝不回退昨日。
 r=session_state('2026-09-21',CAL)
 assert r['state']=='open' and r['is_trade_day'] and r['today']=='2026-09-21'
 assert r['display_date']=='2026-09-21' and r['next_trade_date']=='2026-09-24'

def test_closed_day_defaults_to_last_trade_date_not_civil_yesterday():
 # 长假后首个休市日：display_date 是日历上的最后交易日，不是自然日昨天。
 r=session_state('2026-10-01',CAL)
 assert r['state']=='closed' and r['display_date']=='2026-09-30'
 assert r['next_trade_date']=='2026-10-08' and not r['is_trade_day']
 # 周末同理：周一休市（日历缺口内）回看上周五。
 r=session_state('2026-09-26',CAL)
 assert r['state']=='closed' and r['display_date']=='2026-09-24'

def test_unknown_calendar_never_claims_trade_day_and_fails_closed():
 r=session_state('2026-09-21',[])
 assert r['state']=='unknown' and not r['is_trade_day'] and r['display_date'] is None
