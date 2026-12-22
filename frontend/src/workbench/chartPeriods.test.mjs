import test from 'node:test'
import assert from 'node:assert/strict'
import * as echarts from 'echarts/core'
import {CandlestickChart} from 'echarts/charts'
import {GridComponent} from 'echarts/components'
import {SVGRenderer} from 'echarts/renderers'
import {fillAxis,plotData,priceSeries} from './chartPeriods.js'

const first='2026-12-07',second='2026-12-08'
const bar=(t,extra={})=>({t,o:10,c:11,h:12,l:9,v:20,a:210,...extra})
const row=(time,extra={})=>({...bar(first+' '+time),time,...extra})
const fill=(day,hm)=>({at:day+'T'+hm+'+08:00'})
const live=(day,previous_session,extra={})=>({day,previous_session,state:'fresh',
  quote_at:day+'T10:02:03+08:00',open:11,price:13,high:14,low:10.5,prev_close:11,...extra})

test('mixed minute sessions use equal widths and real five-minute OHLCV with gaps',()=>{
  const raw=Array.from({length:16},(_,i)=>row('09:'+String(30+i),{c:10+i,h:11+i,o:10+i,l:9+i}))
  raw.splice(8,1)
  const result=plotData({days:[
    {day:first,items:raw,interval:1,volume_unit:'手',previous_close:9.6},
    {day:second,items:[row('09:35')],interval:5,volume_unit:null,previous_close:9.2}
  ]},'five')
  assert.equal(result.dates.length,96)
  assert.equal(result.dates[47],first+' 15:00')
  assert.equal(result.dates[48],second+' 09:35')
  const b=result.bars.get(first+' 09:35')
  assert.deepEqual([b.o,b.h,b.l,b.c,b.v,b.a,b.interval,b.volume_unit],[10,16,9,15,120,1260,5,'手'])
  assert.ok(!result.bars.has(first+' 09:40'))
  assert.equal(fillAxis(fill(first,'09:38:02'),'five',result),null)
  assert.equal(fillAxis(fill(first,'09:45:00'),'five',result),first+' 09:45')
  assert.ok(!result.bars.has(second+' 09:40'))
  assert.equal(result.bars.get(second+' 09:35').volume_unit,null)
})

test('native 1m sessions preserve the opening print and do not bridge lunch',()=>{
  const m=plotData({days:[{day:first,interval:1,items:[row('09:30'),row('09:31'),row('13:01')]},
    {day:second,interval:1,items:[]}]},'five')
  assert.equal(m.dates.length,482)
  assert.equal(fillAxis(fill(first,'09:30:00'),'five',m),first+' 09:30')
  assert.equal(fillAxis(fill(first,'09:30:00.001'),'five',m),first+' 09:31')
  assert.equal(fillAxis(fill(first,'13:00:00'),'five',m),first+' 13:01')
  assert.equal(fillAxis(fill(first,'11:30:00.01'),'five',m),null)
  assert.equal(fillAxis(fill(second,'09:30:00'),'five',m),null)
})

test('completed 5-minute markers are end inclusive; unfinished 1h/4h exclude later fills',()=>{
  let m=plotData({items:[bar(first+' 09:35:00'),bar(first+' 09:40:00')]},'5m')
  assert.equal(fillAxis(fill(first,'09:35:00'),'5m',m),first+' 09:35:00')
  assert.equal(fillAxis(fill(first,'09:35:00.001'),'5m',m),first+' 09:40:00')
  for(const period of ['1h','4h']){
    const forming=bar(first+' 13:20:00',{asof:first+' 13:20:00',scheduled_end:first+(period==='1h'?' 14:00:00':' 15:00:00')})
    m=plotData({items:[],forming},period)
    assert.equal(fillAxis(fill(first,'13:14:59'),period,m),forming.t)
    assert.equal(fillAxis(fill(first,'13:20:00.000001'),period,m),null)
    assert.equal(fillAxis(fill(first,'11:55:00'),period,m),null)
    assert.equal(fillAxis(fill(first,'11:30:00'),period,m),period==='4h'?forming.t:null)
  }
})

test('valid same-period quote combines OHLC without changing prior history or claiming final volume',()=>{
  for(const period of ['week','month','year']){
    const history=bar(first,{sessions:3,first_trade_date:'2026-12-01'})
    const source=Object.freeze([Object.freeze(history)])
    const m=plotData({items:source,view:'latest'},period,live(second,first),second,second)
    const b=m.bars.get(second)
    assert.deepEqual([b.o,b.h,b.l,b.c,b.v,b.a,b.sessions,b.provisional],[10,14,9,13,null,null,4,true])
    assert.equal(fillAxis(fill(second,'10:02:03'),period,m),second)
    assert.equal(fillAxis(fill(second,'10:02:03.01'),period,m),null)
    assert.equal(history.t,first)
  }
})

test('new calendar period starts its own candle; ISO weeks can cross calendar years',()=>{
  const prev='2024-12-31',newDay='2025-01-02'
  for(const period of ['year','month']){
    const m=plotData({items:[bar(prev)]},period,live(newDay,prev),newDay,newDay)
    assert.equal(m.bars.size,2)
    const b=m.bars.get(newDay)
    assert.deepEqual([b.o,b.c,b.pc,b.first_trade_date],[11,13,11,newDay])
    assert.equal(fillAxis(fill(prev,'10:00:00'),period,m),prev)
  }
  const cross=plotData({items:[bar(prev)]},'week',live(newDay,prev),newDay,newDay)
  assert.equal(cross.bars.size,1)
  assert.equal(cross.bars.get(newDay).period_start,'2024-12-30')
  const monday='2025-01-06',friday='2025-01-03'
  assert.equal(plotData({items:[bar(friday)]},'week',live(monday,friday),monday,monday).bars.size,2)
})

test('daily and calendar forming marks require matching date, previous session and adjusted close',()=>{
  for(const period of ['day','week','month','year']){
    for(const [quote,view,today] of [
      [live(second,first),'signal',second],[live(second,first),'latest','2026-12-09'],
      [live(second,first,{prev_close:12}),'latest',second],
      [live(second,'2026-12-06'),'latest',second],
      [live(second,first,{quote_at:first+'T10:02:03+08:00'}),'latest',second]
    ]){
      const m=plotData({items:[bar(first)],view},period,quote,second,today)
      assert.deepEqual([...m.bars.keys()],[first])
    }
  }
  const m=plotData({items:[bar(first)]},'day',live(second,first),second,second)
  assert.equal(fillAxis(fill(second,'10:02:03'),'day',m),second)
  assert.equal(fillAxis(fill(second,'10:02:04'),'day',m),null)
})

test('prior completed candles are display-only and displace a different day’s unfinished bar',()=>{
  const old=bar(first+' 15:00:00',{complete:true})
  const forming=bar(second+' 10:00:00',{complete:false})
  const response={items:[],forming,missing_times:[second+' 10:30:00'],
    display_history:{day:first,display_only:true,items:[old]}}
  for(const period of ['1h','4h']){
    const chart=plotData(response,period,null,second)
    assert.deepEqual(chart.dates,[old.t])
    assert.equal(fillAxis(fill(second,'09:35:00'),period,chart),null)
    const ready=plotData({...response,items:[bar(second+' 10:30:00')]},period,null,second)
    assert.equal(ready.bars.has(old.t),false)
  }
})

test('five-day chart keeps prices but cannot add an unverified snapshot counter to native lots',()=>{
 const items=Array.from({length:6},(_,i)=>row('09:'+String(30+i),{volume_basis:'native_lots'}))
 items[2]={...items[2],volume_basis:'sampled_counter',source:'wb_market_minute',v:21.28}
 const result=plotData({days:[{day:first,items,interval:1,volume_unit:'手'},{day:second,items:[],interval:5}]},'five')
 const b=result.bars.get(first+' 09:35')
 assert.equal(b.c,11)
 assert.equal(b.v,null)
 assert.equal(b.volume_basis,'mixed_unverified')
})

test('a missing five-minute candle keeps its real axis slot and renders its neighbors in ECharts',()=>{
  const a=bar(first+' 09:35:00'),b=bar(first+' 09:45:00',{o:12,c:13,h:14,l:11})
  const missing=first+' 09:40:00'
  const model=plotData({items:[a,b],missing_times:[missing]},'5m',null,first)
  const rows=model.dates.map(t=>model.bars.get(t))
  assert.deepEqual(priceSeries(rows,true),[11,null,13])
  echarts.use([SVGRenderer,GridComponent,CandlestickChart])
  const chart=echarts.init(null,null,{renderer:'svg',ssr:true,width:600,height:300})
  try{
    chart.setOption({animation:false,xAxis:{type:'category',data:model.dates},yAxis:{scale:true},
      series:[{type:'candlestick',data:priceSeries(rows,false)}]})
    const data=chart.getModel().getSeriesByIndex(0).getData()
    assert.equal(data.count(),3)
    assert.equal(data.get('close',0),11)
    for(const field of ['open','close','lowest','highest'])assert.ok(Number.isNaN(data.get(field,1)))
    assert.equal(data.get('close',2),13)
    assert.match(chart.renderToSVGString(),/<path/)
  }finally{chart.dispose()}
})

test('an in-session 4h forming candle takes priority over archived context and has a genuinely dashed outline',()=>{
 const time=second+' 10:30:00'
 const current=bar(time,{complete:false,asof:time,scheduled_end:second+' 15:00:00'})
 const history={day:first,display_only:true,items:[bar(first+' 15:00:00',{complete:true})]}
 const body={items:[],forming:current,display_history:history}
 const model=plotData(body,'4h',null,second)
 assert.deepEqual([...model.bars.keys()],[time])
 assert.equal(body.items.length,0)
 assert.equal(model.bars.get(time).complete,false)
 assert.equal(fillAxis(fill(second,'10:31:00'),'4h',model),null)
 const data=priceSeries([...model.bars.values()],false,'4h')
 echarts.use([SVGRenderer,GridComponent,CandlestickChart])
 const chart=echarts.init(null,null,{renderer:'svg',ssr:true,width:600,height:300})
 try{
   chart.setOption({animation:false,xAxis:{type:'category',data:[time]},yAxis:{scale:true},
     series:[{type:'candlestick',itemStyle:{borderColor:'red',borderColor0:'green'},data}]})
   const style=chart.getModel().getSeriesByIndex(0).getData().getItemVisual(0,'style')
   assert.equal(style.lineDash,'dashed')
   assert.match(chart.renderToSVGString(),/stroke-dasharray=/)
 }finally{chart.dispose()}
})

test('five-day view retains even a sparse minute session when other days are missing or coarser',()=>{
 const response={status:'partial',available_from:first,days:[
   {day:first,interval:1,items:[row('09:32')]},{day:second,interval:5,items:[]}]}
 assert.equal(plotData(response,'five').bars.has(first+' 09:32'),true)
 response.days[1].items=[row('09:35')]
 const chart=plotData(response,'five')
 assert.deepEqual([...chart.bars.keys()],[first+' 09:32',second+' 09:35'])
 assert.equal(chart.bars.get(second+' 09:35').interval,5)
})

test('复权历史允许已标注的负价，独立档案不接入实时报价',()=>{
  const candle={t:'1998-01-05',o:-4,c:-3,l:-5,h:-2}
  const signed={items:[candle],signed_adjusted_prices:true,archive_selected:true}
  assert.equal(plotData(signed,'day',null,'1998-01-05').bars.get(candle.t).c,-3)
  assert.equal(plotData({items:[candle]},'day',null,'1998-01-05').bars.size,0)
})

test('a dated server preview is shown once, preserves its verified fields and excludes future bars on replay',()=>{
 const prior=bar(first),tail=bar(second,{complete:false,asof:second+'T11:29:58+08:00',source:'market_snapshot_all',session:'break'})
 const packet={view:'latest',items:[prior],forming:tail}
 const display=(data,anchor=second)=>plotData(data,'day',live(second,first),anchor,second)
 assert.deepEqual([...display(packet).bars.keys()],[first,second])
 assert.equal(display(packet).bars.get(second).source,tail.source)
 assert.equal(display({...packet,view:'asof'}).bars.get(second).asof,tail.asof)
 for(const changed of [{forming:null},{forming:{...tail,asof:first+'T11:30:00+08:00'}},{view:'signal'},{archive_selected:true}])
   assert.deepEqual([...display({...packet,...changed}).bars.keys()],[first])
 assert.equal(display({...packet,items:[prior,bar(second,{c:15})]}).bars.get(second).c,15)
 assert.deepEqual([...display(packet,first).bars.keys()],[first])
})
import {displayHistory} from './chartPeriods.js'
test('displayHistory accepts multi-day prior windows but rejects same-day or incomplete candles',()=>{
 const prior=t=>bar(t,{complete:true})
 const history={day:first,display_only:true,items:[prior(first+' 10:30:00'),prior(second+' 10:30:00')]}
 const day='2026-12-09'
 assert.ok(displayHistory({items:[],display_history:history},'1h',day))
 assert.equal(displayHistory({items:[prior(day+' 10:30:00')],display_history:history},'1h',day),null)
 const bad={day:first,display_only:true,items:[prior(first+' 10:30:00'),bar(second+' 10:30:00')]}
 assert.equal(displayHistory({items:[],display_history:bad},'1h',day),null)
 const same={day:day,display_only:true,items:[prior(day+' 10:30:00')]}
 assert.equal(displayHistory({items:[],display_history:same},'1h',day),null)
})

test('分时(trend)携带本地仓逐点溯源，五日分时不带',()=>{
 const prov={status:'ready',points:[{minute:'2026-12-07T09:32:00+08:00',quality:'backfill',
   public_fill:true,fill_source:'youzi_xmin_1m',bucket:'2026-12-07 09:35:00',trend_key:'2026-12-07 09:32:00'}],holes:[]}
 const data={days:[{day:first,interval:1,items:[row('09:31'),row('09:32')],expected_times:['09:31','09:32']}],minute_provenance:prov}
 const trend=plotData(data,'trend')
 assert.equal(trend.provenance,prov)
 assert.equal(plotData(data,'five').provenance,undefined)
 assert.equal(plotData({days:data.days},'trend').provenance,undefined)
})
