import test from 'node:test'
import assert from 'node:assert/strict'
import {accountPeriod, allocationCopy} from './accountPeriod.js'

const friday = '2025-06-06'
const sunday = '2025-06-08'
const current = {
  started_at: sunday + 'T15:00:00+08:00', quality_day: sunday, equity: 10000,
  rules: {allocation:'single-cash-v1', initial_cash:10000, max_positions:1, daily_entries:1, max_weight:1, max_exposure:1},
}

test('live uses the active ledger even when the last trading day predates its activation', () => {
  assert.deepEqual(accountPeriod(current, friday, false), {day:sunday, start:sunday, previous:true})
  assert.equal(accountPeriod({...current, quality_day:undefined}, friday, false).day, sunday)
  assert.equal(accountPeriod(current, friday, true).day, friday)
})

test('the next session and later holidays within one ledger retain the market date', () => {
  const monday='2025-06-09'
  assert.deepEqual(accountPeriod({...current,quality_day:monday}, monday, false),
    {day:monday,start:sunday,previous:false})
  assert.equal(accountPeriod({...current,quality_day:'2025-06-11'}, '2025-06-10', false).day,'2025-06-10')
})

test('single account labels use actual capital and limits, not current equity or the old policy', () => {
  assert.deepEqual(allocationCopy(current.rules,false),{
    label:'单仓 · 本金 10,000 元', single:true, capacity:'最多1只 · 每日买入≤1次', budget:'可用现金扣费后整手买入'
  })
  assert.equal(allocationCopy({...current.rules,initial_cash:12000},true).label, '单仓 · 本金 12,000 元')
  assert.equal(allocationCopy({...current.rules,max_weight:0.6},false).budget, '单股≤60% · 总仓≤100%')
})

test('the previous account retains its own capital and rules, with no fallback when rules are missing', () => {
  const archived = {started_at:'2025-04-10T09:00:00+08:00', equity:48600.50, quality_day:friday,
    rules:{initial_cash:50000, max_positions:4, daily_entries:2, max_weight:0.2, max_exposure:0.8}}
  assert.equal(accountPeriod(archived,friday,true).previous,false)
  assert.deepEqual(allocationCopy(archived.rules,true),{
    label:'历史方案 · 本金 50,000 元', single:false, capacity:'最多4只 · 每日买入≤2次', budget:'单股≤20% · 总仓≤80%'
  })
  assert.equal(archived.equity,48600.50)
  assert.equal(allocationCopy(undefined,false).label,'')
  assert.equal(allocationCopy({},false).capacity,'待核验')
  assert.equal(allocationCopy({},false).budget,'待核验')
})
