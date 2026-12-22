import test from 'node:test'
import assert from 'node:assert/strict'
import {screenGroups} from './selection.js'

const day='2026-12-21', ctx={day,phase:'live'}
const stock={code:'000001',name:'甲',price:10,pct_chg:3,amount:2e8,volume_ratio:2,score:75,source_at:day+' 09:45:00',freshness:{state:'fresh'}}
test('待确认只保留有跟踪依据且只差一项的标的，缺失、到期、弱势单列',()=>{
 const variants=[{strong:true,score:64},{volume_ratio:1},{volume_ratio:1,score:60,strong:true},
   {volume_ratio:null,strong:true},{score:64},{score:64},{score:64},{score:64,strong:true},{score:64,tags:['前日龙虎榜']}]
 const rows=variants.map((x,i)=>({...stock,code:String(i),...x}))
 const g=screenGroups(rows,{...ctx,saved:new Set(['4']),decisions:[{code:'5',state:'waiting'},{code:'7',state:'expired'}],signalCodes:['6','7']})
 assert.deepEqual(g.pending.map(r=>r.code),['0','4','5','6','8'])
 assert.deepEqual(g.incomplete.map(r=>r.code),['3'])
 assert.deepEqual(g.excluded.map(r=>r.code),['1','2','7'])
 assert.match(g.pending[0].decision.reason,/65/)
})
test('休市只按同日收盘报价复核，不覆盖 freshness、不将休市或旧价当新行情',()=>{
 const after={...stock,source_at:day+' 15:35:05',freshness:{state:'off_session'}}
 assert.equal(screenGroups([after],ctx).focus.length,0)
 const g=screenGroups([after,{...after,source_at:day+' 11:30:00'},{...stock,source_at:'2026-12-18 15:01:00'},
   {...after,freshness:{state:'stale'}},{...after,price:0}],{...ctx,closed:true})
 assert.equal(g.incomplete.length,4)
 assert.equal(g.focus[0].freshness.state,'off_session')
 assert.equal(g.focus[0].decision.settled,true)
})
test('无截断，重点观察保留行业分散，其他达标和未达标全量可查',()=>{
 const rows=Array.from({length:200},(_,i)=>({...stock,code:String(i),industry:'甲',strong:true,score:i<20?75:i<80?55:10,volume_ratio:i<80?2:1}))
 const g=screenGroups(rows,ctx)
 assert.deepEqual([g.focus.length,g.qualified.length,g.pending.length,g.excluded.length],[2,18,60,120])
 assert.equal(new Set(Object.entries(g).flatMap(([k,v])=>k==='all'?[]:v.map(x=>x.code))).size,rows.length)
})
test('竞价仅看竞价字段和前日依据，不引入日内终态或盘后数据',()=>{
 const x={...stock,price:null,source_at:null,auction_pct:2,auction_amount:3e7,in_pool:true,score:60}
 const g=screenGroups([x,{...x,auction_amount:null}],{...ctx,phase:'pre',decisions:[{code:x.code,state:'expired'}]})
 assert.equal(g.pending.length,1)
 assert.equal(g.incomplete.length,1)
})
