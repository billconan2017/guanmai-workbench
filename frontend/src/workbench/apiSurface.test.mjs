import test from 'node:test'
import assert from 'node:assert/strict'
import {surfacePath, setSurface, LIVE_ENDPOINTS, REVIEW_ENDPOINTS, SHARED_ENDPOINTS} from './apiSurface.js'

test('live endpoints route to /api/live and review endpoints to /api/review', () => {
  setSurface('live')
  assert.equal(surfacePath('/api/workbench/intraday/000001'), '/api/live/intraday/000001')
  assert.equal(surfacePath('/api/workbench/live-quote/000001', {day:'2026-12-15'}),
    '/api/live/live-quote/000001')
  assert.equal(surfacePath('/api/workbench/daily-review', {day:'2026-12-15'}),
    '/api/review/daily-review')
  assert.equal(surfacePath('/api/workbench/lhb-daily'), '/api/review/lhb-daily')
  // Unknown names stay on the compatibility router.
  assert.equal(surfacePath('/api/workbench/automation'), '/api/live/automation')
  assert.equal(surfacePath('/api/workbench/data-quality-gate.csv'), '/api/review/data-quality-gate.csv')
  assert.equal(surfacePath('/api/health'), '/api/health')
})

test('screen splits on phase, review only when phase=review', () => {
  setSurface('live')
  assert.equal(surfacePath('/api/workbench/screen', {phase:'live'}), '/api/live/screen')
  assert.equal(surfacePath('/api/workbench/screen', {phase:'pre'}), '/api/live/screen')
  assert.equal(surfacePath('/api/workbench/screen'), '/api/live/screen')
  assert.equal(surfacePath('/api/workbench/screen', {phase:'review'}), '/api/review/screen')
})

test('shared read models follow the current surface instead of the compat router', () => {
  setSurface('live')
  assert.equal(surfacePath('/api/workbench/simulation-account'), '/api/live/simulation-account')
  assert.equal(surfacePath('/api/workbench/chart-period/000001'), '/api/live/chart-period/000001')
  // 分时叠加线是两面共用的只读模型（kind=index 用日线指数，kind=sector 用本地成分聚合）。
  assert.equal(surfacePath('/api/workbench/chart-overlay', {day:'2026-12-15',kind:'sector'}), '/api/live/chart-overlay')
  setSurface('review')
  assert.equal(surfacePath('/api/workbench/simulation-account', {day:'2026-12-15'}),
    '/api/review/simulation-account')
  assert.equal(surfacePath('/api/workbench/shadow-account', {day:'2026-12-15'}),
    '/api/review/shadow-account')
  assert.equal(surfacePath('/api/workbench/screen'), '/api/review/screen')
  // live-only endpoints keep pointing at live even in review mode (guarded by callers).
  assert.equal(surfacePath('/api/workbench/intraday/000001'), '/api/live/intraday/000001')
  setSurface('live')
})

test('the three surface lists do not overlap and cover no duplicates', () => {
  const all = [...LIVE_ENDPOINTS, ...REVIEW_ENDPOINTS, ...SHARED_ENDPOINTS]
  assert.equal(new Set(all).size, all.length)
})
