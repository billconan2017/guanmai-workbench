import test from 'node:test'
import assert from 'node:assert/strict'
import {effectScope,nextTick,ref} from 'vue'
import {useStudyReport,rankTone,validPanel,maxAbs,money,amount,relativeWidth,signed,indexPath,indexMinutePath,indexSessionPath,SESSION_MINUTES} from './studyViews.js'

test('index strip keeps gaps and spans the lunch break on a trading time axis',()=>{
  assert.equal(indexPath({'09:35':1,'09:45':0,'11:30':0,'13:05':-1,'15:00':1}),'M1 2.0M5 17.0M47 17.0L49 32.0M95 2.0')
})

test('minute tape axis covers 241 session minutes without the lunch break',()=>{
  assert.equal(SESSION_MINUTES.length,241)
  assert.equal(SESSION_MINUTES[0],'09:30')
  assert.equal(SESSION_MINUTES[120],'11:30')
  assert.equal(SESSION_MINUTES[121],'13:01')
  assert.equal(SESSION_MINUTES[240],'15:00')
})

test('minute path keeps missing minutes broken and scales around zero',()=>{
  const path=indexMinutePath({'09:30':1,'09:31':-1,'15:00':0})
  assert.equal(path,'M0.00 2.0L0.40 32.0M96.00 17.0')
  assert.equal(indexMinutePath({}),'')
  assert.equal(indexMinutePath({'10:00':null}),'')
  // a single point still renders, scaled by its own magnitude
  assert.equal(indexMinutePath({'13:01':0.5}),'M48.40 2.0')
})

test('session path spans the full 241-minute axis with a centred zero line',()=>{
  const path=indexSessionPath({'09:30':1,'09:31':-1,'15:00':0})
  assert.equal(path,'M0.00 10.00L4.00 210.00M960.00 110.00')
  assert.equal(indexSessionPath({}),'')
  assert.equal(indexSessionPath({'10:00':null}),'')
  // custom geometry keeps the same broken-pen semantics
  assert.equal(indexSessionPath({'13:01':0.5},480,100,5),'M242.00 5.00')
})

test('a panel can only be restored under its owner',()=>{
  for(const [owner,panel] of Object.entries({sector:'evolution',execution:'attribution',strategy:'lab'})){
    assert.equal(validPanel(owner,panel),panel)
    assert.equal(validPanel('overview',panel),'')
    assert.equal(validPanel(owner,'constructor'),'')
  }
  assert.equal(validPanel('__proto__','lab'),'')
})

test('diary has five linkable views and defaults to cycle when opened via old mood bookmarks',()=>{
  for(const panel of ['cycle','ladder','hotspots','leaders','validation']){
    assert.equal(validPanel('diary',panel),panel)
    assert.equal(validPanel('mood',panel),'')
  }
  for(const panel of [null,undefined,'diary']) assert.equal(validPanel('diary',panel),'cycle')
  assert.equal(validPanel('diary','__proto__'),'')
})

test('absence is distinct from zero for money, ranking and contribution bars',()=>{
  assert.equal(rankTone(null),'rank-absent')
  assert.equal(rankTone(1),'rank-first')
  assert.equal(money(null),'待核')
  assert.equal(money(0),'0.00')
  assert.equal(amount(450000000),'4.50亿')
  assert.equal(signed(-0.41,'%'),'-0.41%')
  const peak=maxAbs([{net:null},{net:0},{net:-120},{net:30}],'net')
  assert.equal(relativeWidth(-60,peak),'50%')
  assert.equal(relativeWidth(null,peak),'0%')
  assert.equal(relativeWidth(0,0),'0%')
})

test('switch day, late response, date mismatch and unmount',async()=>{
  const pending=[],scope=effectScope(),day=ref('2025-09-29')
  const get=(url,opts)=>new Promise(resolve=>pending.push({...opts,resolve}))
  const view=scope.run(()=>useStudyReport('experiment-lab',()=>day.value?{day:day.value}:null,get))
  day.value='2025-09-30'
  await nextTick()
  assert.ok(pending[0].signal.aborted)
  pending[0].resolve({data:pending[0].params})
  await nextTick()
  assert.equal(view.busy.value,true)
  assert.equal(view.report.value,null)
  pending[1].resolve({data:pending[1].params})
  await nextTick()
  assert.equal(view.report.value.day,day.value)
  const refresh=view.reload()
  pending[2].resolve({data:{day:'2025-09-29'}})
  await refresh
  assert.equal(view.report.value,null)
  assert.match(view.error.value,/日期不一致/)
  day.value=''
  await nextTick()
  assert.equal(pending.length,3)
  day.value='2025-10-09'
  await nextTick()
  scope.stop()
  assert.ok(pending[3].signal.aborted)
})
