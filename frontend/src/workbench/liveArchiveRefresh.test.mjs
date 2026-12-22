import test from 'node:test'
import assert from 'node:assert/strict'
import {effectScope,ref,nextTick} from 'vue'
import {useArchiveRefresh} from './liveArchiveRefresh.js'

const day='2026-12-14'
const at=hm=>Date.parse(day+'T'+hm+':00+08:00')
const settle=()=>new Promise(resolve=>setImmediate(resolve))
function fixture(t,path='limit-diary',start='10:00') {
  const context={
    readOnly:ref(false),autoRefresh:ref(true),calendarReady:ref(true),clockTick:ref(at(start)),
    session:ref({state:'open',today:day,is_trade_day:true}),
  }
  const target={busy:ref(false),report:ref({day,status:'ready',value:'old'}),error:ref('')}
  const params=ref({day}),active=ref(true),changed=ref(false)
  const doc=new EventTarget(),calls=[]
  const scope=effectScope()
  t.after(()=>scope.stop())
  const get=(url,{params,signal})=>new Promise((resolve,reject)=>{
    calls.push({url,params,signal,finish:data=>resolve({data}),fail:()=>reject(new Error())})
  })
  scope.run(()=>useArchiveRefresh(path,()=>params.value,target,{
    enabled:()=>active.value,sourceChanged:()=>changed.value,context,get,doc,
  }))
  return {...target,...context,calls,params,active,changed,scope,
    tick:async hm=>{context.clockTick.value=at(hm);await nextTick()},
    hide:async hidden=>{doc.hidden=hidden;doc.dispatchEvent(new Event('visibilitychange'));await nextTick()},
  }
}

test('each allowlisted local report picks up same-day close data without clearing the foreground frame',async t=>{
  for(const path of ['limit-diary','preparation','daily-review','trade-attribution','sector-evolution','experiment-lab']){
    const f=fixture(t,path,'14:58')
    await f.tick('15:20')
    assert.equal(f.calls.length,1,path)
    assert.equal(f.calls[0].url,'/api/workbench/'+path)
    assert.deepEqual(f.calls[0].params,{day})
    assert.equal(f.report.value.value,'old')
    assert.equal(f.busy.value,false)
    f.calls[0].finish(path==='preparation'?{window:{signal_date:day},value:'new'}:{day,value:'new'})
    await settle()
    assert.equal(f.report.value.value,'new')
    f.scope.stop()
  }
})
test('closed, unverified, hidden, history, auto-off, inactive and previous day reports do not poll',async t=>{
  const f=fixture(t)
  f.readOnly.value=true
  await f.tick('10:10')
  f.readOnly.value=false
  f.autoRefresh.value=false
  await f.tick('10:15')
  f.autoRefresh.value=true
  f.calendarReady.value=false
  await f.tick('10:20')
  f.calendarReady.value=true
  f.session.value.state='closed'
  await f.tick('10:25')
  f.session.value.state='unknown'
  await f.tick('10:30')
  f.session.value.state='open'
  f.params.value={day:'2026-12-11'}
  await f.tick('10:35')
  f.params.value={day}
  f.active.value=false
  await f.tick('10:40')
  await f.hide(true)
  f.active.value=true
  await f.tick('10:45')
  assert.equal(f.calls.length,0)
  await f.hide(false)
  assert.equal(f.calls.length,1)
  await f.hide(true)
  assert.ok(f.calls[0].signal.aborted)
  f.calls[0].finish({day,value:'late'})
  await settle()
  assert.equal(f.report.value.value,'old')
})
test('no overlap, foreground load wins, day changes and disposal cancel requests',async t=>{
  const f=fixture(t)
  await f.tick('10:02')
  assert.equal(f.calls.length,0)
  await f.tick('10:03')
  await f.tick('10:10')
  assert.equal(f.calls.length,1)
  f.busy.value=true
  assert.ok(f.calls[0].signal.aborted)
  await f.tick('10:20')
  assert.equal(f.calls.length,1)
  f.busy.value=false
  await f.tick('10:23')
  f.params.value={day:'2026-12-11'}
  assert.ok(f.calls[1].signal.aborted)
  f.params.value={day}
  await f.tick('10:26')
  f.scope.stop()
  assert.ok(f.calls[2].signal.aborted)
  for(const call of f.calls)call.finish({day,value:'late'})
  await settle()
  assert.equal(f.report.value.value,'old')
})
test('HTTP error, missing report or wrong response date does not blank the current result',async t=>{
  const f=fixture(t)
  await f.tick('10:03')
  f.calls[0].fail()
  await settle()
  await f.tick('10:06')
  f.calls[1].finish({day,status:'missing'})
  await settle()
  await f.tick('10:09')
  f.calls[2].finish({day:'2026-12-11'})
  await settle()
  assert.equal(f.report.value.value,'old')
  assert.equal(f.error.value,'')
})
test('lunch and night do not poll. Preparation and experiment reports only update after close',async t=>{
  for(const path of ['preparation','experiment-lab']){
    const f=fixture(t,path,'08:00')
    for(const hm of ['09:00','10:15','12:00','14:59'])await f.tick(hm)
    assert.equal(f.calls.length,0)
    await f.tick('15:00')
    assert.equal(f.calls.length,1)
  }
  const f=fixture(t)
  await f.tick('11:30')
  await f.tick('12:59')
  f.clockTick.value=at('16:00')+86400000
  await nextTick()
  assert.equal(f.calls.length,0)
})
test('account snapshot can advance one read, repeated ticks cannot start a second',async t=>{
  const f=fixture(t,'trade-attribution')
  f.changed.value=true
  await f.tick('10:01')
  f.calls[0].finish({day})
  await settle()
  f.clockTick.value+=30000
  await nextTick()
  assert.equal(f.calls.length,1)
})
test('article archive is re-read after the two daily collector runs, never during session',async t=>{
  const f=fixture(t,'blogger-review','08:00')
  await f.tick('08:30')
  assert.equal(f.calls.length,0)
  await f.tick('08:32')
  assert.equal(f.calls.length,1)
  f.calls[0].finish({day,articles:[{title:'morning'}]})
  await settle()
  assert.equal(f.report.value.articles[0].title,'morning')
  for(const hm of ['10:00','13:05','15:30','23:00'])await f.tick(hm)
  assert.equal(f.calls.length,1)
  await f.tick('23:02')
  assert.equal(f.calls.length,2)
  f.calls[1].finish({day,articles:[{title:'night'}]})
  await settle()
  assert.equal(f.report.value.articles[0].title,'night')
})
