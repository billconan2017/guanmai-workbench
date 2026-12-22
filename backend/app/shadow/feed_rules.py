"""Pure shadow-only detectors. All prices in fen, volumes in lots, amounts in yuan."""
from datetime import datetime, timedelta

from app.services import dynamic_entry
from app.services.data_evidence import SH

DUAL = '正式池双验'
PULL = '正式竞价回踩'
LEADER = '龙头首阴'


def cut(day, i):
    return datetime.fromisoformat(day + 'T09:30:00').replace(tzinfo=SH) + timedelta(minutes=i)


def features(bars, i, pc):
    # 09:30 is the single-price auction. Exclude it from continuous trading VWAP.
    window = bars[1:i+1]
    volume = sum(r[4] for r in window)
    value = sum(r[5] for r in window)
    if min(volume, value, window[-1][4], window[-1][5]) <= 0:
        raise ValueError('分钟成交量或成交额不足')
    opening, c = bars[0][1], bars[i][1]
    above = c * volume >= value and c >= opening
    valid = 0 < (c-pc)*100 < pc*8
    return dict(c=c, above=above, start=above and valid and c>opening,
                reclaim=valid and above, amt=sum(r[5] for r in window[-5:]))


def disallow(bars, pc, low, high, anchors):
    _, price, _, _, lots, value = bars[-1]
    if min(lots, value) <= 0:
        return '无成交'
    if not low < price < high or max(b[2] for b in bars) == min(b[3] for b in bars):
        return '触及限价或全天单一价'
    if any(not 99*ref <= 100*price <= 101*ref for ref in anchors):
        return '偏离确认价'
    if not 0 < (price-pc)*100 < 8*pc:
        return '验价涨幅不合格'
    return None


def reclaim(day, bars, i):
    # Keep the production four-bar detector, with the research convention
    # of exactly 5 native completed close-labelled minutes per five-minute bar.
    candles = []
    for j in range(i-15, i+1, 5):
        pack = bars[j-4:j+1]
        if len(pack)!=5 or sum(r[4] for r in pack)<=0 or sum(r[5] for r in pack)<=0:
            return False
        candles.append(dict(t=cut(day,j).strftime('%Y-%m-%d %H:%M:%S'),
                            o=pack[0][0]/100, c=pack[-1][1]/100,
                            h=max(r[2] for r in pack)/100, l=min(r[3] for r in pack)/100,
                            v=sum(r[4] for r in pack)))
    gate = dynamic_entry.signal(candles, cut(day,i), True)
    return gate.get('state')=='confirmed' and gate.get('setup')=='reclaim'


def advance(track, strategy, bars, day, pc, lo, hi, at, warm):
    """Evaluate exactly the requested cut. A new trigger never fills on the same bar."""
    i = len(bars)-1
    if i != track.pop('want'):
        raise ValueError('验价时点不匹配')

    def wait(n, reason):
        track['want'] = n
        return reason

    def confirm(anchors, count=1):
        track.update(anchors=anchors, checks=count, signal_at=at.isoformat())
        return wait(i+1, '等待下一分钟验价')

    if track.get('checks'):
        issue = disallow(bars, pc, lo, hi, track['anchors'])
        if issue:
            if strategy==DUAL and issue=='偏离确认价' and not track.get('renewed'):
                track['checks'] = 0
                return wait(15, '偏离确认价，等待重新确认')
            return issue
        track['checks'] -= 1
        if track['checks']:
            track['first_validation_at']=at.isoformat()
            return wait(i+1, '第一次验价通过')
        track['ready'] = True
        return '重确后双验通过' if track.get('renewed') else '验价通过'

    if strategy==PULL:
        if reclaim(day,bars,i):
            return confirm([bars[i][1]])
        return wait(i+5, '未见回踩转强') if i<115 else '回踩观察结束'

    x = features(bars, i, pc)
    if i==5:
        return wait(10, '初强通过') if x['start'] else '初强未通过'
    if strategy==LEADER:
        if i==10:
            return wait(15, '十分钟站稳') if x['above'] else '十分钟未站稳'
        prev = features(bars, 10, pc)
        if x['reclaim'] and x['c']>=prev['c'] and x['amt']*10>=6*prev['amt']:
            return confirm([x['c']])
        return '十五分钟确认未通过'

    if warm is None:
        raise ValueError('当时广度缺失')
    rising = warm and x['reclaim'] and x['c']>=bars[i-5][1]
    if i==10:
        if not rising:
            return '价格、站稳或广度未通过'
        return confirm([x['c']], 2)
    first = track['anchors'][0]
    if rising and 99*first <= 100*x['c'] <= 101*first:
        track['renewed'] = True
        return confirm([first,x['c']], 2)
    return wait(i+5, '等待重确') if i<25 else '失效后未重确'
