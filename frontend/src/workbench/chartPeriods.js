import {displayedEvidence} from './minuteProvenance.js'
import {chartVolumes} from './candleDetails.js'
import {provisionalDailyBar} from './liveChart.js'

export const periods = [
  ['trend','分时'], ['five','五日分时'], ['day','日线'], ['week','周线'], ['month','月线'],
  ['year','年线'], ['5m','5分钟'], ['15m','15分钟'], ['30m','30分钟'], ['1h','1小时'], ['4h','4小时']
]
export const isTrend = p => p==='trend' || p==='five'
export const isCalendar = p => ['day','week','month','year'].includes(p)
export const tradingDate = () => new Intl.DateTimeFormat('en-CA',{timeZone:'Asia/Shanghai'}).format(new Date())
const stamp = t => String(t||'').replace('T',' ').slice(0,19)

const clockLabel = m => [Math.floor(m/60), m%60].map(n=>String(n).padStart(2,'0')).join(':')
export function sessionGrid(step){
  const grid=[]
  for(const [start,end] of [[step===1?570:575,690],[780+step,900]]){
    for(let m=start;m<=end;m+=step)grid.push(clockLabel(m))
  }
  return grid
}

function trendData(data,period){
  const sessions=data?.days||[]
  const dates=[], bars=new Map()
  // 分时逐点来源标注：本地仓 repeat/backfill 证据按 1 分钟收盘标签对齐（trend_key）。
  // 重复填充画虚线桥；公开补洞腿（新浪/柚子）已融合进主线，只在 tooltip 分腿标注。
  const provenance=period==='trend' ? data?.minute_provenance : undefined
  // The category axis spaces samples equally. Reduce mixed sessions to the same
  // real five-minute windows so an older session has the same width as a newer one.
  const mixed=sessions.some(s=>Number(s.interval)===5)
  // Do not erase an entire sparse one-minute session just to match a coarser day.
  const needsMinuteGrid=mixed && sessions.some(s=>{
    if(Number(s.interval)!==1 || !s.items?.length)return false
    const seen=new Set(s.items.filter(b=>Number.isFinite(b.c) && b.c>0).map(b=>b.time.slice(0,5)))
    return seen.size>0 && !sessionGrid(5).some(hm=>{
      const end=Number(hm.slice(0,2))*60+Number(hm.slice(3))
      return Array.from({length:end===575?6:5},(_,i)=>clockLabel(end-i)).every(t=>seen.has(t))
    })
  })
  const step=mixed && !needsMinuteGrid?5:1
  const grid=sessionGrid(step)
  for(const session of sessions){
    const source=new Map((session.items||[]).map(b=>[b.time.slice(0,5),b]))
    const nativeStep=Number(session.interval)
    for(const hm of (period==='five'?grid:session.expected_times||grid)){
      const key=session.day+' '+hm
      dates.push(key)
      let bar=source.get(hm)
      if(!bar || !Number.isFinite(bar.c) || bar.c<=0)continue
      if(nativeStep===1 && step===5){
        const minute=Number(hm.slice(0,2))*60+Number(hm.slice(3))
        // The 09:30 auction print belongs to the first volume bucket.
        const count=minute===575?6:5
        const parts=Array.from({length:count},(_,i)=>source.get(clockLabel(minute-count+1+i)))
        if(parts.some(p=>!p || !Number.isFinite(p.c)))continue
        const total=k=>parts.every(p=>Number.isFinite(p[k]))?parts.reduce((sum,p)=>sum+p[k],0):null
        const quantities=[...chartVolumes(parts.map(p=>({...p,volume_unit:p.volume_unit??session.volume_unit}))).values()]
        const complete=quantities.every(q=>q.value!==null)
        const lots=complete && quantities.every(q=>q.unit==='手' && !q.estimated)
        bar={...bar,o:parts[0].o,h:Math.max(...parts.map(p=>p.h)),l:Math.min(...parts.map(p=>p.l)),
          a:total('a'),v:complete?quantities.reduce((sum,q)=>sum+q.value,0):null,
          native_volume:null,native_lots_verified:false,volume_basis:lots?'native_lots':
            quantities.some(q=>q.reason)?'mixed_unverified':undefined}
      }
      bars.set(key,{...bar,t:key,pc:session.previous_close,interval:Math.max(step,nativeStep||1),volume_unit:bar.volume_unit??session.volume_unit})
    }
  }
  return {dates,bars,step,base:data?.anchor_close||sessions[0]?.previous_close||null,provenance:displayedEvidence(provenance,bars,true)}
}

function calendarBounds(day,period){
  const d=new Date(day+'T00:00:00Z')
  const iso=d=>d.toISOString().slice(0,10)
  if(period==='week'){
    d.setUTCDate(d.getUTCDate()-(d.getUTCDay()+6)%7)
    const first=iso(d)
    d.setUTCDate(d.getUTCDate()+6)
    return [first,iso(d)]
  }
  if(period==='year')return [day.slice(0,4)+'-01-01',day.slice(0,4)+'-12-31']
  d.setUTCMonth(d.getUTCMonth()+1,0)
  return [day.slice(0,7)+'-01',iso(d)]
}

function appendLive(items,period,live,day){
  const last=items.at(-1)
  const daily=provisionalDailyBar(live,last,day)
  if(!daily || String(live.quote_at).slice(0,10)!==day)return
  const tail={...daily,asof:live.quote_at,v:null,a:null}
  if(period==='day'){items.push(tail);return}
  const [start,end]=calendarBounds(day,period)
  if(last.t>=start && last.t<=end){
    items[items.length-1]={...last,t:day,c:tail.c,h:Math.max(last.h,tail.h),l:Math.min(last.l,tail.l),
      period_start:start,period_end:end,asof:tail.asof,sessions:(last.sessions||1)+1,
      a:null,v:null,partial:true,provisional:true}
  }else{
    items.push({...tail,period_start:start,period_end:end,first_trade_date:day,sessions:1,partial:true})
  }
}

export function displayHistory(data,period,day){
  const history=data?.display_history
  if(period==='4h' && data?.forming?.complete===false && data.forming.asof && data.forming.c>0)return null
  if(!['1h','4h'].includes(period) || data?.items?.length || history?.display_only!==true ||
      !history.day || history.day>=day || !history.items?.length)return null
  // Multi-day windows may carry several prior sessions; every candle must still
  // predate the requested day and be complete.
  return history.items.every(b=>b.complete && b.t?.slice(0,10)<day) ? history : null
}

export function plotData(data,period,live,day,today=tradingDate()){
  if(isTrend(period))return trendData(data,period)
  const context=displayHistory(data,period,day)
  const items=[...(context?.items||data?.items||[])]
  if(isCalendar(period)){
    if(!data?.archive_selected && day===today && data?.view!=='signal'){
      const tail=period==='day' ? data?.forming : null
      if(tail){
        const closeDay=stamp(tail.t).slice(0,10),asof=stamp(tail.asof)
        if(tail.complete===false && closeDay===day && asof.startsWith(day+' ') &&
            (!items.length || stamp(items.at(-1)?.t).slice(0,10)<day)){
          items.push({...tail,t:day,provisional:true})
        }
      }else if(live && !(period==='day' && data && Object.hasOwn(data,'forming')))appendLive(items,period,live,day)
    }
  }else if(!context && data?.forming?.c>0){
    items.push({...data.forming,provisional:true})
  }
  const bars=new Map()
  for(const b of items){
    const signed = isCalendar(period) && data?.signed_adjusted_prices===true
    if(!b.t || ![b.o,b.c,b.l,b.h].every(n=>Number.isFinite(n)&&(signed||n>0)))continue
    const key=stamp(b.t)
    bars.set(key,{...b,t:key})
  }
  const missing=(context?[]:data?.missing_times||[]).filter(t=>typeof t==='string'&&/^\d{4}-/.test(t)).map(stamp)
  const provenance=period==='5m' ? displayedEvidence(data?.minute_provenance,bars) : undefined
  const filled=(provenance?.points||[]).map(p=>p.bucket)
  return {dates:[...new Set([...bars.keys(),...missing,...filled])].sort(),bars,base:null,provenance,
    missingInputs:data?.missing_inputs}
}

export function priceSeries(rows,trend,period){
  if(trend)return rows.map(bar=>bar?.live_price??bar?.c??null)
  // ECharts adds a category index to every OHLC array, including an empty slot.
  return rows.map(bar=>{
    if(!bar)return [null,null,null,null]
    const value=[bar.o,bar.c,bar.l,bar.h]
    if(period==='4h' && bar.complete===false)return {value,itemStyle:{
      borderType:'dashed',borderWidth:2,color:'transparent',color0:'transparent'}}
    return value
  })
}

function seconds(time){
  const [h,m,s='0']=time.split(':')
  return Number(h)*3600+Number(m)*60+Number(s)
}
function shTimestamp(t){
  // API timestamps are Shanghai local, optionally with an explicit +08:00 suffix.
  return String(t||'').replace('T',' ').replace(/\+08:00$/,'')
}

export function fillAxis(fill,period,model){
  const at=shTimestamp(fill.at),date=at.slice(0,10),clock=seconds(at.slice(11))
  if(!Number.isFinite(clock) || clock<34200 || (clock>41400 && clock<46800) || clock>54000)return null
  for(const [key,b] of model.bars){
    if(b.provisional || b.complete===false){
      // A scheduled close is not proof that its last sample reached that time.
      const observed=shTimestamp(b.asof)
      if(observed.length<19 || date>observed.slice(0,10) ||
          (date===observed.slice(0,10) && clock>seconds(observed.slice(11))))continue
    }
    if(isCalendar(period)){
      if((b.first_trade_date||b.period_start||key)<=date && date<=key.slice(0,10))return key
      continue
    }
    if(!key.startsWith(date))continue
    if(period==='4h')return key
    const end=seconds((b.scheduled_end?stamp(b.scheduled_end).slice(11):key.slice(11)))
    const width=(isTrend(period)?b.interval:period.endsWith('m')?parseInt(period,10):60)*60
    const open=clock===34200 || clock===46800
    if(clock<=end && (clock>end-width || (open && clock===end-width)))return key
  }
  return null
}
