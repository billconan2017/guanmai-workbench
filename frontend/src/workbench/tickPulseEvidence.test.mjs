import test from 'node:test'
import assert from 'node:assert/strict'
import {formatTickPulse} from './tickPulseEvidence.js'

const receipt={source_at:'2026-12-10T10:39:59+08:00',observed_at:'2026-12-10T10:40:19+08:00'}

test('unknown or stale pulse never presents a measured zero',()=>{
  assert.equal(formatTickPulse(null).label,'大单未采')
  assert.equal(formatTickPulse(null).degraded,true)
  const unknown=formatTickPulse({...receipt,status:'unverified',net:null,reason:'逐笔源时间没有覆盖本轮三分钟'})
  assert.equal(unknown.label,'大单未核实')
  assert.equal(unknown.degraded,true)
  assert.match(unknown.detail,/10:40:19/)
  assert.equal(formatTickPulse({...receipt,status:'stale',net:12345}).label,'大单滞后')
})
test('verified zero differs from unavailable and known net is denominated in yuan',()=>{
  assert.equal(formatTickPulse({...receipt,status:'verified',net:0,big_buy:0,big_sell:0}).label,'大单净额 0万')
  const good=formatTickPulse({...receipt,status:'verified',net:1500000,big_buy:3000000,big_sell:1500000})
  assert.equal(good.label,'大单净额 +150万')
  assert.match(good.detail,/单笔≥100万元/)
  assert.ok(!good.degraded)
})
