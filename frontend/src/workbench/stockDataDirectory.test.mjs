import test from 'node:test'
import assert from 'node:assert/strict'
import {defaultQuery,stockEndpoints} from './stockDataDirectory.js'
test('stock detail uses its symbol and selected session for minute data',()=>{
 const item={api:'kline_vip_history',params:['full_code','interval','cq','st','et','lt'].map(name=>({name})),sample_params:{full_code:'600519',interval:'d'}}
 assert.deepEqual(defaultQuery(item,'600198','2026-12-08',new Date('2026-12-11T01:45:00Z')),{full_code:'600198.SH',interval:'1',cq:'n',st:'20261208140000',et:'20261208150000',lt:60})
 assert.equal(defaultQuery(item).full_code,'600519')
})
test('only verified endpoints for the selected board are offered',()=>{
 const catalog=['market_hk_five','market_bj_five','market_five','lhb_stock_trader_records'].map(api=>({api,params:[]}))
 assert.deepEqual(stockEndpoints(catalog,'920002','盘口与分时').map(x=>x.api),['market_bj_five'])
 assert.deepEqual(stockEndpoints(catalog,'600198','盘口与分时').map(x=>x.api),['market_five'])
 assert.deepEqual(stockEndpoints(catalog,'600198','资金与复盘').map(x=>x.api),['lhb_stock_trader_records'])
})
import {bookLevels} from './stockDataDirectory.js'
test('empty side at upper limit does not display a zero-price sell offer',()=>{
 const zeros=Array(5).fill(0)
 const levels=bookLevels({pb:[8.26,8.25,8.24,8.23,8.22],vb:[300,10,2,3,4],ps:zeros,vs:zeros})
 assert.deepEqual(levels[0],{bid:'8.26',bidSize:'300',ask:'—',askSize:'0'})
 assert.equal(bookLevels({pb:zeros}),null)
})

test('market-wide historical interfaces use the selected day without a stock code',()=>{
  const item={api:'lhb_daily',params:[{name:'trade_date'}],sample_params:{trade_date:'2026-12-09'}}
  assert.equal(defaultQuery(item,undefined,'2026-12-07').trade_date,'2026-12-07')
})

test('minute requests respect Shanghai trading hours and wire limit',()=>{
 const item={api:'kline_vip_history',params:[{name:'full_code'}]}
 for (const [time,start,end] of [['01:45','093000','094500'],['04:10','103000','113000'],['05:10','130000','131000']]){
   const p=defaultQuery(item,'920001','2026-12-11',new Date('2026-12-11T'+time+':00Z'))
   assert.deepEqual([p.full_code,p.st.slice(8),p.et.slice(8),p.lt],['920001.BJ',start,end,60])
 }
})
test('per-stock financials pick the correct board and never substitute a fund or index',()=>{
 const items=['finance_income_statement','finance_bj_income_statement','corp_top10_holders','fund_stock_holding','idx_realtime'].map(api=>({api,params:[{name:'full_code'}]}))
 assert.deepEqual(stockEndpoints(items,'000001','财报与持仓').map(i=>i.api),['finance_income_statement','corp_top10_holders'])
 assert.deepEqual(stockEndpoints(items,'920001','财报与持仓').map(i=>i.api),['finance_bj_income_statement','corp_top10_holders'])
})
import {inWorkflow} from './stockDataDirectory.js'
test('workflow filters expose auction, live, review and screening queries plus the full catalog',()=>{
 for(const [api,workflow] of [['auction_morning_grab_amount','盘前竞价'],['flow_sector_map','盘中跟踪'],['lhb_daily','盘后复盘'],['corp_fund_holdings','选股研究'],['bond_list','全部接口']]) assert.equal(inWorkflow(api,workflow),true)
 assert.equal(inWorkflow('bond_quote','盘前竞价'),false)
})

import {researchHighlights} from './stockDataDirectory.js'
test('financial highlights choose a disclosed period and preserve zero and loss values',()=>{
 const rows=[{plrq:'2026-12-12',jzrq:'2026-12-10',yyzsr:30},{plrq:'2026-10-30',jzrq:'2026-09-30',yyzsr:0,jlr:-6}]
 const h=researchHighlights('finance_bj_income_statement',rows,'2026-12-11')
 assert.deepEqual(h.fields.map(m=>m.value),[0,-6])
 assert.equal(h.period,'2026-09-30')
 assert.equal(researchHighlights('finance_income_statement',rows,'2026-09-15'),null)
 const factors=researchHighlights('factors_valuation',[{trade_date:'20261210',factors:{pe_ttm:12,pb:null,ps_ttm:' '}}],'2026-12-11')
 assert.deepEqual(factors.fields.map(m=>m.value),[12])
})

test('limit-up structure and auction volume highlights read the latest dated row up to the day', () => {
  const rows=[
    {t:'2026-12-04',su:1796348272000,bu:1,ua:522709370,dr:1,vr:7.43,fr:0.467,sc:1},
    {t:'2026-12-15',su:1797300545000,bu:0,ua:429559472,dr:1,vr:11.14697,fr:1.095938,sc:1},
    {t:'2026-12-16',su:0,bu:0,ua:0,dr:0,vr:0,fr:0,sc:1},
  ]
  const h=researchHighlights('market_limit_perf',rows,'2026-12-15')
  assert.equal(h.at,'2026-12-15'); assert.equal(h.kind,'最近一次触板')
  const byKey=Object.fromEntries(h.fields.map(f=>[f.key,f.value]))
  assert.equal(byKey.dr,'涨停'); assert.equal(byKey.sc,1); assert.equal(byKey.bu,0)
  assert.equal(byKey.su,'10:09'); assert.equal(byKey.ua,'4.30 亿')
  // No limit event on or before the chosen day -> no card, never a fabricated row.
  assert.equal(researchHighlights('market_limit_perf',[{t:'2026-12-16',dr:0,su:0}],'2026-12-15'),null)
  const a=researchHighlights('auction_limit_perf',[{t:'2026-12-15',ov:4468,cv:1818,fv:148,bp:0.942},{t:'2026-12-16',ov:27525,cv:0,fv:0,bp:5.275}],'2026-12-15')
  assert.equal(a.at,'2026-12-15')
  assert.deepEqual(a.fields.map(f=>f.value),[4468,1818,148,0.942])
})
