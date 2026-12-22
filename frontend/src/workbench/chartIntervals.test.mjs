import test from 'node:test'
import assert from 'node:assert/strict'
import {calendarFrame,intervalFrame,requestPeriod} from './chartIntervals.js'
import {fillAxis,plotData} from './chartPeriods.js'
import {chartVolumes,candleTooltip} from './candleDetails.js'

const day='2026-12-11',prior='2026-12-10'
const t=(hm,d=day)=>d+' '+hm+':00'
function bars(d=day){
  return [570,780].flatMap(start=>Array.from({length:24},(_,i)=>{
    const n=start+5*(i+1)
    const time=[Math.floor(n/60),n%60].map(x=>String(x).padStart(2,'0')).join(':')
    return {t:t(time,d),o:10+i,c:11+i,h:12+i,l:9+i,pc:9+i,v:10+i,a:1000+i,
      complete:true,source:'本地原生1分钟合成',input_sources:['kline_vip_history'],volume_basis:'native_lots'}
  }))
}
const frame=(items,extra={})=>({status:'ready',trade_days:[day],items,cutoff:day+'T15:00:00+08:00',...extra})

test('15m and 30m reuse 5m only and preserve source, OHLC and confirmed turnover',()=>{
  const input=frame(bars().reverse())
  assert.equal(requestPeriod('15m'),'5m')
  assert.equal(requestPeriod('30m'),'5m')
  assert.equal(requestPeriod('1h'),'1h')
  assert.equal(intervalFrame(input,'5m',day),input)
  const output=intervalFrame(input,'15m',day)
  assert.equal(output.items.length,16)
  assert.equal(output.gaps.count,0)
  const b=output.items[0]
  assert.deepEqual([b.o,b.h,b.l,b.c,b.pc,b.v,b.a,b.t],[10,14,9,13,9,33,3003,t('09:45')])
  assert.deepEqual(b.input_sources,['本地原生1分钟合成','kline_vip_history'])
  assert.equal(input.items[0].t,t('15:00'))
  const thirty=intervalFrame(input,'30m',day)
  assert.equal(thirty.items.length,8)
  assert.deepEqual(thirty.items.map(b=>b.t.slice(11,16)),
    ['10:00','10:30','11:00','11:30','13:30','14:00','14:30','15:00'])
})

test('missing inputs, incomplete and duplicate 5m never borrow from adjacent windows or sessions',()=>{
  const input=[...bars(prior).slice(0,-1),...bars().slice(1)]
  input.push({...input.at(-1)})
  Object.assign(input.find(b=>b.t===t('11:30')),{quality:'gappy'})
  Object.assign(input.find(b=>b.t===t('13:05')),{complete:false})
  const data=intervalFrame(frame(input,{trade_days:[prior,day]}),'30m',day)
  assert.equal(data.items.length,11)
  assert.deepEqual(data.missing_times,[t('15:00',prior),t('10:00'),t('11:30'),t('13:30'),t('15:00')])
  assert.deepEqual(data.missing_inputs[t('13:30')],[t('13:05')])
  const model=plotData(data,'30m')
  assert.ok(model.dates.includes(t('13:30')))
  assert.ok(!model.bars.has(t('13:30')))
  assert.equal(fillAxis({at:t('13:23')},'30m',model),null)
  assert.equal(fillAxis({at:t('13:31')},'30m',model),t('14:00'))
})

test('an unfinished interval is not a gap and later rows cannot cross the cutoff',()=>{
  const data=intervalFrame(frame(bars(),{cutoff:day+'T10:14:59+08:00'}),'15m',day)
  assert.equal(data.items.length,2)
  assert.equal(data.gaps.count,0)
  const f=intervalFrame(frame(bars(),{gaps:{missing_times:[t('10:05')]}}),'15m',day)
  assert.deepEqual(f.missing_inputs[t('10:15')],[t('10:05')])
  const chart=plotData(f,'15m')
  assert.equal(fillAxis({at:t('09:45')},'15m',chart),t('09:45'))
  assert.equal(fillAxis({at:day+' 09:45:00.001'},'15m',chart),t('10:00'))
  assert.equal(fillAxis({at:t('10:05')},'15m',chart),null)
  assert.equal(fillAxis({at:t('13:00')},'15m',chart),t('13:15'))
})

test('unverified volume scales and missing amounts are not silently summed',()=>{
  const rows=bars()
  rows[1]={...rows[1],volume_basis:'sampled_counter',a:null,source:'wb_market_minute'}
  const out=intervalFrame(frame(rows),'15m',day)
  assert.equal(out.items[0].v,null)
  assert.equal(out.items[0].a,null)
  assert.equal(out.items[0].c,13)
  assert.ok(out.items[0].input_sources.includes('wb_market_minute'))
})

test('15m and 30m keep verified snapshot lots visible and marked as estimates',()=>{
  for(const period of ['15m','30m']){
    const rows=bars()
    Object.assign(rows[1],{volume_basis:'sampled_counter_lots',source:'wb_market_minute',
      counter_source:'market_snapshot_youzi',price_kind:'sampled_quote_ohlc'})
    const [mixed,native]=intervalFrame(frame(rows),period,day).items
    const volume=chartVolumes([mixed,native])
    assert.deepEqual(volume.get(mixed),{value:period==='15m'?33:75,unit:'手',estimated:true})
    assert.match(candleTooltip(mixed),/手（快照差分）/)
    assert.doesNotMatch(candleTooltip(native),/快照差分/)
    Object.assign(rows[0],{volume_basis:'sampled_counter',source:'wb_market_minute'})
    const unknown=intervalFrame(frame(rows),period,day).items[0]
    assert.equal(unknown.v,null)
    assert.equal(unknown.volume_basis,'mixed_unverified')
    assert.match(candleTooltip(unknown),/单位未核实/)
  }
})

test('a pending closing auction cannot finish a 15m or 30m candle',()=>{
  for(const period of ['15m','30m']){
    const rows=bars()
    const end=t('15:00')
    Object.assign(rows.at(-1),{source:'wb_market_minute',closing_pending:true,
      complete:false,partial:true,source_at:t('14:59')})
    const pending=intervalFrame(frame(rows),period,day)
    assert.equal(pending.closing_pending,true)
    assert.equal(pending.status,'partial')
    assert.deepEqual(pending.missing_inputs[end],[end])
    assert.ok(!pending.items.some(row=>row.t===end))
    assert.equal(intervalFrame(frame(rows,{cutoff:t('14:59')}),period,day).closing_pending,false)
    // Even a contradictory completeness flag cannot override a pending close.
    Object.assign(rows.at(-1),{complete:true,partial:false})
    assert.equal(intervalFrame(frame(rows),period,day).gaps.count,1)
    rows[rows.length-1]=bars().at(-1)
    const confirmed=intervalFrame(frame(rows),period,day)
    assert.equal(confirmed.closing_pending,false)
    assert.equal(confirmed.items.at(-1).t,end)
    assert.equal(confirmed.gaps.count,0)
  }
})

test('calendar latest stays intact, asof includes the selected close, signal excludes the whole day',()=>{
  const series={items:[{t:prior},{t:day},{t:'2026-12-14'}],forming:{t:'2026-12-15'}}
  assert.equal(calendarFrame(series,'latest',day),series)
  const asof=calendarFrame(series,'asof',day)
  assert.deepEqual(asof.items,[{t:prior},{t:day}])
  assert.equal(asof.forming,null)
  assert.equal(asof.end,day)
  assert.deepEqual(calendarFrame(series,'signal',day).items,[{t:prior}])
})
