import test from 'node:test'
import assert from 'node:assert/strict'
import {createRenderer,h,nextTick,ref} from 'vue'
import axios from 'axios'
import {useMarketFeed} from './useMarketFeed.js'

test('one market SSE while open; fallback on failure, no live channel on breaks, holidays or review',async t=>{
  const saved={document:globalThis.document,EventSource:globalThis.EventSource}
  const day=ref('2026-12-18'),auto=ref(true),review=ref(false)
  const session=ref({state:'open',today:day.value})
  const time=hm=>Date.parse(day.value+'T'+hm+':00+08:00')
  const clock=ref(time('09:35')),channels=[]
  let feed,reads=0
  globalThis.document={hidden:false,addEventListener(){},removeEventListener(){}}
  globalThis.EventSource=class{
    constructor(url){this.url=url;channels.push(this)}
    addEventListener(type,fn){this[type]=fn}
    close(){this.closed=true}
  }
  t.mock.method(Date,'now',()=>clock.value)
  t.mock.method(axios,'get',async()=>{
    reads++
    return {data:{as_of:new Date(clock.value).toISOString(),phase:'missing'}}
  })
  const renderer=createRenderer({createElement:()=>({}),insert(){},remove(){},setElementText(){},parentNode:()=>null,nextSibling:()=>null})
  const app=renderer.createApp({setup(){
    feed=useMarketFeed(review,auto,day,clock,session)
    assert.equal(useMarketFeed(review,auto,day,clock,session),feed)
    return ()=>h('div')
  }})
  app.mount({})
  t.after(()=>{
    app.unmount()
    for(const [key,value] of Object.entries(saved)){
      if(value===undefined)delete globalThis[key];else globalThis[key]=value
    }
  })
  await nextTick()
  assert.equal(channels.length,1)
  assert.match(channels[0].url,/^\/api\/live\/stream\?date=2026-12-18/)
  channels[0].market({data:JSON.stringify({phase:'live',as_of:new Date(clock.value).toISOString()})})
  assert.equal(feed.snapshot.value.phase,'live')
  channels[0].onerror()
  await nextTick()
  assert.equal(reads,2)
  assert.ok(channels[0].closed)
  clock.value=time('11:31')
  await nextTick()
  assert.equal(channels.length,1)
  clock.value=time('13:01')
  await nextTick()
  assert.equal(channels.length,2)
  session.value={...session.value,state:'closed'}
  await nextTick()
  assert.ok(channels[1].closed)
  review.value=true
  session.value={...session.value,state:'open'}
  await nextTick()
  assert.equal(channels.length,2)
})
