import test from 'node:test'
import assert from 'node:assert/strict'
import {createRenderer, h, nextTick, ref} from 'vue'
import {archiveMarks} from './archiveAccount.js'
import {inspectionModel} from './system/inspectionModel.js'
import {useChartLedger} from './chartLedger.js'
import {useLiveInterval, toggledOverlay} from './workbenchContext.js'

const day = '2026-12-08'

function mount(context, setup) {
  const renderer = createRenderer({
    createElement: () => ({}), insert() {}, remove() {}, setElementText() {},
    parentNode: () => null, nextSibling: () => null,
  })
  const app = renderer.createApp({setup() {setup(); return () => h('div')}})
  app.provide('workbenchContext', context)
  app.mount({})
  return app
}

test('review never starts polling, including review of today; disabling auto-refresh releases a live timer', async t => {
  const callbacks = new Set()
  t.mock.method(globalThis, 'setInterval', fn => { callbacks.add(fn); return fn })
  t.mock.method(globalThis, 'clearInterval', fn => callbacks.delete(fn))
  const readOnly = ref(true), autoRefresh = ref(true)
  const app = mount({readOnly, autoRefresh}, () => useLiveInterval(()=>{}, 1000))
  assert.equal(callbacks.size, 0)
  readOnly.value = false
  await nextTick()
  assert.equal(callbacks.size, 1)
  autoRefresh.value = false
  await nextTick()
  assert.equal(callbacks.size, 0)
  autoRefresh.value = true
  await nextTick()
  app.unmount()
  assert.equal(callbacks.size, 0)
})

test('archived day charts exclude future fills while live charts continue to include them', () => {
  const context = {readOnly:ref(true), day:ref(day), account:ref({ready:true,orders:[
    {at:day+'T10:02:00',side:'buy',code:'000555',evidence:{gate:{setup_name:'平台突破'}}},
    {at:'2026-12-09T10:02:00',side:'sell',code:'000555',reason:'退出'},
  ]})}
  let ledger
  const app = mount(context, () => {ledger=useChartLedger()})
  assert.deepEqual(ledger.fills.value.map(o=>o.reason), ['平台突破'])
  context.readOnly.value = false
  assert.deepEqual(ledger.fills.value.map(o=>o.reason), ['平台突破','退出'])
  app.unmount()
})

test('archive only uses marks dated to that session and leaves unrecorded results missing', () => {
  const result = archiveMarks({day, valuation_checks:{
    '15:00':{'000555':{day,price:12}},
    '11:30':{'000555':{day,price:10},'600198':{day:'2026-12-07',price:7}},
  }})
  assert.deepEqual(result,[{day,price:12,code:'000555',session:'15:00'}])
  assert.deepEqual(archiveMarks(undefined),[])
})

test('review on today ignores current collector heartbeats', () => {
  const model=inspectionModel({day, now:new Date(day+'T13:35:00+08:00'), historicalView:true,
    account:{days:[{day, positions:1}]}, feed:{running:true,leader:true,heartbeat_at:day+'T13:35:00+08:00'}})
  assert.equal(model.historical,true)
  assert.deepEqual(model.feedRows,[])
})

test('chart overlay picks an index or sector once and a second click on the same item clears it', () => {
  const index = {kind:'index', code:'000001', name:'上证指数'}
  assert.deepEqual(toggledOverlay(null, index), index)
  assert.equal(toggledOverlay(index, {...index}), null)
  const sector = {kind:'sector', name:'电力设备'}
  assert.deepEqual(toggledOverlay(index, sector), sector)
  // an index code and a sector name never collide even if the text matches
  assert.deepEqual(toggledOverlay(sector, index), index)
  assert.equal(toggledOverlay(null, null), null)
})
