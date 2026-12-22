import test from 'node:test'
import assert from 'node:assert/strict'
import {effectScope, ref} from 'vue'
import {usePager} from './pager.js'

test('search and sort the full dataset before paging, reset the page after a query', () => {
  const scope = effectScope(), odd = ref(false), descending = ref(true)
  const list = Array.from({length:27}, (_,i) => i + 1)
  const p=scope.run(()=>usePager(list, 10, {
    filter: () => odd.value ? n => n%2 === 1 : null,
    sort: () => descending.value ? (a,b) => b-a : (a,b) => a-b,
  }))
  p.next()
  assert.equal(p.page,2)
  assert.equal(p.rows[0],17)
  odd.value=true
  assert.equal(p.page,1)
  assert.equal(p.total,14)
  assert.equal(p.rows[1],25)
  descending.value=false
  assert.equal(p.rows[0],1)
  assert.equal(list[0],1)
  scope.stop()
})
test('clamp shrinking live data and preserve the 50-row cap', () => {
  const scope=effectScope(), data=ref(Array.from({length:113}, (_,i)=>i))
  const p=scope.run(()=>usePager(data, 6))
  p.prev()
  assert.equal(p.rows.length,6)
  p.setSize(200)
  assert.equal(p.rows.length,50)
  p.next();p.next();p.next()
  assert.equal(p.page,3)
  data.value=[2]
  assert.equal(p.page,1)
  data.value=[]
  assert.equal(p.page,1)
  assert.deepEqual(p.rows,[])
  scope.stop()
})
test('tradable boards lead every page; an explicit column sort still wins', () => {
  const scope=effectScope()
  const data=ref([
    {code:'688981',v:9},{code:'600000',v:5},{code:'899050',v:8},
    {code:'300750',v:3},{code:'002594',v:1},
  ])
  const descending=ref(false)
  const p=scope.run(()=>usePager(data,2,{sort:()=>descending.value?(a,b)=>b.v-a.v:null}))
  assert.deepEqual(p.rows.map(r=>r.code),['600000','300750'])
  p.next()
  assert.deepEqual(p.rows.map(r=>r.code),['002594','688981'])
  assert.equal(p.total,5) // nothing filtered away
  descending.value=true
  assert.deepEqual(p.rows.map(r=>r.code),['688981','899050']) // user sort wins
  assert.equal(data.value[0].code,'688981') // source untouched
  scope.stop()
})
