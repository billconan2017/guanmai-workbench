import {test} from 'node:test'
import assert from 'node:assert/strict'
import axios from 'axios'
import {mergeBars,chartFromSnapshot,connectIntraday,trendFrame,recordQuote,displayQuotes,trendGapLabel} from './localIntraday.js'

test('opening print does not count as a missing continuous-trading bar',()=>{
 const s={day:'2026-12-14',interval:1,missing_times:['2026-12-14 09:30:00','09:32','09:32']}
 assert.equal(trendGapLabel(s),'缺 1 个分钟点')
 assert.equal(s.missing_times.length,3)
 assert.equal(trendGapLabel({...s,missing_times:['09:30']}),'')
 assert.equal(trendGapLabel({interval:5,missing_times:['09:35']}),'缺 1 个五分钟点')
 assert.equal(trendGapLabel(null),'')
})
import {minuteSessionOpen} from './marketFreshness.js'
import {plotData,priceSeries} from './chartPeriods.js'
import {intradayWindow} from './chartScale.js'
const header={code:'600198',date:'2026-12-08',frequency:'1m',quality:{},collection:{status:'fresh'}}
const pt=(hm,price)=>({time:'2026-12-08 '+hm+':00',open:price,high:price,low:price,close:price,previous_close:7.5})

test('live quote moves the point without waiting for SSE or changing a candle',()=>{
 const code=header.code,day=header.date
 const q={code,day,source:'market_quote_multi',session:'trading',state:'fresh',price:8.25,prev_close:7.5,
   quote_at:day+'T09:32:13+08:00',checked_at:day+'T09:32:15+08:00'}
 let tail=recordQuote([],q,code,day)
 const local=chartFromSnapshot({...header,rows:[pt('09:31',7.7),pt('09:32',8)]})
 const merged=displayQuotes(local,tail,code,day)
 const tip=merged.days[0].items.at(-1)
 assert.equal(tip.c,8)
 assert.deepEqual(priceSeries([tip],true,'trend'),[8.25])
 assert.equal(local.days[0].items.at(-1).live_price,undefined)
 tail=recordQuote(tail,{...q,quote_at:day+'T09:32:14+08:00',price:8.26},code,day)
 assert.equal(tail.length,1)
 assert.equal(tail[0].c,8.26)
 assert.equal(tail[0].v,null)
 const only=displayQuotes(null,tail,code,day)
 assert.deepEqual(only.gaps.missing_times,['09:31'])
 for(const patch of [{code:'600197'},{day:'2026-12-07'},{state:'archived'},{session:'auction'},
    {checked_at:day+'T09:32:34+08:00'},{quote_at:day+'T09:33:00+08:00'},{price:NaN}]){
   assert.deepEqual(recordQuote([],{...q,...patch},code,day),[])
 }
})

test('automatic intraday zoom tracks the last point while retaining real internal holes',()=>{
 const data=chartFromSnapshot({...header,rows:[pt('09:57',8),pt('10:00',8.1)]})
 const {dates,bars}=plotData(data,'trend')
 const zoom=intradayWindow(dates,bars)
 assert.equal(dates[Math.round(zoom.start*2.4)],header.date+' 09:53')
 assert.equal(dates[Math.round(zoom.end*2.4)],header.date+' 10:01')
 assert.equal(bars.size,2)
 bars.set(dates.at(-1),{c:9})
 assert.equal(intradayWindow(dates,bars).end,100)
})

test('same-day snapshot replaces obsolete minute baseline and conflicts fail closed',()=>{
 const native={...pt('09:31',13.24),previous_close:11.72}
 const current={...pt('09:32',13.24),previous_close:12.89,price_kind:'sampled_quote'}
 const first=chartFromSnapshot({...header,rows:[native]})
 const next=chartFromSnapshot({...header,rows:[native,current]})
 assert.equal(trendFrame(first,next,header.date).anchor_close,12.89)
 const conflict=chartFromSnapshot({...header,rows:[native,current,{...current,time:pt('09:33',13).time,previous_close:13}]})
 assert.equal(trendFrame(first,conflict,header.date).anchor_close,null)
})

test('stream windows use the calendar day and Shanghai continuous trading hours',()=>{
 const day='2026-12-11', session={today:day,state:'open'}
 const open=(time,s=session)=>minuteSessionOpen(s,day,Date.parse(day+'T'+time+':00+08:00'))
 for(const hm of ['09:24','11:30','12:59','15:00','18:00'])assert.equal(open(hm),false,hm)
 for(const hm of ['09:30','11:29','13:00','14:59'])assert.equal(open(hm),true,hm)
 for(const s of [null,{today:day,state:'closed'},{today:day,state:'unknown'},{today:'2026-12-10',state:'open'}])
   assert.equal(open('10:00',s),false)
 assert.equal(minuteSessionOpen(session,day,Date.parse('2026-12-14T10:00:00+08:00')),false)
})

test('session transitions preserve both subscribers and renew collection interest only in session',async t=>{
 let posts=0,gets=0,active=0,first=0,second=0
 t.mock.method(axios,'get',async()=>({data:{...header,version:String(++gets),rows:[]}}))
 t.mock.method(axios,'post',async()=>{posts++;return {data:{status:'queued'}}})
 const timers=new Map()
 t.mock.method(globalThis,'setInterval',(callback,ms)=>{const id=Symbol();timers.set(id,ms);return id})
 t.mock.method(globalThis,'clearInterval',id=>timers.delete(id))
 const original=globalThis.EventSource
 globalThis.EventSource=class{constructor(){active++} addEventListener(){} close(){active--}}
 const a=connectIntraday(header.code,header.date,()=>first++,()=>{},false)
 const b=connectIntraday(header.code,header.date,()=>second++,()=>{},false)
 try{
   await a.refresh()
   assert.equal(posts,0)
   assert.deepEqual([...timers.values()],[5000])
   await a.setLive(true)
   assert.equal(active,1)
   assert.equal(posts,1)
   assert.deepEqual([...timers.values()],[90000])
   const before=[first,second]
   await b.setLive(false)
   assert.equal(active,0)
   assert.equal(posts,1)
   assert.ok(first>before[0] && second>before[1])
   assert.deepEqual([...timers.values()],[5000])
   a.close()
   await b.setLive(true)
   assert.equal(active,1)
 }finally{
   a.close();b.close()
   if(original===undefined)delete globalThis.EventSource;else globalThis.EventSource=original
 }
 assert.equal(active,0)
 assert.equal(timers.size,0)
})
test('late corrections and reconnects leave one bar per source time',()=>{
 const original={...header,version:'a',rows:[pt('09:31',7),pt('09:32',7)]}
 const patch={...header,base:'a',version:'b',rows:[pt('09:30',8),pt('09:31',8)],removed:['2026-12-08 09:32:00']}
 const result=mergeBars(original,patch)
 assert.deepEqual(result.rows.map(r=>r.time.slice(11)),['09:30:00','09:31:00'])
 assert.equal(result.rows[1].close,8)
 assert.equal(mergeBars(result,patch),null)
 assert.equal(mergeBars(original,{...patch,code:'000001'}),null)
 assert.equal(mergeBars(original,{...patch,frequency:'5m'}),null)
 const data=chartFromSnapshot(result)
 assert.equal(data.days[0].previous_close,7.5)
 assert.equal(data.days[0].items[1].time,'09:31')
})

test('refresh during the first snapshot opens one stream and closes it when leaving',async t=>{
 let resolveGet,streams=0,closed=0
 const deferred=new Promise(resolve=>{resolveGet=resolve})
 t.mock.method(axios,'get',()=>deferred)
 t.mock.method(axios,'post',async()=>({data:{status:'queued'}}))
 const previous=globalThis.EventSource
 globalThis.EventSource=class {
   constructor(){streams++}
   addEventListener(){}
   close(){closed++}
 }
 const connection=connectIntraday(header.code,header.date,()=>{},()=>{})
 try{
   const reopening=connection.refresh()
   resolveGet({data:{...header,version:'a',rows:[]}})
   await reopening
   assert.equal(streams,1)
 }finally{
   connection.close()
   if(previous===undefined)delete globalThis.EventSource
   else globalThis.EventSource=previous
 }
 assert.equal(closed,1)
})

test('today’s streamed points preserve native candles and replace another day’s reference',()=>{
 const chart=rows=>chartFromSnapshot({...header,rows})
 const sample=(hm,price)=>({...pt(hm,price),open:null,high:null,low:null,price_kind:'sampled_quote',source:'market_snapshot_all'})
 const native=chart([pt('09:31',7),pt('09:32',8)])
 native.days[0].missing_times=['09:33','09:34']
 const update=chart([sample('09:32',8.2),sample('09:33',8.5)])
 const frame=trendFrame(native,update,header.date)
 assert.deepEqual(frame.days[0].items.map(b=>[b.time,b.c]),[['09:31',7],['09:32',8],['09:33',8.5]])
 assert.equal(frame.days[0].items[2].price_kind,'sampled_quote')
 assert.deepEqual(frame.days[0].missing_times,['09:34'])
 assert.equal(trendFrame({...native,code:'000001'},update,header.date).code,'000001')
 const historical={...native,days:[{...native.days[0],day:'2026-12-07'}]}
 assert.equal(trendFrame(historical,update,header.date),update)
})

test('one real quote stays isolated while new missing minutes accumulate and clear on backfill',()=>{
 const sample={...pt('09:31',8),volume_lots:900,amount_yuan:720000,avg_price:8,price_kind:'sampled_quote'}
 const original={...header,version:'a',rows:[sample],quality:{missing_times:['09:30']}}
 const first=chartFromSnapshot(original)
 const delta={...header,version:'b',base:'a',rows:[],quality:{stale:true,missing_times:[
   '09:30','09:32','2026-12-08 09:33:00','09:34','09:34','2026-12-07 09:35:00'
 ]}}
 const stale=mergeBars(original,delta)
 const frame=trendFrame(first,chartFromSnapshot(stale),header.date)
 assert.equal(frame.status,'partial')
 assert.equal(frame.stale,true)
 assert.equal(frame.gaps.count,3)
 assert.deepEqual(frame.days[0].missing_times,['09:32','09:33','09:34'])
 const model=plotData(frame,'trend')
 assert.equal(model.bars.size,1)
 const only=model.bars.get(header.date+' 09:31')
 assert.equal(only.c,8)
 for(const k of ['v','a','o','h','l','avg_price'])assert.equal(only[k],null)
 const filled=mergeBars(stale,{...header,base:'b',version:'c',quality:{stale:false},
   rows:['09:30','09:32','09:33','09:34'].map(t=>pt(t,8))})
 const fresh=trendFrame(first,chartFromSnapshot(filled),header.date)
 assert.equal(fresh.gaps.count,0)
 assert.equal(fresh.status,'ready')
 assert.equal(fresh.stale,false)
 assert.equal(fresh.days[0].items.length,5)
})

test('SSE withdrawal of the last point wins over chart-period until an actual replacement arrives',()=>{
 const original={...header,version:'a',rows:[pt('09:31',8)]}
 const first=chartFromSnapshot(original)
 const gone=mergeBars(original,{...header,base:'a',version:'b',rows:[],removed:[original.rows[0].time]})
 const withdrawn=trendFrame(first,chartFromSnapshot(gone),header.date)
 assert.equal(withdrawn.days[0].items.length,0)
 assert.deepEqual(withdrawn.days[0].missing_times,['09:31'])
 const later=mergeBars(gone,{...header,base:'b',version:'c',rows:[pt('09:32',9)]})
 const stillGone=trendFrame(first,chartFromSnapshot(later),header.date)
 assert.deepEqual(stillGone.days[0].items.map(b=>b.time),['09:32'])
 const correction=mergeBars(later,{...header,base:'c',version:'d',rows:[pt('09:31',8.5)]})
 const repaired=trendFrame(first,chartFromSnapshot(correction),header.date)
 assert.deepEqual(repaired.days[0].items.map(b=>b.c),[8.5,9])
 assert.equal(repaired.gaps.count,0)
})

test('invalid, repeated, wrong-day or wrong-symbol rows cannot extend a live curve',()=>{
 const otherDay='2026-12-07'
 const prior=chartFromSnapshot({...header,date:otherDay,rows:[{...pt('09:31',9),time:otherDay+' 09:31:00'}]})
 const live=chartFromSnapshot({...header,rows:[
  {...pt('09:31',9),time:otherDay+' 09:31:00'},
  {...pt('09:32',8),source_at:otherDay+'T09:32:10+08:00'},
  {...pt('09:33',7),code:'000530'},
  {...pt('09:34',6),quality:'repeat'},
  {...pt('09:35',5),quality:'invalid'},
  pt('09:36',4)
 ]})
 const out=trendFrame(prior,live,header.date)
 assert.equal(out.through_day,header.date)
 assert.deepEqual(out.days[0].items.map(b=>b.c),[4])
 assert.equal(trendFrame(live,prior,header.date),live)
})

test('a calibrated minute replaces a quote and retains only its own measured volume',()=>{
 const sample={...pt('09:32',8),price_kind:'sampled_quote',source:'market_quote_multi',volume_lots:42000}
 const first=chartFromSnapshot({...header,rows:[sample]})
 const live=chartFromSnapshot({...header,rows:[
  {...pt('09:32',8.1),price_kind:'calibrated_1m',quality:'calibrated',source:'kline_vip_history',volume_lots:30,amount_yuan:24300},
  {...sample,time:pt('09:33',8).time,source:'market_quote'}
 ]})
 const frame=trendFrame(first,live,header.date)
 assert.equal(frame.days[0].source,'kline_vip_history+market_quote')
 assert.deepEqual(frame.days[0].items.map(b=>[b.time,b.c,b.v]),[['09:32',8.1,30],['09:33',8,null]])
 assert.equal(trendFrame(frame,first,header.date).days[0].items[0].v,30)
})

test('a full local reread does not restore a withdrawn price from chart-period',async t=>{
 const start={...header,rows:[pt('09:31',7)]}
 const empty={...header,rows:[],frequency:null}
 const next={...header,rows:[pt('09:32',8)]}
 const replies=[start,empty,next]
 t.mock.method(axios,'get',async()=>({data:replies.shift()}))
 const initial=chartFromSnapshot(start)
 let frame
 const conn=connectIntraday(header.code,header.date,data=>{
   frame=trendFrame(initial,chartFromSnapshot(data),header.date)
 },()=>{},false)
 try{
   await conn.refresh()
   assert.equal(frame.days[0].items.length,1)
   await conn.refresh()
   assert.equal(frame.days[0].items.length,0)
   await conn.refresh()
   assert.deepEqual(frame.days[0].items.map(b=>b.time),['09:32'])
   assert.deepEqual(frame.days[0].missing_times,['09:31'])
 }finally{conn.close()}
})

test('closed session polls instead of opening an EventSource; singleton shares one transport',async t=>{
 let gets=0,streams=0,closed=0
 t.mock.method(axios,'get',async()=>{gets++;return {data:{...header,version:'a',rows:[pt('09:31',7)]}}})
 t.mock.method(axios,'post',async()=>({data:{status:'closed'}}))
 const previous=globalThis.EventSource
 globalThis.EventSource=class{constructor(){streams++}addEventListener(){}close(){closed++}}
 const a=connectIntraday(header.code,header.date,()=>{},()=>{},false)
 const b=connectIntraday(header.code,header.date,()=>{},()=>{},false)
 try{
   await new Promise(done=>setTimeout(done,20))
   assert.equal(streams,0)
   assert.ok(gets>=1)
 }finally{
   a.close()
   assert.equal(closed,0) // b still subscribed: transport must survive
   b.close()
   if(previous===undefined)delete globalThis.EventSource;else globalThis.EventSource=previous
 }
})

test('stream errors close the channel and reconnect with exponential backoff',async t=>{
 let streams=0,closed=0,handler=null
 const delays=[]
 t.mock.method(axios,'get',async()=>({data:{...header,version:'a',rows:[]}}))
 t.mock.method(axios,'post',async()=>({data:{status:'queued'}}))
 const realSetTimeout=globalThis.setTimeout
 t.mock.method(globalThis,'setTimeout',(fn,ms)=>{delays.push(ms);return realSetTimeout(fn,0)})
 const previous=globalThis.EventSource
 globalThis.EventSource=class{
   constructor(){streams++}
   addEventListener(){}
   set onerror(fn){handler=fn}
   close(){closed++}
 }
 const conn=connectIntraday(header.code,header.date,()=>{},()=>{},true)
 try{
   await new Promise(done=>realSetTimeout(done,10))
   assert.equal(streams,1)
   handler();await new Promise(done=>realSetTimeout(done,10))
   assert.equal(closed,1)
   handler();await new Promise(done=>realSetTimeout(done,10))
   handler();await new Promise(done=>realSetTimeout(done,10))
   handler();await new Promise(done=>realSetTimeout(done,10))
   assert.deepEqual(delays.filter(d=>d>=3000),[3000,6000,12000,30000])
 }finally{
   conn.close()
   if(previous===undefined)delete globalThis.EventSource;else globalThis.EventSource=previous
 }
})

test('live replay resumes after the last applied id, with a local poller only during disconnection',async t=>{
 const previous=globalThis.EventSource
 const channels=[],pollers=new Map()
 let nextId=0,reconnect,result
 t.mock.method(axios,'get',async()=>({data:{...header,frequency:'1m',version:'a',rows:[pt('09:31',7)]}}))
 t.mock.method(axios,'post',async()=>({data:{status:'queued'}}))
 t.mock.method(globalThis,'setInterval',(fn,ms)=>{pollers.set(++nextId,ms);return nextId})
 t.mock.method(globalThis,'clearInterval',id=>pollers.delete(id))
 t.mock.method(globalThis,'setTimeout',(fn,ms)=>{if(ms===3000)reconnect=fn;return ++nextId})
 globalThis.EventSource=class{
   constructor(url){this.url=url;channels.push(this)}
   addEventListener(name,fn){this[name]=fn}
   close(){this.closed=true}
 }
 const conn=connectIntraday(header.code,header.date,data=>{result=data},()=>{},true)
 const settle=()=>new Promise(done=>setImmediate(done))
 function delta(channel,base,version,hm){
   channel.bars({data:JSON.stringify({...header,frequency:'1m',base,version,rows:[pt(hm,8)]})})
 }
 try{
   await settle()
   assert.match(channels[0].url,/^\/api\/live\/stream\?/)
   channels[0].onopen()
   delta(channels[0],'a','b','09:32')
   channels[0].onerror()
   assert.ok(channels[0].closed && [...pollers.values()].includes(5000))
   reconnect()
   await settle()
   assert.match(channels[1].url,/since=b/)
   channels[1].onopen()
   assert.ok(![...pollers.values()].includes(5000))
   delta(channels[1],'b','c','09:33')
   assert.equal(result.rows.length,3)
   assert.equal(result.version,'c')
 }finally{
   conn.close()
   if(previous===undefined)delete globalThis.EventSource;else globalThis.EventSource=previous
 }
 assert.equal(pollers.size,0)
})
