"""Read-only market context. Pool observations are not execution permissions."""
from collections import Counter
from sqlalchemy import text
from app.database import engine
from app.liangmai.parsing import records, snapshot_records, number, source_date, emotion_for_date
from app.services.data_evidence import SH


def pool(ev, api):
    item=ev.get(api,{})
    if item.get('status') not in ('ready','local'):
        return None  # Empty upstream response is not a confirmed zero.
    out={}
    for row in records(item.get('payload')):
        code=str(row.get('dm') or row.get('code') or '').split('.')[0]
        if len(code)==6 and code.isdigit():out[code]=row
    return out or None


def height(row):
    n=number(row.get('lbc',row.get('Lbc')))
    return int(n) if n is not None and n>=1 and n==int(n) else None


def summarize(ev, previous, day, previous_day=None):
    up=pool(ev,'stockpool_limit_up');broken=pool(ev,'stockpool_broken_board');down=pool(ev,'stockpool_limit_down')
    prev=pool(previous,'stockpool_limit_up')
    quotes={}
    identities=pool(ev,'basic_stock_list')
    snap=ev.get('market_snapshot_all',{})
    # v9 I段：家数唯一权威口径 breadth.py（过滤链与原实现逐项等价，平盘单列）。
    from app.services import breadth as breadth_svc
    b=breadth_svc.compute(
        snap.get('payload') if snap.get('status') in ('ready','local') else None, day,
        identities=set(identities) if identities is not None else None,
        limit_up=len(up) if up is not None else None,
        limit_down=len(down) if down is not None else None,
        as_of=snap.get('fetched_at'))
    positive=b['up'] or 0;negative=b['down'] or 0
    breadth=b['pct_up']
    union=set(up or {}) | set(broken or {})
    seal=round(100*len(up)/len(union),1) if up is not None and broken is not None and union else None
    heights=Counter(height(r) for r in (up or {}).values() if height(r) is not None)
    height_missing=len(up or {})-sum(heights.values())
    current_sector=Counter(str(r.get('hy') or r.get('hybk') or '未归类') for r in (up or {}).values())
    old_sector=Counter(str(r.get('hy') or r.get('hybk') or '未归类') for r in (prev or {}).values())
    names=set(current_sector)|set(old_sector)
    sectors=[{'name':n,'count':current_sector[n] if up is not None else None,
              'delta':current_sector[n]-old_sector[n] if up is not None and prev is not None else None,
              'height':max((height(r) or 0 for r in (up or {}).values() if str(r.get('hy') or r.get('hybk') or '未归类')==n),default=0) or None}
             for n in names]
    sectors.sort(key=lambda s: (-(s['count'] or 0),s['name']))
    continuation=len(set(up)&set(prev)) if up is not None and prev is not None else None
    overlap=len(set(up or {}) & set(broken or {}))
    state='待核验';tone='neutral';guidance='环境字段不足，暂不判断强弱。'
    if breadth is not None and seal is not None:
        if breadth>=60 and seal>=70:
            state,tone,guidance='上涨扩散','warm','上涨面与封板占比同时较高，观察热点能否延续，仍需核验个股承接。'
        elif breadth<40 or seal<50:
            state,tone,guidance='分歧偏大','cool','上涨面偏窄或封板占比较低，重点复核炸板、断板和信号失效。'
        else:state,tone,guidance='多空分化','neutral','环境指标未同向，优先观察板块内部的强弱差异。'
    emo=ev.get('anomaly_emotion_cycle',{})
    vendor=emotion_for_date(emo.get('payload'),day) if emo.get('status') in ('ready','local') else None
    ladder=[]
    for n in sorted(heights,reverse=True):
        stocks=[{'code':c,'name':r.get('mc') or c,'industry':r.get('hy') or '未归类'} for c,r in (up or {}).items() if height(r)==n]
        eligible={c for c,r in (prev or {}).items() if height(r)==n-1} if n>=2 and prev is not None else None
        promoted=sum(c in (eligible or set()) for c,r in (up or {}).items() if height(r)==n) if eligible is not None else None
        ladder.append({'height':n,'count':len(stocks),'stocks':stocks, 'eligible':len(eligible) if eligible is not None else None, 'promoted':promoted})
    return {'day':day,'previous_day':previous_day,'state':state,'tone':tone,'guidance':guidance,
      'breadth':breadth,'up':b['up'],'down':b['down'],'flat':b['flat'],'sample':b['pool_total'],
      'as_of':b['as_of'],'breadth_caliber':b['caliber'],'breadth_exclusions':b['exclusions'],
      'limit_up':len(up) if up is not None else None,'limit_down':len(down) if down is not None else None,
      'broken':len(broken) if broken is not None else None,'seal_rate':seal,'overlap':overlap,
      'height':max(heights,default=None) if not height_missing else None,'height_missing':height_missing,'consecutive':sum(v for k,v in heights.items() if k>=2) if up is not None and not height_missing else None,
      'continuation':continuation,'previous_limit_up':len(prev) if prev is not None else None,
      'continuation_rate':round(continuation/len(prev)*100,1) if continuation is not None and prev else None,
      'sectors':sectors,'ladder':ladder,'vendor':vendor,
      'sources':[{'api':k,'status':ev.get(k,{}).get('status','missing'),'fetched_at':ev.get(k,{}).get('fetched_at')} for k in ('market_snapshot_all','stockpool_limit_up','stockpool_broken_board','stockpool_limit_down','anomaly_emotion_cycle')],
      'execution_eligible':False,
      'note':'环境标签为透明观察规则，非收益预测：上涨面≥60%且封板占比≥70%记为上涨扩散；上涨面<40%或封板占比<50%记为分歧偏大。封板占比=涨停池去重家数÷涨停与炸板池并集，不等于打板成功率。不同接口采集时刻可能不同；行业家数不等于板块资金流。空响应保留缺失，不填零。'}


async def report(day):
    from app.services.workbench import evidence
    ev=await evidence(day)
    calendar=[]
    for key in ('basic_trade_calendar','calendar_previous_year'):
        item=ev.get(key,{})
        if item.get('status') in ('ready','local'):
            calendar += item.get('payload') if isinstance(item.get('payload'),list) else []
    sessions=sorted({d for r in calendar if (d:=source_date(r)) and d<day})
    previous_day=sessions[-1] if sessions else None
    previous=await evidence(previous_day) if previous_day else {}
    result=summarize(ev,previous,day,previous_day)
    async with engine.connect() as c:
        daily=(await c.execute(text("""SELECT trade_date,payload FROM wb_evidence
          WHERE api='anomaly_emotion_cycle' AND trade_date<=:day AND status IN ('ready','local')
          ORDER BY trade_date DESC LIMIT 10"""),{'day':day})).mappings().all()
        intraday=(await c.execute(text("""SELECT payload,fetched_at FROM wb_evidence_history
          WHERE api='stockpool_limit_up' AND trade_date=:day AND status IN ('ready','local')
          AND (fetched_at AT TIME ZONE 'Asia/Shanghai')::date=CAST(:day AS date)
          AND (fetched_at AT TIME ZONE 'Asia/Shanghai')::time BETWEEN time '09:15' AND time '15:10'
          ORDER BY fetched_at DESC LIMIT 60"""),{'day':day})).mappings().all()
    result['daily']=[{'day':r['trade_date'],'limit_up':number(e.get('ztjs')),'broken':number(e.get('zbjs')),'limit_down':number(e.get('dtjs'))} for r in reversed(daily) if (e:=emotion_for_date(r['payload'],r['trade_date']))]
    timeline=[]
    for r in reversed(intraday):
        p=pool({'p':{'status':'ready','payload':r['payload']}},'p')
        if p:
            timeline.append({'time':r['fetched_at'].astimezone(SH).strftime('%H:%M:%S'),'count':len(p),'height':max((height(x) or 0 for x in p.values()),default=0) or None})
    result['timeline']=timeline
    result['timeline_note']='仅展示当日交易时段实际采集的涨停池快照，采集时间不等于行情源时间；盘后补采不伪装成盘中动态。'
    return result
