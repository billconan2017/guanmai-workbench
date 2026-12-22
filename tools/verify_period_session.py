"""Measure real loopback responses, keeping current-day rows and their elapsed buckets separate."""
import argparse
from collections import Counter
from datetime import datetime
import json
from pathlib import Path
from time import perf_counter
from urllib.parse import urlencode
from urllib.request import urlopen
from zoneinfo import ZoneInfo


def read(path):
    start=perf_counter()
    with urlopen("http://127.0.0.1:8899/api/workbench/"+path,timeout=8) as res:
        data=res.read()
        ms=round(1000*(perf_counter()-start),2)
        return json.loads(data),res.status,ms


def verify(day):
    now=datetime.now(ZoneInfo("Asia/Shanghai"))
    hr=now.hour*60+now.minute
    fullday=day<str(now.date()) or hr>=900
    elapsed=240 if fullday else sum(max(0,min(hr,b)-a) for a,b in ((570,690),(780,900)))
    def counter():
        return read("chart-feed-status")[0]["period_cache"]["upstream_calls"]
    report={"at":now.isoformat(),"day":day,"stock":"600198","completed_continuous_minutes":elapsed,"periods":{}}
    for period,limit in (("5m",150),("1h",50),("4h",50),("day",80)):
        url="chart-period/600198?"+urlencode(dict(period=period,day=day))
        first,status,first_ms=read(url)
        prev=counter()
        data,status2,hot_ms=read(url)
        end=counter()
        allrows=data.get("items",[])
        current=[r for r in allrows if str(r.get("t",""))[:10]==day]
        report["periods"][period]=dict(status=data.get("status"),http=[status,status2],first_observed_ms=first_ms,hot_ms=hot_ms,
            hot_met=hot_ms<=limit,expected_completed={"5m":elapsed//5,"1h":elapsed//60,"4h":elapsed//240,"day":int(fullday)}[period],
            current_rows=len(current),all_rows=len(allrows),last_item=allrows[-1].get("t") if allrows else None,
            current_quality=dict(Counter(r.get("quality","unspecified") for r in current)),sources=dict(Counter(str(r.get("source")) for r in current)),
            missing_source=sum(not r.get("source") for r in allrows),gaps=data.get("gaps"),second_request_period_counter_delta=end-prev,
            first_cache=first.get("cache"),second_cache=data.get("cache"))
    return report


if __name__=="__main__":
    cli=argparse.ArgumentParser()
    cli.add_argument("--day",required=True)
    cli.add_argument("--output",required=True,type=Path)
    a=cli.parse_args()
    result=verify(a.day)
    a.output.write_text(json.dumps(result,ensure_ascii=False,indent=2))
    for p,r in result["periods"].items():
        print(p,r["http"],r["first_observed_ms"],r["hot_ms"],r["current_rows"],r["expected_completed"],r["sources"],r["second_request_period_counter_delta"])
