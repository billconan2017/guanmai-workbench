import axios from 'axios'
import {sourceStamp} from './marketFreshness.js'
import {sessionGrid} from './chartPeriods.js'

export function mergeBars(current,delta){
  if(!current || current.version!==delta.base || current.code!==delta.code || current.date!==delta.date || current.frequency!==delta.frequency)return null
  const rows=new Map(current.rows.map(row=>[row.time,row]))
  // A removal must suppress the older chart-period copy too, until corrected.
  const removed=new Set([...(current.removed||[]),...(delta.removed||[])])
  for(const time of removed)rows.delete(time)
  for(const row of delta.rows){
    rows.set(row.time,row)
    removed.delete(row.time)
  }
  return {...current,version:delta.version,collection:delta.collection,quality:delta.quality,
    removed:[...removed],rows:Array.from(rows.values()).sort((a,b)=>a.time.localeCompare(b.time))}
}

function minute(value,day){
  if(typeof value!=='string')return null
  const hm=value.length>8 ? (value.slice(0,10)===day ? value.slice(11,16) : '') : value.slice(0,5)
  return /^\d{2}:\d{2}$/.test(hm)?hm:null
}

function gapsFor(day,items,...groups){
  const missing=new Set(groups.flat().map(t=>minute(t,day)).filter(Boolean))
  for(const item of items)missing.delete(item.time)
  // 09:30 是集合竞价分钟，连续竞价从 09:31 起：只缺它不算缺口（5分钟网格本就没有09:30）。
  missing.delete('09:30')
  const times=[...missing].sort()
  return {missing_days:times.length?[day]:[],missing_times:times,count:times.length}
}

// The opening print is separate from the 240 continuous-trading bars.
// Keep the raw gap list intact for inspection; never interpolate a quote.
export function trendGapLabel(session){
  const gaps=new Set((session?.missing_times||[]).map(t=>minute(t,session.day)).filter(Boolean))
  // 09:30 是集合竞价分钟：连续竞价从 09:31 起，多数标的没有 09:30 分钟线。
  // 只缺它的时候不提示缺口（否则每只都在喊“缺开盘报价”）；有别的缺口才带上它。
  if(Number(session?.interval)===1)gaps.delete('09:30')
  return gaps.size?'缺 '+gaps.size+(Number(session.interval)===5?' 个五分钟点':' 个分钟点'):''
}

function sources(items,fallback){
  return [...new Set(items.map(row=>row.source).filter(Boolean))].join('+') || fallback
}

// A quote can arrive seconds before the corresponding SSE update. Keep one
// actual observation per minute for this chart only. Never copy day volume.
export function recordQuote(pending,q,code,day){
  if(!q || q.code!==code || q.day!==day || q.state!=='fresh' || q.session!=='trading' ||
      !['market_quote_multi','market_quote'].includes(q.source) ||
      ![q.price,q.prev_close].every(n=>Number.isFinite(n)&&n>0))return pending
  const at=sourceStamp(q.quote_at),seen=sourceStamp(q.checked_at)
  if(!at || !seen || at.date!==day || seen.date!==day || seen.ms<at.ms || seen.ms-at.ms>20000)return pending
  const hm=at.clock.slice(0,5)
  if(!(hm>='09:30' && hm<'11:30' || hm>='13:01' && hm<'15:00'))return pending
  if(pending.at(-1)?.t>=at.full)return pending
  const item={time:hm,t:at.full,source_at:q.quote_at,source:q.source,c:q.price,pc:q.prev_close,
    price_kind:'sampled_quote',o:null,h:null,l:null,v:null,a:null,avg_price:null}
  return [...pending.filter(row=>row.time!==hm),item]
}

export function displayQuotes(frame,pending,code,day){
  if(!pending.length || (frame?.code && frame.code!==code))return frame
  const last=pending.at(-1)
  if(!last.t.startsWith(day+' '))return frame
  const session=frame?.days?.find(s=>s.day===day)
  if(session?.previous_close && Math.abs(session.previous_close-last.pc)>.005)return frame
  const local=new Map((session?.items||[]).map(b=>[b.time,b]))
  const newest=session?.items?.at(-1)
  // A newer intra-minute quote moves the tip. Keep the reported candle intact.
  if(newest?.time===last.time && newest.o!=null &&
      (sourceStamp(newest.source_at||newest.t)?.full||'')<last.t){
    return {...frame,days:[{...session,items:[...session.items.slice(0,-1),
      {...newest,live_price:last.c,live_at:last.t}]}]}
  }
  if(Number(session?.interval)===5 && newest?.time>=last.time)return frame
  const samples=pending.filter(row=>!session?.removed?.includes(row.time) &&
    (!local.has(row.time) || (local.get(row.time).price_kind==='sampled_quote' &&
      (sourceStamp(local.get(row.time).source_at)?.full||'')<row.t)))
  if(!samples.length)return frame
  // A coarse candle can only provide a close on a minute-resolution chart.
  const coarse=Number(session?.interval)===5
  const base=coarse?{...frame,days:[{...session,interval:1,expected_times:undefined,
    items:session.items.map(b=>({...b,o:null,h:null,l:null,v:null,a:null,avg_price:null,
      price_kind:'native_close',input_frequency:'5m'}))}]}:frame
  const through=[last.time,newest?.time,...(session?.missing_times||[])].filter(Boolean).sort().at(-1)
  const gaps=gapsFor(day,samples,sessionGrid(1).filter(hm=>hm<=through))
  const live={code,through_day:day,anchor_close:last.pc,source_time:last.t,gaps,
    stale:!!session && frame.stale && newest?.time>last.time,status:'partial',
    days:[{day,interval:1,items:samples,previous_close:last.pc,source:last.source,missing_times:gaps.missing_times}]}
  return trendFrame(base,live,day)
}

export function chartFromSnapshot(snapshot){
  const {rows,frequency,collection={},quality={},date}=snapshot
  const interval=frequency==='5m'?5:1
  const items=[]
  for(const r of rows){
    if(r.time?.slice(0,10)!==date || (r.date && r.date!==date) || (r.code && r.code!==snapshot.code) ||
       !Number.isFinite(r.close) || r.close<=0 || ['repeat','invalid'].includes(r.quality))continue
    const hm=minute(r.time,date)
    if(!hm || (r.source_at && r.source_at.slice(0,10)!==date))continue
    // Quote snapshots have day-to-date counters, never minute volume or OHLC.
    // The one exception is a counter difference the backend expressed in lots.
    const priceOnly=r.price_kind==='sampled_quote' || r.price_kind==='native_close'
    const counterLots=priceOnly && r.volume_basis==='sampled_counter_lots'
    items.push({
      t:r.time,time:hm,c:r.close,pc:r.previous_close,
      o:priceOnly?null:r.open,h:priceOnly?null:r.high,l:priceOnly?null:r.low,
      v:priceOnly && !counterLots?null:r.volume_lots,a:priceOnly && !counterLots?null:r.amount_yuan,
      avg_price:priceOnly?null:r.avg_price,
      source:r.source,source_at:r.source_at,price_kind:r.price_kind,quality:r.quality,
      ...(r.volume_basis?{volume_basis:r.volume_basis}:{})
    })
  }
  const removed=(snapshot.removed||[]).map(t=>minute(t,date)).filter(Boolean)
  const gaps=gapsFor(date,items,quality.missing_times||[],removed)
  const verified=new Set(items.filter(b=>b.price_kind==='sampled_quote' && Number.isFinite(b.pc) && b.pc>0)
    .map(b=>Number(b.pc.toFixed(6))))
  const base=verified.size>1 ? null : [...verified][0]??items.find(b=>Number.isFinite(b.pc) && b.pc>0)?.pc??null
  return {code:snapshot.code,through_day:date,status:gaps.count?'partial':collection.status,anchor_close:base,stale:quality.stale,
    source_time:items.at(-1)?.t,quality,gaps,days:[{
      day:date,interval,items,previous_close:base,volume_unit:'手',
      removed,missing_times:gaps.missing_times,source:sources(items,'本地行情仓')
    }]}
}

// Market snapshots and native minute files can arrive in either order. Only
// combine prices for the same symbol, session and resolution.
export function trendFrame(primary,stream,day){
  const live=stream?.days?.[0],archive=primary?.days?.[0]
  if(!live?.items?.length && !live?.removed?.length)return primary
  if(live.day!==day || (primary?.code && primary.code!==stream.code))return primary
  if(!archive?.items?.length || archive.day!==day)return stream
  if(Number(archive.interval)!==Number(live.interval)){
    return Number(archive.interval)===1?primary:stream
  }
  const bars=new Map(archive.items.map(row=>[row.time,row]))
  for(const hm of live.removed||[])bars.delete(hm)
  for(const row of live.items){
    const existing=bars.get(row.time)
    if(existing?.o!=null && row.o==null)continue
    if(row.o==null && existing?.source_at && row.source_at && row.source_at<existing.source_at)continue
    bars.set(row.time,row)
  }
  const items=[...bars.values()].sort((a,b)=>a.time.localeCompare(b.time))
  const gaps=gapsFor(day,items,archive.missing_times||[],live.missing_times||[],live.removed||[])
  const previous=live.previous_close??(live.items.some(b=>b.price_kind==='sampled_quote' && b.pc>0)?null:archive.previous_close)
  const status=gaps.count?'partial':'ready'
  return {...primary,stale:stream.stale,through_day:day,anchor_close:previous,status,gaps,
    source_time:items.at(-1)?.t,
    days:[{...archive,status,items,previous_close:previous,removed:live.removed,missing_times:gaps.missing_times,
      source:sources(items,archive.source)}]}
}

// Module-level singleton registry: at most one EventSource (or poller) per
// code|date. Charts sharing the same key subscribe to the same connection;
// the connection is closed synchronously when the last subscriber leaves.
const registry=new Map()

// Operators can disable SSE for proxies that buffer event-stream responses.
export function pushEnabled(){
  return typeof EventSource!=='undefined' && globalThis.GUANMAI_DISABLE_SSE!==true
}

function createConnection(code,day,live){
  const params={code,date:day},controller=new AbortController()
  let ended=false,current=null,events,timer,lease,reading=null,registrationNote=''
  let opening=0,inFlight=false,openPromise=null,backoff=0,backoffTimer=null,revision=0
  const subs=new Set()
  const options={params,signal:controller.signal,timeout:8000}
  function broadcast(fn){for(const sub of [...subs])fn(sub)}
  function accept(data){
    if(ended || data.code!==code || data.date!==day || !Array.isArray(data.rows))return
    revision++
    // After a reconnect a full snapshot may replace the delta stream.
    if(!data.removed && current && (data.frequency===current.frequency || !data.frequency || !current.frequency)){
      const present=new Set(data.rows.map(r=>r.time))
      const prior=new Set([...(current.removed||[]),...current.rows.map(r=>r.time)])
      data={...data,removed:[...prior].filter(t=>!present.has(t))}
    }
    current=data
    broadcast(sub=>{
      sub.onSnapshot(data)
      sub.onMessage(registrationNote)
    })
  }
  async function read(){
    if(reading)return reading
    const started=revision
    reading=axios.get('/intraday',options).then(({data})=>{
      if(started===revision)accept(data)
    }).catch(()=>{
      if(!ended)broadcast(sub=>sub.onMessage('本地分时暂时读取失败'))
    }).finally(()=>{reading=null})
    return reading
  }
  async function register(){
    if(ended || !live)return
    try{
      const {data}=await axios.post('/api/workbench/chart-watch',null,options)
      if(ended || !live)return
      registrationNote=({limited:'采集名额已满，稍后重试',closed:'所选日期休市'})[data.status]||''
      broadcast(sub=>sub.onMessage(registrationNote))
    }catch{
      if(!ended && live){
        registrationNote='采集登记失败，等待重试'
        broadcast(sub=>sub.onMessage(registrationNote))
      }
    }
  }
  function closeEvents(){
    clearTimeout(backoffTimer);backoffTimer=null
    events?.close();events=null
  }
  function fallback(){
    if(!timer)timer=setInterval(read,5000)
  }
  async function open(resume=false){
    // Synchronous mutex: concurrent refresh() calls join the in-flight open
    // instead of leaking a second EventSource.
    if(ended)return
    if(inFlight)return openPromise
    inFlight=true
    openPromise=runOpen(resume)
    try{await openPromise}finally{inFlight=false}
  }
  async function runOpen(resume){
    const generation=++opening
    closeEvents()
    if(!resume || !current)await read()
    if(ended || generation!==opening)return
    // Outside an open session the server neither pushes nor closes; poll instead.
    if(!live || !pushEnabled()){
      fallback()
      return
    }
    const query=new URLSearchParams({...params,since:current?.version||''})
    try{events=new EventSource('/api/live/stream?'+query)}
    catch{fallback();return}
    const channel=events
    channel.addEventListener('snapshot',event=>{
      if(channel!==events || ended)return
      try{accept(JSON.parse(event.data))}catch{open()}
    })
    channel.addEventListener('bars',event=>{
      if(channel!==events || ended)return
      try{
        const next=mergeBars(current,JSON.parse(event.data))
        if(next)accept(next)
        else open()
      }catch{open()}
    })
    channel.addEventListener('closed',()=>{
      if(channel!==events || ended)return
      closeEvents()
      fallback()
    })
    const disconnect=()=>{
      if(ended || channel!==events)return
      // Carry the last applied id in "since" on explicit reopen. The server
      // also honors the Last-Event-ID header on browser-native reconnect.
      closeEvents()
      fallback()
      broadcast(sub=>sub.onMessage('分时推送重连中'))
      const delay=[3000,6000,12000,30000,60000][Math.min(backoff,4)]
      backoff+=1
      backoffTimer=setTimeout(()=>{backoffTimer=null;open(true)},delay)
    }
    channel.addEventListener('deferred',disconnect)
    channel.onerror=disconnect
    channel.onopen=()=>{
      if(ended || channel!==events)return
      clearInterval(timer);timer=null
      backoff=0
      broadcast(sub=>sub.onMessage(registrationNote))
    }
  }
  function close(){
    ended=true
    closeEvents()
    clearInterval(timer);timer=null
    clearInterval(lease);lease=null
    controller.abort()
    subs.clear()
  }
  function startDelivery(){
    if(live){
      register()
      lease=setInterval(register,90000)
    }
    return open()
  }
  function setLive(value){
    if(ended || live===value)return
    live=value
    closeEvents()
    clearInterval(timer);timer=null
    clearInterval(lease);lease=null
    backoff=0;registrationNote=''
    return startDelivery()
  }
  startDelivery()
  return {
    subs,
    get current(){return current},
    setLive,close,
    refresh(){register();return open()},
  }
}

// One subscription per visible chart; one connection per code|date globally.
// `live` reflects the trading session: only an open session may use SSE.
export function connectIntraday(code,day,onSnapshot,onMessage,live=true){
  const key=code+'|'+day
  let entry=registry.get(key)
  if(!entry){
    entry=createConnection(code,day,live)
    registry.set(key,entry)
  }else entry.setLive(live)
  const sub={onSnapshot,onMessage}
  entry.subs.add(sub)
  if(entry.current)onSnapshot(entry.current)
  return {
    setLive(value){if(entry.subs.has(sub))return entry.setLive(value)},
    refresh(){return entry.refresh()},
    close(){
      entry.subs.delete(sub)
      if(!entry.subs.size){
        entry.close()
        if(registry.get(key)===entry)registry.delete(key)
      }
    },
  }
}
