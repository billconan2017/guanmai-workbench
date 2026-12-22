import test from 'node:test'
import assert from 'node:assert/strict'
import {effectScope, ref, nextTick} from 'vue'
import {describeFactor, useExperimentalFactor} from './experimentalFactor.js'

test('Kronos distinguishes a real zero estimate from unavailable data', () => {
  const data = {status:'partial',items:{'000555':0,'600198':.04125},missing:{'688123':'前复权历史不足400根'}}
  assert.equal(describeFactor(data, '000555'),'0.00%')
  assert.equal(describeFactor(data, '600198'),'+4.13%')
  assert.equal(describeFactor(data, '688123'),'不足400根')
  assert.equal(describeFactor(data, '000001'),'未覆盖')
  assert.equal(describeFactor({status:'missing'}, '000001'),'未发布')
})

test('Kronos never paints an earlier date over the selected one', async () => {
  const state = effectScope(), day = ref('2026-12-10')
  const waiting = []
  const read = state.run(()=>useExperimentalFactor(()=>day.value, (_url, opts)=>new Promise(resolve=>waiting.push({resolve,opts}))))
  day.value='2026-12-11'
  await nextTick()
  assert.equal(waiting[0].opts.signal.aborted,true)
  waiting[1].resolve({data:{day:day.value,items:{'000555':.125}}})
  await nextTick()
  waiting[0].resolve({data:{day:'2026-12-10',items:{'000555':-.12}}})
  await nextTick()
  assert.equal(read('000555'),'+12.50%')
  read.refresh()
  await nextTick()
  waiting[2].resolve({data:{day:'2026-12-10',items:{'000555':.02}}})
  await nextTick()
  assert.equal(read('000555'),'读取失败')
  state.stop()
})

test('same-day timer refresh preserves the verified frame on errors but clears it on a day change', async ()=>{
  const state=effectScope(),day=ref('2026-12-11')
  let failed=false
  const read=state.run(()=>useExperimentalFactor(()=>day.value, async ()=>{
    if(failed)throw new Error('offline')
    return {data:{day:day.value, status:'partial',items:{'600198':.01}}}
  }))
  await nextTick()
  failed=true
  read.refresh()
  await nextTick()
  await nextTick()
  assert.equal(read('600198'),'+1.00%')
  day.value='2026-12-14'
  await nextTick()
  await nextTick()
  assert.equal(read('600198'),'读取失败')
  state.stop()
})
