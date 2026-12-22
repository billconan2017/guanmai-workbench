import {test} from 'node:test'
import assert from 'node:assert/strict'
import {effectScope, ref} from 'vue'
import axios from 'axios'
import {usePageLoading} from './pageLoading.js'

test('an aborted read without a config cannot leave the loading skeleton visible', async t => {
  const timers = new Map()
  t.mock.method(globalThis, 'setTimeout', cb => {const key=Symbol();timers.set(key,cb);return key})
  t.mock.method(globalThis, 'clearTimeout', key => timers.delete(key))
  const fire=()=>{for(const fn of timers.values()) fn();timers.clear()}
  const requests=[]
  const http=axios.create({adapter:()=>new Promise((resolve,reject)=>requests.push({resolve,reject}))})
  const route=ref('home')
  const scope=effectScope()
  const busy=scope.run(()=>usePageLoading(route, http))
  try {
    const ctrl=new AbortController()
    const a=http.get('/old',{signal:ctrl.signal}).catch(()=>{})
    const b=http.get('/active')
    fire()
    assert.equal(busy.value,true)
    ctrl.abort()
    requests[0].reject(new Error('cancelled'))
    await a
    assert.equal(busy.value,true)
    requests[1].resolve({data:[],headers:{},config:{}})
    await b
    assert.equal(busy.value,false)
    route.value='overview'
    const c=http.get('/failed').catch(()=>{})
    fire()
    assert.equal(busy.value,true)
    requests[2].reject(new Error('failed without config'))
    await c
    assert.equal(busy.value,false)
    route.value='screen'
    const d=http.get('/first')
    route.value='plans'
    const e=http.get('/second')
    fire()
    requests[3].resolve({headers:{}})
    await d
    assert.equal(busy.value,true)
    requests[4].resolve({headers:{}})
    await e
    assert.equal(busy.value,false)
  } finally {
    scope.stop()
  }
})
