import test from 'node:test'
import assert from 'node:assert/strict'
import {createPeriodReadWindow} from './periodReadWindow.js'

function clock(t) {
  let now = 0, sequence = 0
  const jobs = new Map()
  t.mock.method(Date, 'now', () => now)
  t.mock.method(globalThis, 'setTimeout', (fn, delay) => {
    const id = ++sequence
    jobs.set(id, {at: now + delay, fn})
    return id
  })
  t.mock.method(globalThis, 'clearTimeout', id => jobs.delete(id))
  return ms => {
    const target = now + ms
    while (jobs.size) {
      const [id, job] = [...jobs.entries()].sort((a,b) => a[1].at-b[1].at)[0]
      if (job.at > target) break
      now = job.at
      jobs.delete(id)
      job.fn()
    }
    now = target
  }
}

test('same chart joins a slow read; cancelled completion cannot clear the next chart', t => {
  clock(t)
  const reads = createPeriodReadWindow({visible:()=>true,retry:assert.fail,expired:assert.fail})
  const old = reads.begin()
  assert.equal(reads.begin(), null)
  reads.reset()
  const current = reads.begin()
  assert.equal(old.signal.aborted, true)
  assert.equal(reads.release(old), false)
  assert.equal(reads.owns(current), true)
  assert.equal(current.signal.aborted, false)
  assert.equal(reads.release(current), true)
  reads.reset()
})

test('six actual retry dispatches, regardless of visibility/timer re-arming', t => {
  const tick = clock(t)
  let visible = true, timeouts = 0
  const rounds = []
  const reads = createPeriodReadWindow({visible:()=>visible,expired:()=>timeouts++,retry:count=>{
    rounds.push(count)
    const attempt = reads.begin()
    assert.ok(attempt)
    reads.wait(1000)
    reads.release(attempt)
  }})
  const initial = reads.begin()
  reads.wait(1000)
  reads.release(initial)
  visible = false
  reads.schedule()
  tick(1200)
  assert.deepEqual(rounds, [])
  visible = true
  for(let i=0;i<12;i++)reads.schedule()
  tick(5000)
  assert.deepEqual(rounds,[1,2,3,4,5,6])
  assert.equal(timeouts,1)
  assert.equal(reads.begin(),null)
  reads.reset()
  assert.ok(reads.begin())
  reads.reset()
})

test('30s wall clock includes the first slow HTTP call and a retry still in flight', t => {
  const tick = clock(t)
  let timeouts = 0, current
  const reads = createPeriodReadWindow({visible:()=>true,expired:()=>timeouts++,retry:()=>{current=reads.begin()}})
  const initial = reads.begin()
  tick(22000)
  reads.wait(3000)
  reads.release(initial)
  tick(3000)
  assert.equal(current.signal.aborted,false)
  tick(5000)
  assert.equal(timeouts,1)
  assert.equal(current.signal.aborted,true)
  assert.equal(reads.owns(current),false)
  reads.reset()
  const unopened = reads.begin()
  tick(30000)
  assert.equal(unopened.signal.aborted,true)
  assert.equal(timeouts,2)
})

test('oversized retry_after expires without dispatch; a successful run cancels its deadline', t => {
  const tick = clock(t)
  let expired = 0
  const reads = createPeriodReadWindow({visible:()=>true,expired:()=>expired++,retry:assert.fail})
  const req = reads.begin()
  reads.wait(60000)
  reads.release(req)
  tick(30000)
  assert.equal(expired,1)
  reads.reset()
  const next = reads.begin()
  reads.finish()
  reads.release(next)
  tick(60000)
  assert.equal(expired,1)
  assert.ok(reads.begin())
  reads.reset()
})
