import test from 'node:test'
import assert from 'node:assert/strict'
import {tradesBySymbol} from './tradeSummary.js'
import {pctPoint} from './displayText.js'
import {reviewEvidence,lastSource} from './system/reviewEvidence.js'

const day='2026-12-10'
const fills=[
 {code:'000555',name:'神州信息',side:'sell',price:14,shares:700,pnl:381.63,at:day+'T09:31:05+08:00',quote_at:day+' 09:31:03'},
 {code:'000555',name:'神州信息',side:'sell',shares:700,pnl:731.10,at:'2026-12-09 09:37:06'},
 {code:'000555',name:'神州信息',side:'buy',shares:1400,at:'2026-12-08 10:02:03'},
]
test('cumulative exits preserve originals, round cents and honor review date',()=>{
 const [all]=tradesBySymbol(fills,day),[before]=tradesBySymbol(fills,'2026-12-09')
 assert.deepEqual([all.bought,all.sold,all.realized,all.remaining,all.fills.length],[1400,1400,1112.73,0,3])
 assert.deepEqual([before.remaining,before.realized,before.fills.length],[700,731.1,2])
 assert.equal(tradesBySymbol([{...fills[0],pnl:null}],day)[0].realized,null)
 assert.equal(pctPoint(54.5),'54.5%')
 assert.equal(pctPoint(0),'0.0%')
 assert.equal(pctPoint(null),'—')
})
test('automatic review requires dated, independently reconcilable evidence',()=>{
 const account={ready:true,quality_day:day,orders:fills}
 const daily={day, asof:day+' 15:01:00',buys:0,sells:1,cash:500,equity:500,market_value:0,positions:0,
  stale_codes:[],pause_basis:'none',pause_ratio_actual:.02,realized_pnl:381.63}
 const model={daily,orders:[fills[0]],market:{detailCount:2,total:2,through:day+' 14:59:00',unavailable:1}}
 assert.ok(Object.values(reviewEvidence(day,account,model)).every(r=>r.verified && r.at))
 assert.ok(!reviewEvidence(day,account,{...model,orders:[]}).fills.verified)
 assert.ok(!reviewEvidence(day,account,{...model,daily:{...daily,realized_pnl:999}}).outcomes.verified)
 assert.ok(!reviewEvidence(day,account,{...model,daily:{...daily,positions:1}}).risk.verified)
 assert.ok(!reviewEvidence(day,account,{...model,market:{...model.market,detailCount:1}}).quotes.verified)
 assert.ok(!Object.values(reviewEvidence('2026-12-08',account,model)).some(x=>x.verified))
})
test('source timestamps stay in their own session and never use the read clock',()=>{
 const wrong={day,source_at:'2026-12-11 09:29:01',as_of:'2026-12-11 15:00:01'}
 assert.equal(lastSource(day,wrong),undefined)
 const daily={day,valuation_checks:{'15:00':{x:{bar_at:day+' 15:00:00'}}}}
 assert.deepEqual(lastSource(day,wrong,daily),[day+' 15:00:00','持仓分钟线'])
})
