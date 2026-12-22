import importlib.util
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
spec=importlib.util.spec_from_file_location('repair',Path(__file__).resolve().parents[2]/'scripts/repair_data_gaps.py')
repair=importlib.util.module_from_spec(spec);spec.loader.exec_module(repair)

def test_minute_repair_excludes_unfinished_bars_and_lunch():
 now=datetime(2026,9,22,11,17,tzinfo=ZoneInfo('Asia/Shanghai'))
 slots=repair.minute_slots('2026-09-22',now)
 assert slots[-1]=='11:15' and len(slots)==21
 assert len(repair.minute_slots('2026-09-21',now))==48
 assert '12:00' not in repair.minute_slots('2026-09-21',now)

def test_daily_ready_does_not_hide_minute_holes():
 now=datetime(2026,9,22,9,41,tzinfo=ZoneInfo('Asia/Shanghai'))
 gaps=repair.gaps('2026-09-22',{'coverage':{'status':'ready'}},{'items':[{'time':'09:35'}]},now)
 assert gaps==[{'stage':'intraday','missing_count':1,'reason':'已完成5分钟K线缺失','missing_times':['09:40']}]
