import test from 'node:test'
import assert from 'node:assert/strict'
import {tradingWindow,buildDirections,directionSort,exactLeader} from './sectorDirections.js'
const days=['2026-12-17','2026-12-18','2026-12-21']
const row=(code,net)=>({name:'行业'+code,code,net})
const packets=()=>Object.fromEntries(days.map(day=>[day,{day,source_date:day,kind:'industry',status:'ready',rows:[
 row('881001',day===days[0]?-3:1),row('881002',2),row('881003',2)].map(r=>({...r,date:day}))}]))
const model=p=>buildDirections(p,days,'industry')
test('按交易日历跨周末，缺交易日不以自然日或前一张可用快照替代',()=>{
 assert.deepEqual(tradingWindow([...days,'2026-12-22'],days[2]),days)
 assert.deepEqual(tradingWindow(days,'2026-12-22'),['2026-12-22'])
 const p=packets()
 assert.deepEqual(model(p).map(r=>[r.net3,r.rank3,r.daysIn]),[[-1,3,2],[6,1,3],[6,1,3]])
 delete p[days[1]]
 assert.ok(model(p).every(r=>r.net3===null&&r.rank3===null&&r.daysIn===null))
})
test('拒绝错日、同名异码、今昨更名、重复和跨口径板块数据',()=>{
 const p=packets()
 p[days[0]].rows[1].name='另一行业'
 p[days[0]].rows[0].code='881004'
 p[days[1]].rows.push(p[days[1]].rows[2])
 assert.ok(model(p).every(r=>r.net3==null))
 p[days[2]].source_date=days[0]
 assert.equal(model(p).length,0)
 assert.equal(buildDirections(packets(),days,'concept').length,0)
})
test('零不是缺口，空值总在末尾；领涨股按当日名称唯一匹配',()=>{
 assert.deepEqual([{net:null},{net:0},{net:-1}].sort(directionSort('net',false)).map(r=>r.net),[-1,0,null])
 const a={code:'000001',name:'测试'}
 assert.equal(exactLeader([a],a.name),a)
 assert.equal(exactLeader([a,a],a.name),null)
 assert.equal(exactLeader([a],'测'),null)
})

test('同业行情排除异码、异日、未来分类、拟合和失效报价',async()=>{
 const {industryPeers}=await import('./sectorDirections.js')
 const day=days[2],name='甲行业',code='881123'
 const a={name:'样本',code:'000001',board:name,board_src:'ths_local',board_code:code,price:15,pct_chg:0,source_at:day+' 15:01:00',freshness:{state:'off_session'}}
 const list=[a,...[{board:'乙行业'},{board_code:'881456'},{board_src:'local_fit'},{board_as_of:'2026-12-22'},{price:0},{source_at:days[1]+' 15:01:00'},{freshness:{state:'stale'}}].map(r=>({...a,...r}))]
 assert.deepEqual(industryPeers(list,{day,name,code}).items,[{name:'样本',code:'000001',pct:0,time:'15:01:00'}])
})
