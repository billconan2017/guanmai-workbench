import test from 'node:test'
import assert from 'node:assert/strict'
import {provisionalDailyBar} from './liveChart.js'
const q={day:'2026-12-09',state:'fresh',quote_at:'2026-12-09T10:01:03+08:00',previous_session:'2026-12-08',price:8.26,prev_close:7.51,open:7.15,high:8.26,low:7.15}
test('preview requires the adjacent verified base, complete OHLC and continuous trading',()=>{
 const last={t:q.previous_session,c:7.51}
 assert.equal(provisionalDailyBar(q,last,q.day).c,8.26)
 for(const patch of [{prev_close:8},{high:7},{previous_session:'2026-12-07'},{state:'delayed'},{quote_at:'2026-12-09T09:22:01+08:00'}])
  assert.equal(provisionalDailyBar({...q,...patch},last,q.day),null)
})

test('archived OHLC keeps the last verified daily preview at its actual quote time',()=>{
 const archived={...q,state:'archived'}
 const last={t:q.previous_session,c:q.prev_close}
 assert.equal(provisionalDailyBar(archived,last,q.day).c,q.price)
 assert.equal(provisionalDailyBar({...archived,prev_close:7},last,q.day),null)
})
