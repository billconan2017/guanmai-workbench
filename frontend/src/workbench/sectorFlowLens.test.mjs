import assert from 'node:assert/strict'
import test from 'node:test'
import { sectorFlowGroup, sectorFlowRow } from './sectorFlowLens.js'

const group = (change_pct, net_inflow, window_days = 3) =>
  sectorFlowGroup({ change_pct, net_inflow, window_days })

test('separates the price direction from the direction of three-day capital flow', () => {
  assert.equal(group(1, 10), 'rise-in')
  assert.equal(group(1, -10), 'rise-out')
  assert.equal(group(-2.26, 3711315504), 'fall-in')
  assert.equal(group('-0.5', '-4', '3'), 'fall-out')
})

test('only the chosen window contributes to prices, amounts, and grouping', () => {
  const raw={window_days:3,change_pct:-1,net_inflow:20,flow_windows:{
    '5':{change_pct:2,net_inflow:-10}, '10':{change_pct:3}
  }}
  assert.equal(sectorFlowGroup(sectorFlowRow(raw,3),3),'fall-in')
  assert.equal(sectorFlowGroup(sectorFlowRow(raw,5),5),'rise-out')
  const ten=sectorFlowRow(raw,10)
  assert.deepEqual([ten.change_pct,ten.net_inflow,sectorFlowGroup(ten,10)],[3,null,'missing'])
  assert.equal(sectorFlowRow({window_days:1,change_pct:9},3).change_pct,null)
  assert.deepEqual([raw.change_pct,raw.net_inflow],[-1,20])
})

test('neutral, incomplete and different-window rows do not enter any quadrant', () => {
  assert.equal(group(0, -10), 'flat')
  assert.equal(group(-1, '0'), 'flat')
  for (const value of [null, '', ' ', false, NaN, Infinity]) {
    assert.equal(group(1, value), 'missing')
    assert.equal(group(value, 0), 'missing')
  }
  assert.equal(group(1, 12, 1), 'other-window')
  assert.equal(group(1, 12, null), 'missing')
  assert.equal(sectorFlowGroup({ change_pct: 2, net_inflow: 10 }), 'missing')
})
