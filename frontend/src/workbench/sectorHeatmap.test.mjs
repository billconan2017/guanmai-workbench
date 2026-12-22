import test from 'node:test'
import assert from 'node:assert/strict'
import {industryFacts,industrySnapshot,heatLayout} from './sectorHeatmap.js'

const day='2026-12-11',feed={day,source:'wb_market_minute',classification_day:'2026-06-23',
  unit:'CNY',updated_at:day+'T14:57:25+08:00',status:'partial',
  items:[3823,1660,1181,1148,937,867,619,596,563,523,429,402].map((turnover,i)=>({
    name:'行业'+i,count:7,amount_count:7,turnover:turnover*1e8,median_change_pct:i-2,up:4
  }))}
test('only the same session and an available industry classification may provide turnover',()=>{
  for(const bad of [{day:'2026-12-10'},{unit:'万'},{status:'missing'},{classification_day:'2026-12-14'},
    {updated_at:'2026-12-10T14:57:25+08:00'}]){
    assert.deepEqual(industrySnapshot({...feed,...bad},day),[])
  }
  const rows=industrySnapshot(feed,day)
  assert.equal(rows[2].median_change_pct,0)
  assert.equal(industryFacts(rows[0],feed).memberQuery,null)
  assert.equal(industryFacts(rows[0],feed).at,feed.updated_at)
  for(const width of [1180,350]){
    const map=heatLayout(rows,'median_change_pct',width)
    assert.equal(map.weighted,true)
    assert.equal(map.items.length,width===1180?12:6)
    assert.equal(map.bands.reduce((n,b)=>n+b.sum,0),map.items.reduce((n,r)=>n+r.turnover,0))
  }
})

test('incomplete coverage and net flow never stand in for actual turnover',()=>{
  const packet={...feed,items:[{...feed.items[0],amount_count:6},feed.items[1]]}
  const rows=industrySnapshot(packet,day)
  assert.equal(rows[0].turnover,null)
  assert.equal(heatLayout(rows,'median_change_pct',1180).weighted,false)
  const flow=[{name:'A',change_pct:0,net_inflow:9e8,turnover:55},{name:'B',change_pct:null}]
  const map=heatLayout(flow,'change_pct',1100)
  assert.equal(map.weighted,false)
  assert.deepEqual(map.items,[flow[0]])
  assert.equal(map.missing,1)
})

test('unknown width defaults to the wide desktop layout',()=>{
  const rows=industrySnapshot(feed,day)
  const map=heatLayout(rows,'median_change_pct',0)
  const wide=heatLayout(rows,'median_change_pct',1180)
  // Before the first ResizeObserver callback the layout must match the wide
  // desktop branch exactly: weighted bands, 12 tiles, vertical orientation.
  assert.equal(map.weighted,true)
  assert.equal(map.vertical,true)
  assert.equal(map.items.length,12)
  assert.deepEqual(map.bands.map(b=>b.items.length),wide.bands.map(b=>b.items.length))
  assert.equal(heatLayout(rows,'median_change_pct',350).items.length,6)
})

test('a skewed market keeps 12 equal tiles and never claims a narrow screen',()=>{
  // Mirrors 2026-12-16: one dominant industry plus a long tail. No treemap
  // arrangement can keep every tail tile >=50px, so the map must fall back to
  // equal area with the full wide-screen selection, labelled 成交额分布偏斜.
  const amounts=[3341,1227,1159,1140,941,704,637,476,466,359,317,306]
  const skewed={...feed,items:amounts.map((turnover,i)=>({
    name:'行业'+i,count:7,amount_count:7,turnover:turnover*1e8,median_change_pct:i-2,up:4}))}
  const rows=industrySnapshot(skewed,day)
  for(const width of [0,1180,1400]){
    const map=heatLayout(rows,'median_change_pct',width)
    assert.equal(map.narrow,undefined,'width '+width)
    if(map.weighted){
      // Shedding the unreadable tail must be declared and must not lose items.
      assert.ok(map.items.length>=6 && map.items.length<12,'width '+width)
      assert.equal(map.items.length+map.dropped,12,'width '+width)
      assert.equal(map.bands.reduce((n,b)=>n+b.sum,0),map.items.reduce((n,r)=>n+r.turnover,0),'width '+width)
    }else{
      assert.equal(map.skewed,true,'width '+width)
      assert.equal(map.items.length,12,'width '+width)
    }
  }
  // A moderately concentrated market still earns the weighted treemap.
  const mild={...feed,items:[1200,1000,900,800,700,600,500,450,400,350,300,280].map((turnover,i)=>({
    name:'M'+i,count:7,amount_count:7,turnover:turnover*1e8,median_change_pct:i-2,up:4}))}
  const mildMap=heatLayout(industrySnapshot(mild,day),'median_change_pct',1180)
  assert.equal(mildMap.weighted,true)
})
