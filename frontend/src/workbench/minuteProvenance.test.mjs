import test from 'node:test'
import assert from 'node:assert/strict'
import {minuteTip,minuteOverlay,displayedEvidence} from './minuteProvenance.js'

test('the fill tooltip uses actual source time and lag, never a native backfill price',()=>{
  const point=(m,quality)=>({minute:'2026-12-10T11:'+m+':00+08:00',
    source_at:'2026-12-10T11:14:01+08:00',repeat_lag_seconds:299,price:8,quality,bucket:'2026-12-10 11:20:00'})
  const rows=[point('18','repeat'),point('19','repeat'),point('20','backfill'),point('22','repeat')]
  const o=minuteOverlay({points:rows})
  assert.deepEqual(o.runs.map(x=>x.length),[2,1])
  assert.match(minuteTip(rows),/重复填充，源时间 11:14:01，滞后 5.0 分钟/)
  assert.doesNotMatch(minuteTip([rows[2]]),/重复填充/)
})

test('两条公开补洞腿按 fill_source 分组标注，不混成一条',()=>{
  const fill=(m,src)=>({minute:'2026-12-18T'+m+':00+08:00',source_at:'2026-12-18T'+m+':00+08:00',
    repeat_lag_seconds:0,price:12.3,quality:'backfill',public_fill:true,fill_source:src,bucket:'2026-12-18 10:00:00'})
  const rows=[fill('09:32','youzi_xmin_1m'),fill('09:33','youzi_xmin_1m'),fill('09:34','sina_kline_1m')]
  const tip=minuteTip(rows)
  assert.match(tip,/柚子1分钟补洞 2 条（单分钟量），末条源时间 09:33:00/)
  assert.match(tip,/公开1分钟补洞 1 条（单分钟量），末条源时间 09:34:00/)
  // 原生盘后补齐仍单独一段，不与公开腿混算
  const native={...fill('09:35',null),public_fill:false}
  assert.match(minuteTip([native]),/盘后原生分钟补齐 1 条/)
  assert.doesNotMatch(minuteTip([native]),/补洞/)
  // 未知 fill_source 回落「公开」
  assert.match(minuteTip([fill('09:36','other_leg')]),/公开1分钟补洞 1 条/)
})

test('分时轴按 trend_key 逐点对齐（截到分钟与轴同格式），5分钟轴仍按 bucket',()=>{
  const p=(hm,key)=>({minute:'2026-12-18T'+hm+':00+08:00',source_at:'2026-12-18T'+hm+':00+08:00',
    repeat_lag_seconds:0,price:12.3,quality:'backfill',public_fill:true,fill_source:'youzi_xmin_1m',
    bucket:'2026-12-18 10:00:00',trend_key:'2026-12-18 '+hm+':00'})
  const rows=[p('09:32'),p('09:33')]
  const trend=minuteOverlay({points:rows},true)
  // 分时轴 dates 是 'YYYY-MM-DD HH:MM'（无秒）——键必须同格式才能命中虚线桥/tooltip
  assert.deepEqual([...trend.buckets.keys()],['2026-12-18 09:32','2026-12-18 09:33'])
  assert.equal(trend.buckets.get('2026-12-18 09:32').length,1)
  const five=minuteOverlay({points:rows})
  assert.deepEqual([...five.buckets.keys()],['2026-12-18 10:00:00'])
  assert.equal(five.buckets.get('2026-12-18 10:00:00').length,2)
  // 缺 trend_key 的旧证据回落 bucket（同样截到分钟），不丢标注
  const legacy=[{...rows[0],trend_key:undefined}]
  assert.deepEqual([...minuteOverlay({points:legacy},true).buckets.keys()],['2026-12-18 10:00'])
})

test('actual candles suppress the raw carry overlay without erasing its evidence',()=>{
  const times=['10:24','10:25','10:26']
  const points=times.map((t,i)=>({quality:'repeat',price:13,minute:'2026-12-21T'+t+':00+08:00',
    trend_key:'2026-12-21 '+t+':00',bucket:'2026-12-21 '+(i?'10:30':'10:25')+':00'}))
  const raw={points,holes:[{start:points[0].minute,end:points[2].minute,minutes:3}]}
  const bars=new Map([[points[1].bucket,{c:12,source:'柚子1分钟合成',complete:true}]])
  const partial=displayedEvidence(raw,bars)
  assert.equal(partial.holes[0].minutes,1)
  assert.equal(raw.holes[0].minutes,3)
  assert.match(minuteTip([partial.points[1]]),/图取自 柚子/)
  assert.equal(minuteOverlay(partial).runs[0].length,1)
  bars.set(points[0].bucket,{c:12,complete:true,quality:'gappy'})
  assert.equal(displayedEvidence(raw,bars).holes.length,1)
  bars.set(points[0].bucket,{c:12,complete:true,source:'量脉原生5分钟'})
  const fixed=displayedEvidence(raw,bars)
  assert.deepEqual(fixed.holes,[])
  assert.deepEqual(minuteOverlay(fixed).runs,[])
  const trend=displayedEvidence(raw,new Map([[points[1].trend_key.slice(0,16),{c:10}]]),true)
  assert.deepEqual(trend.holes.map(h=>h.minutes),[1,1])
})
