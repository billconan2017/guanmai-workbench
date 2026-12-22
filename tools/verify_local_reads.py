"""Exercise twenty normal, read-only chart/panel/screen actions against the serving process."""
import argparse
import json
from datetime import datetime
from pathlib import Path
from time import monotonic
from urllib.parse import urlencode
from urllib.error import HTTPError, URLError
from urllib.request import urlopen
from zoneinfo import ZoneInfo


def verify(base,day):
    def read(path):
        start=monotonic()
        with urlopen(base.rstrip('/')+'/api/workbench/'+path,timeout=12) as response:
            return response.status,json.load(response),round(1000*(monotonic()-start),1)
    before=read('chart-feed-status')[1]
    paths=['chart-period/'+code+'?'+urlencode(dict(period=period,day=day))
           for code in ('000555','600198','002536')
           for period in ('trend','five','day','1h','week')]
    paths.extend(name+'?'+urlencode(dict(day=day)) for name in
                 ('mood-snapshot','auction-review','capital-flow','lhb-daily','screen'))
    actions=[]
    for path in paths:
        start=monotonic()
        try:
            status,body,ms=read(path)
            actions.append(dict(path=path,http=status,status=body.get('status'),ms=ms))
        except (HTTPError,URLError,TimeoutError,ValueError,OSError) as exc:
            actions.append(dict(path=path,http=getattr(exc,'code',None),status='error',
                                error=type(exc).__name__,ms=round((monotonic()-start)*1000,1)))
    after=read('chart-feed-status')[1]
    def delta(key,sub):
        return after[key][sub]-before[key][sub]
    chart_delta=delta('period_cache','upstream_calls')
    gateway_delta=delta('gateway','remoteCalls')
    return dict(checked_at=datetime.now(ZoneInfo('Asia/Shanghai')).isoformat(),day=day,actions=actions,
                counters_before=dict(chart_upstream=before['period_cache']['upstream_calls'],gateway=before['gateway']['remoteCalls']),
                counters_after=dict(chart_upstream=after['period_cache']['upstream_calls'],gateway=after['gateway']['remoteCalls']),
                chart_upstream_delta=chart_delta,gateway_delta_including_background=gateway_delta,
                datasets=after.get('datasets'), passed=(all(a['http']==200 for a in actions)
                and 0<=chart_delta<=2 and 0<=gateway_delta<=2 and bool(after.get('datasets'))))


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base',default='http://127.0.0.1:8899')
    parser.add_argument('--day',required=True)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    result=verify(args.base,args.day)
    args.output.write_text(json.dumps(result,indent=2,ensure_ascii=False))
    print(json.dumps({k:v for k,v in result.items() if k not in ('actions','datasets')},ensure_ascii=False))
    raise SystemExit(0 if result['passed'] else 1)
