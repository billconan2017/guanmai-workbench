import assert from 'node:assert/strict'
import test from 'node:test'
import {effectScope, nextTick, ref} from 'vue'
import {independentReferences, useFuyaoPanel} from './fuyaoPanel.js'

test('Youzi unavailability only offers matching independent links, never full-market counts', () => {
  const day='2026-12-18'
  const body={day,status:'missing',source_access:'expired',independent_reference:{
    day,source:'fuyao',available:{benchmark:6,limit_up:57,auction:0},daily_archive_end:day,
  }}
  const auction=independentReferences(body,day)
  assert.equal(auction.reason,'柚子订阅到期')
  assert.deepEqual(auction.links,[{key:'benchmark',label:'竞价基准',count:6}])
  const daily=independentReferences({...body,source_access:'not_configured'},day,true)
  assert.equal(daily.end,day)
  assert.equal(daily.reason,'柚子未配置')
  assert.deepEqual(daily.links,[{key:'limit_up',label:'涨停池',count:57}])
  assert.equal(independentReferences(body,'2026-12-17'),null)
  assert.equal(independentReferences({...body,status:'ready'},day),null)
})

const receipt = (kind, day, extra={}) => ({data:{
  source:'fuyao', status:'ready', kind, day, items:[{code:'920097',thscode:'920097.BJ'}],
  count:1, ...extra,
}})

test('reference tabs read only on demand and never paint stale rows on a day or tab change', async () => {
  const calls = [], day = ref('2026-12-18')
  const get = (url, options) => new Promise(resolve=>calls.push({url,...options,resolve}))
  const panel = useFuyaoPanel(day, get)
  assert.equal(calls.length,0)
  panel.kind.value = 'auction'
  assert.equal(calls[0].url, '/api/workbench/fuyao/auction')
  assert.deepEqual(calls[0].params,{day:day.value})
  panel.kind.value = 'benchmark'
  assert.ok(calls[0].signal.aborted)
  calls[0].resolve(receipt('auction',day.value))
  await nextTick()
  assert.ok(panel.busy.value)
  assert.equal(panel.receipt.value,null)
  calls[1].resolve(receipt('benchmark',day.value))
  await nextTick()
  assert.equal(panel.receipt.value.kind,'benchmark')
  day.value = '2026-12-17'
  assert.equal(panel.receipt.value,null)
  calls[2].resolve(receipt('benchmark','2026-12-18'))
  await nextTick()
  assert.match(panel.error.value,/日期或来源/)
  panel.kind.value = ''
  assert.equal(calls.length,3)
  assert.equal(panel.busy.value,false)
})

test('a partial reference remains separate from missing and never substitutes for an auction', async () => {
  const day = ref('2026-12-18')
  const replies = [
    receipt('auction',day.value,{status:'missing',items:[],count:0}),
    receipt('benchmark',day.value),
    receipt('limit_up',day.value,{status:'partial'}),
  ]
  const panel = useFuyaoPanel(day, async()=>replies.shift())
  panel.kind.value = 'auction'
  await nextTick()
  assert.match(panel.error.value,/未留存候选终态/)
  panel.reload()
  await nextTick()
  assert.equal(panel.receipt.value,null)
  panel.kind.value = 'limit_up'
  await nextTick()
  assert.equal(panel.receipt.value.status,'partial')
  assert.equal(panel.receipt.value.items[0].thscode,'920097.BJ')
})

test('unmount releases an in-flight local reference read', () => {
  const scope = effectScope()
  let signal
  scope.run(()=>{
    const panel = useFuyaoPanel(()=> '2026-12-18', (_,options)=>{
      signal = options.signal
      return new Promise(()=>{})
    })
    panel.kind.value = 'limit_up'
  })
  scope.stop()
  assert.ok(signal.aborted)
})
