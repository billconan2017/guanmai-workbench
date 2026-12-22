from app.services.market_confirm_research import check,prior_market
from pathlib import Path
import importlib.util
p=Path(__file__).resolve().parents[2]/'scripts/build_daily_market_breadth.py'
spec=importlib.util.spec_from_file_location('breadth',p);m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)

def test_breadth_gate_missing_and_weak_are_distinct():
 assert check(None)['state']=='unknown'
 a={'sample':4000,'advance_pct':45,'drop5_pct':4.99}
 assert check(a)['state']=='confirmed'
 assert check({**a,'drop5_pct':5})['state']=='rejected'
 assert check({**a,'advance_pct':44})['state']=='rejected'
 assert check({**a,'sample':2999})['state']=='unknown'

def test_previous_session_never_uses_buy_day_or_future():
 cal=['2025-01-03','2025-01-06','2025-01-07'];a={'sample':4000}
 assert prior_market(cal[1],cal,{cal[0]:a,cal[1]:{'sample':1},cal[2]:{'sample':9999}})==a
 assert prior_market(cal[1],cal,{cal[1]:a}) is None

def test_archive_invalid_quotes_and_zero_volume_do_not_count():
 a={'开盘':'10','最高':'11','最低':'9','收盘':'10.5','涨跌额':'.5','成交量':'100'}
 assert abs(m.valid(a)-5)<1e-8
 assert m.valid({**a,'成交量':'0'}) is None
 assert m.valid({**a,'收盘':'nan'}) is None
 assert m.valid({**a,'最高':'9.5'}) is None
