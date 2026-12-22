"""Local page reads cannot synchronously enter a Youzi gateway."""
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from app.youzi import local_panels as lp


DAY = "2026-12-18"
AT = datetime(2026,12,18,16,0,tzinfo=lp.SH)
NEWS = dict(date=DAY,show_time=DAY+" 15:31:00",title="测试",url="https://example.com/article")


@pytest.fixture(autouse=True)
def isolated(monkeypatch,tmp_path):
    monkeypatch.setattr(lp.derive,"DERIVED",tmp_path)
    monkeypatch.setattr(lp,"now",lambda:AT)
    monkeypatch.setattr(lp,"_last_attempt",{})
    monkeypatch.setattr(lp,"_news_queue",lp.OrderedDict())
    monkeypatch.setattr(lp.mkt.youzi,"call",AsyncMock(side_effect=AssertionError("remote")))
    monkeypatch.setattr(lp.mkt,"_read_archive",AsyncMock(return_value=None))


async def test_cold_reads_never_call_network():
    for fn in (lp.market_daily(DAY),lp.sector_fund("industry",DAY),lp.fund_daily(DAY),
               lp.limit_prices(DAY),lp.news(DAY),lp.code_names("个股"),lp.trading_days()):
        out = await fn
        assert out["status"]=="missing" and out["reason"] and out["as_of"] is None
    lp.mkt.youzi.call.assert_not_awaited()


async def test_daily_reuses_local_breadth_not_vendor_total(monkeypatch):
    data=dict(day=DAY,source_date=DAY,fetched_at=AT.isoformat(),
              rows=[dict(code="000001",close=9,high_limit=11,low_limit=9,date=DAY,pct=-10)])
    lp.mkt._read_archive.return_value=data
    monkeypatch.setattr(lp.derive,"read_json",lambda *a:dict(
        day=DAY,up=4,down=7,flat=2,pool_total=13,as_of=AT.isoformat()))
    out=await lp.market_daily(DAY)
    assert out["summary"]["count"]==1 and out["summary"]["down"]==7
    assert out["summary"]["breadth_source"]=="breadth"
    assert out["as_of"]==DAY and out["fetched_at"]==AT.isoformat()
    assert (await lp.limit_prices(DAY))["prices"]["000001"]["low_limit"]==9


async def test_mixed_daily_source_cannot_leak_across_dates():
    lp.mkt._read_archive.return_value=dict(source_date=DAY,rows=[dict(date=DAY),dict(date="2026-12-17")])
    assert (await lp.market_daily(DAY))["status"]=="missing"
    assert (await lp.fund_daily(DAY))["status"]=="missing"
    assert (await lp.sector_fund("concept",DAY))["status"]=="missing"
    assert (await lp.limit_prices(DAY))["prices"]=={}


async def test_recompute_sector_summary_from_row_dates():
    lp.mkt._read_archive.return_value=dict(source_date=DAY,
        rows=[dict(code="881101",date=DAY,net=12,update_time=DAY+" 15:10:20")],
        summary={"net_total":-1})
    result=await lp.sector_fund("industry",DAY)
    assert result["summary"]["net_total"]==12
    assert result["as_of"]==DAY+"T15:10:20+08:00"


async def test_news_uses_actual_date_and_preserves_last_success(monkeypatch):
    fetch=AsyncMock(return_value=dict(ok=True,status="ready",rows=[
        NEWS,{**NEWS,"date":"2026-12-15"},{**NEWS,"show_time":DAY+" 16:01:00"},
        {**NEWS,"url":"javascript:x","show_time":DAY+" 15:25:00"}]))
    monkeypatch.setattr(lp.mkt,"news",fetch)
    assert await lp._collect_one("news",AT,DAY)=="ready"
    assert await lp._collect_one("news",AT,DAY)=="cached"
    assert fetch.await_count==1
    fetch.return_value=dict(ok=True,status="ready",rows=[{**NEWS,"date":"2026-12-15"}])
    assert await lp._collect_one("news",AT+timedelta(minutes=10),DAY)=="unverified"
    out=await lp.news(DAY,1)
    assert out["count"]==1 and out["total"]==2 and out["rows"]==[NEWS]
    assert (await lp.news(DAY,0))["rows"][-1]["url"]==""
    monkeypatch.setattr(lp,"now",lambda:AT+timedelta(minutes=25))
    assert (await lp.news(DAY))["stale"]


async def test_directory_and_calendar_are_persisted_and_day_scoped(monkeypatch):
    monkeypatch.setattr(lp.mkt.youzi,"configured",lambda:True)
    monkeypatch.setattr(lp.mkt,"news",AsyncMock(return_value=dict(ok=True,status="ready",rows=[NEWS])))
    monkeypatch.setattr(lp.mkt,"trading_days",AsyncMock(return_value=dict(
        ok=True,status="ready",days=[DAY,"2026-12-21"])))
    async def names(ty,refresh):
        return dict(ok=True,status="ready",ty=ty,rows=[dict(code="000001",name="A")])
    monkeypatch.setattr(lp.mkt,"code_names",AsyncMock(side_effect=names))
    assert set((await lp.collect(AT)).values())=={"ready"}
    assert set((await lp.collect(AT)).values())=={"cached"}
    assert (await lp.code_names("个股"))["count"]==1
    assert (await lp.trading_days())["last_elapsed"]==DAY
    assert lp.mkt.code_names.await_count==len(lp.mkt.CODE_NAME_TYPES)


async def test_news_request_queue_is_bounded_no_future_or_current_dates():
    for i in range(21):
        await lp.news((AT.date()-timedelta(days=i)).isoformat())
    await lp.news("2026-12-21")
    assert len(lp._news_queue)==16 and DAY not in lp._news_queue
    assert "2026-12-21" not in lp._news_queue
    lp.mkt.youzi.call.assert_not_awaited()


async def test_panel_only_reads_valid_persisted_data():
    p=lp._path("news",DAY)
    p.parent.mkdir(parents=True,exist_ok=True)
    p.write_text("{")
    assert (await lp.news(DAY))["status"]=="missing"
    with pytest.raises(ValueError):
        lp._path("codes_../../../bad")
