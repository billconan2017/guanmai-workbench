import test from 'node:test'
import assert from 'node:assert/strict'
import {terminalOverlay} from './terminalEvidence.js'

const day='2026-12-11',code='600396'
const model={base:10,dates:['10:00','10:01','10:02'].map(hm=>day+' '+hm)}
const evidence={code,day,benchmark:{name:'上证指数',points:{'10:00':2}},industry:{name:'电力',peers:7,points:{'10:01':0}},
  events:[{at:day+'T09:26:03+08:00',label:'竞价入选'},{at:day+'T10:01:30+08:00',label:'风控受阻'}]}

test('terminal compares on the zero percent axis without carrying sparse quotes',()=>{
  const result=terminalOverlay(evidence,model,code,day)
  assert.deepEqual(result.series.map(s=>s.data),[[10.2,null,null],[null,10,null]])
  assert.equal(result.events.length,2)
  assert.deepEqual([...result.markers.keys()],[day+' 10:01'])
})

test('terminal never overlays another stock, previous day or unknown base',()=>{
  assert.equal(terminalOverlay(evidence,model,'600198',day).series.length,0)
  assert.equal(terminalOverlay(evidence,model,code,'2026-12-10').events.length,0)
  assert.equal(terminalOverlay(evidence,{...model,base:null},code,day).series.length,0)
  assert.equal(terminalOverlay(evidence,{...model,dates:['2026-12-10 10:00']},code,day).events.length,0)
})
