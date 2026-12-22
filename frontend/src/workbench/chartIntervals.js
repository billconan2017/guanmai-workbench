import {chartVolumes} from './candleDetails.js'

// Display-only. The server owns the five-minute data, session list and cutoff.
export const derivedPeriod = period => period === '15m' || period === '30m'
export const requestPeriod = period => derivedPeriod(period) ? '5m' : period
const stamp = t => String(t || '').replace('T',' ').slice(0,19)
const clock = n => [Math.floor(n/60),n%60].map(v=>String(v).padStart(2,'0')).join(':')+':00'
const unique = values => [...new Set(values.filter(Boolean))]
const valid = b => b?.complete === true && !b.provisional && !b.partial && !b.closing_pending &&
  !b.missing_minutes?.length &&
  !['gappy','invalid','unverified','repeat'].includes(b.quality) &&
  [b.o,b.c,b.l,b.h].every(v=>Number.isFinite(v) && v>0) &&
  b.l<=Math.min(b.o,b.c) && b.h>=Math.max(b.o,b.c)

function combine(t,interval,parts){
  const first=parts[0], last=parts.at(-1)
  const quantities=[...chartVolumes(parts).values()]
  const sum=values=>values.every(v=>Number.isFinite(v)&&v>=0)?values.reduce((a,b)=>a+b,0):null
  const v=sum(quantities.map(q=>q.value))
  // A verified snapshot difference has the same unit as native lots, but a
  // larger candle containing it must still identify the estimate.
  const estimated=v!==null && quantities.some(q=>q.estimated)
  const sources=unique(parts.map(row=>row.source || row.source_api))
  return {
    t, interval, complete:true, o:first.o, c:last.c, pc:first.pc ?? null,
    h:Math.max(...parts.map(p=>p.h)), l:Math.min(...parts.map(p=>p.l)),
    a:sum(parts.map(b=>b.a)), v, volume_unit:v===null?null:quantities[0].unit,
    volume_basis:estimated?'sampled_counter_lots':
      v===null && quantities.some(q=>q.reason)?'mixed_unverified':undefined,
    source:sources.join(' + ') || '来源未标注', derived_from:'5m', input_count:parts.length,
    input_sources:unique(parts.flatMap(row=>[row.source,row.source_api,...(row.input_sources || [])]))
  }
}

export function intervalFrame(data, period, day){
  if(!data || !derivedPeriod(period))return data
  const interval=parseInt(period,10), rows=data.items || []
  const cutoff=stamp(data.cutoff) || day+' 15:00:00'
  const unavailable=new Set([...(data.gaps?.missing_times||[]),...(data.missing_times||[])].map(stamp))
  const byTime=new Map()
  let closingPending=false
  for(const row of rows){
    const t=stamp(row.t)
    if(row.closing_pending && t===day+' 15:00:00' && t<=cutoff)closingPending=true
    if(byTime.has(t) || !valid(row))unavailable.add(t)
    byTime.set(t,row)
  }
  const days=unique(data.trade_days?.length ? data.trade_days :
    [...byTime.keys(),...unavailable].map(t=>t.slice(0,10))).filter(d=>d<=day).sort()
  const items=[], missing_times=[], missing_inputs={}, missing_days=[]
  // End-labelled bars only. A partial final bucket has not closed yet, so
  // neither manufacture it nor charge it as a gap until the deadline.
  for(const d of days){
    const before=items.length
    for(const start of [570,780]){
      for(let end=start+interval;end<=start+120;end+=interval){
        const t=d+' '+clock(end)
        if(t>cutoff)break
        const keys=Array.from({length:interval/5},(_,i)=>d+' '+clock(end-interval+5*(i+1)))
        const missing=keys.filter(k=>!byTime.has(k)||unavailable.has(k))
        if(missing.length){
          missing_times.push(t)
          missing_inputs[t]=missing
        }else items.push(combine(t,interval,keys.map(k=>byTime.get(k))))
      }
    }
    if(before===items.length && d+' 15:00:00'<=cutoff)missing_days.push(d)
  }
  const gaps={missing_times,missing_days,count:missing_times.length}
  const status=['warming','calendar_unknown','closed'].includes(data.status)?data.status:
    gaps.count?'partial':items.length?'ready':data.status
  return {...data,interval,items,status,missing_times,missing_inputs,gaps,forming:null,
    closing_pending:closingPending,
    expected_count:items.length+missing_times.length,
    input_sources:unique(items.flatMap(b=>b.input_sources)),
    note:interval/5+' 根完整 5 分钟线合成，午休分段，缺根留空'}
}

// This is a display cutoff, not a point-in-time reconstruction of received data.
export function calendarFrame(data,view,day){
  if(!data || !['asof','signal'].includes(view))return data
  const keep=t=>view==='signal'?t<day:t<=day
  const items=(data.items||[]).filter(bar=>keep(stamp(bar.t).slice(0,10)))
  return {...data,view,items,forming:null,start:items[0]?.t,end:items.at(-1)?.t}
}
