"""Provider contract and Liangmai adapter. Callers never depend on vendor field names."""
from datetime import datetime, time

from app.liangmai.client import liangmai
from app.liangmai.parsing import records
from app.services import daily_warehouse, five_day_chart
from app.services.data_evidence import SH
from app.services.hour_chart import kline_market
from app.services.market_session import stored_calendar
from .models import BarBatch, MarketDataProvider, check_code, check_day
from .liangmai_mapping import normalize_liangmai_session, normalize_liangmai_daily


class LiangmaiProvider:
    async def get_intraday(self, code: str, date: str) -> BarBatch:
        check_code(code)
        check_day(date)
        result = await five_day_chart.load_chart(code, date, count=1, background=True)
        return normalize_liangmai_session(code, date, result, now=datetime.now(SH))

    async def get_daily(self, code: str, start: str, end: str) -> BarBatch:
        check_code(code)
        check_day(start)
        check_day(end)
        now = datetime.now(SH)
        if start>end or end>now.date().isoformat():
            raise ValueError('日线起止日期无效')
        api, full_code = kline_market(code)
        response = await liangmai.call(api, dict(full_code=full_code, interval='d', cq='n',
                                    st=start.replace('-',''), et=end.replace('-',''), lt=10000), ttl=300)
        if not response.get('ok'):
            raise RuntimeError('量脉日线暂不可用')
        sessions = sorted(set(await stored_calendar()))
        completed = [d for d in sessions if start<=d<=end and
                     (d<now.date().isoformat() or now.time()>=time(15))]
        checked = daily_warehouse.inspect(records(response.get('data')), completed, start, end)
        return normalize_liangmai_daily(code, start, end, checked, completed, now=now, source=api)
