import test from 'node:test'
import assert from 'node:assert/strict'
import {candleDetails,candleTooltip,chartVolumes,minuteTurnover} from './candleDetails.js'
test('daily candle details use its previous close, including amplitude',()=>{
 const d=candleDetails({o:10,c:11,h:12,l:9,pc:10,v:0,a:0,turnover_rate:0})
 assert.equal(d.pct,10);assert.equal(d.change,1);assert.equal(d.amplitude,30)
 assert.equal(d.volume,0);assert.equal(d.turnover,0)
})
test('OHLC remains available without volume, previous close or turnover',()=>{
 const b={o:10,c:9,h:11,l:8},d=candleDetails(b)
 assert.equal(d.close,9);assert.equal(d.pct,null);assert.equal(d.amplitude,null)
 assert.equal(d.volume,null);assert.equal(d.turnover,null)
 assert.match(candleTooltip(b),/开盘  10.00/);assert.match(candleTooltip(b),/涨跌幅  —/)
})
test('invalid previous close cannot produce infinity or a fabricated daily return',()=>{
 for(const pc of [0,null,'',NaN,Infinity,-1])assert.equal(candleDetails({c:10,pc}).pct,null)
 assert.equal(candleDetails({pc:'10',c:'9'}).pct,-10)
})

test('sampled 600198 counter never shares the volume axis with independently verified lots',()=>{
 const sampled={t:'2026-12-10 09:40:00',o:8.55,h:8.55,l:8.49,c:8.53,v:21.28,a:179799909,volume_basis:'sampled_counter'}
 const verified={v:212800,volume_basis:'native_lots'}
 const volumes=chartVolumes([sampled,verified])
 assert.equal(volumes.get(sampled).value,null)
 assert.equal(volumes.get(verified).value,212800)
 assert.match(candleTooltip(sampled,volumes.get(sampled)),/收盘  8.53/)
 assert.match(candleTooltip(sampled,volumes.get(sampled)),/成交量  —（单位未核实）/)
 assert.match(candleTooltip(verified,volumes.get(verified)),/成交量  21.28万手/)
 const independentlyMatched={...sampled,native_lots_verified:true,native_volume:212760,native_evidence_id:19,native_volume_source:'kline_history'}
 assert.equal(chartVolumes([independentlyMatched]).get(independentlyMatched).value,212760)
})

test('legacy volumes retain one source scale; incompatible inputs never create numeric bars',()=>{
 const raw={source:'历史日线',v:10000},empty={source:'历史日线',v:null},zero={source:'历史日线',v:0}
 const single=chartVolumes([raw,empty,zero])
 assert.equal(single.get(raw).value,10000);assert.equal(single.get(empty).value,null);assert.equal(single.get(zero).value,0)
 assert.match(candleTooltip(raw,single.get(raw)),/1.00万（源单位）/)
 const mixed={volume_basis:'mixed_unverified',v:12},lots={volume_unit:'手',v:157}
 const many=chartVolumes([raw,mixed,lots])
 assert.equal(many.get(raw).value,null);assert.equal(many.get(mixed).value,null);assert.equal(many.get(lots).value,157)
 const legacyNative={source:'量脉原生5分钟',v:250}
 assert.equal(chartVolumes([legacyNative]).get(legacyNative).value,250)
})

test('a snapshot counter difference already expressed in lots is shown as estimated',()=>{
 const bar={t:'2026-12-15 09:42:00',c:11.97,o:null,h:null,l:null,v:8400,a:10047372.71,
           source:'market_snapshot_all',volume_basis:'sampled_counter_lots'}
 const verified={volume_basis:'native_lots',v:1000}
 const volumes=chartVolumes([bar,verified])
 assert.deepEqual(volumes.get(bar),{value:8400,unit:'手',estimated:true})
 assert.match(candleTooltip(bar,volumes.get(bar)),/成交量  8400.00手（快照差分）/)
 assert.equal(volumes.get(verified).unit,'手')
 // the same shape without the identified scale stays unknown
 const plain={...bar,volume_basis:'sampled_counter'}
 assert.equal(chartVolumes([plain]).get(plain).value,null)
})

test('verified Liangmai minute turnover distinguishes lots from shares and ten-thousand lots',()=>{
 const native={t:'2026-12-10 09:40:00',o:8.19,h:8.68,l:8.19,c:8.64,v:265909,a:225511071,
               source:'量脉原生5分钟',complete:true}
 const known={volume_basis:'native_lots',v:1000}
 const value=bar=>chartVolumes([known,bar]).get(bar)
 assert.equal(value(native).value,265909)
 assert.equal(value(native).unit,'手')
 assert.match(candleTooltip(native,value(native)),/26.59万手/)
 for(const evidence of [
   {a:native.a/100}, {v:native.v/10000}, {a:null}, {a:Infinity}, {l:9},
   {a:100,v:1,l:.01,h:100,o:2,c:7}, {native_lots_verified:false},
   {source:'daily'}, {source:'不明'}, {source:'wb_market_minute'},
   {source:'量脉原生60分钟',complete:false}, {a:21*100*10.3,v:21,o:10,h:10,l:10,c:10}
 ])assert.equal(value({...native,...evidence}).value,null,JSON.stringify(evidence))
})
test('verified yuan and ambiguous zero-lot prints stay separate on minute charts',()=>{
 const bar={turnover_evidence:'rounded_lots',reported_lots:0,candidate_shares:19,a:357,v:null}
 const text=minuteTurnover(bar)
 assert.match(text,/357.00元/)
 assert.match(text,/股数未核实/)
 assert.doesNotMatch(text,/19股|成交量 0/)
 assert.equal(chartVolumes([bar]).get(bar).value,null)
 assert.match(minuteTurnover({a:0,v:0,volume_unit:'手',turnover_evidence:'zero_pair'}),/0.00手/)
 assert.match(minuteTurnover({a:1230,v:1,volume_unit:'手',turnover_evidence:'bucket'}),/五分钟核对/)
})
