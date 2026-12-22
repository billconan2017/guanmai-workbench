import test from 'node:test'
import assert from 'node:assert/strict'
import {decisionMinuteEvidence} from './minuteEvidence.js'

test('original ledger entries do not acquire reconstructed input evidence',()=>{
  assert.equal(decisionMinuteEvidence({reason:'等待形态'}),null)
})
test('calibrated and mixed price bars stay visible when volume still needs verification',()=>{
  const inputs=['35','40','45','50'].map((minute,i)=>({
    t:'2026-12-21 09:'+minute+':00',usable:true,source:i===3?'sampled_calibrated_1m':'calibrated_1m'
  }))
  assert.equal(decisionMinuteEvidence({signal_inputs:inputs,signal_issue:'verification'}).summary,
    '5分线 4/4 · 分钟校准 3 · 混合 1 · 待核量')
  inputs[3].usable=false
  assert.equal(decisionMinuteEvidence({signal_inputs:inputs}).summary,'5分线 3/4 · 分钟校准 3 · 缺采 1')
})
test('show only documented inputs, count a bucket once, and distinguish missing from native',()=>{
  const t='2026-12-10 09:50:00'
  const native={t,source:'intraday_5:600198',native_observed_at:'2026-12-10T01:51:10Z',snapshot_missing_minutes:['09:48']}
  const evidence=decisionMinuteEvidence({signal_inputs:[native,native,
    {t:'2026-12-10 09:45:00',source:'wb_market_minute',quality:'ok'},
    {t:'2026-12-10 09:40:00',source:'wb_market_minute',snapshot_quality:'gappy'}]})
  assert.deepEqual([evidence.snapshot,evidence.native,evidence.missing],[1,1,1])
  assert.equal(evidence.items[2].received,'09:51:10')
  assert.deepEqual(evidence.items[2].gaps,['09:48'])
})

test('live minute observations expire without waiting for a network request',async()=>{
  const {visibleWatchSignals}=await import('./minuteEvidence.js')
  const deadline='2026-12-10T13:05:30+08:00', now=Date.parse(deadline)
  const pre={code:'000555',signal_level:'pre',pre_signal:{expires_at:deadline}}
  const confirmed={code:'000555',signal_level:'confirmed'}
  assert.deepEqual(visibleWatchSignals([pre],[pre],false,now),[pre])
  assert.deepEqual(visibleWatchSignals([pre],[pre],false,now+1),[])
  assert.deepEqual(visibleWatchSignals([confirmed],[pre],false,now),[confirmed])
  assert.deepEqual(visibleWatchSignals([pre],[],true,now+1),[pre])
  assert.deepEqual(visibleWatchSignals([pre,{code:pre.code,signal_level:'none'}],[],true,now+1),[])
})
