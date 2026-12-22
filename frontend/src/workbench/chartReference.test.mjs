import test from 'node:test'
import assert from 'node:assert/strict'
import {coverageStart, referenceLabel} from './chartReference.js'
import {retryWindowLabel} from './periodReadWindow.js'

test('look up sessions after, not including, the fallback day and skip trivially short spans', () => {
  assert.equal(coverageStart('2026-10-16','2026-12-11'), '2026-10-17')
  assert.equal(coverageStart('2026-12-08','2026-12-11'), null)
  assert.equal(coverageStart('','2026-12-11'), null)
})
test('only a verified fourth exchange session triggers the interruption title', () => {
  const day='2026-10-16'
  for(const sessions of [null,0,1,3]) assert.equal(referenceLabel(day,sessions),'所选日缺行情 · 图取自 '+day)
  assert.equal(referenceLabel(day,4),'该股停牌或数据中断 · 图取自 '+day)
})
test('retry copy follows the retry interval and the request window', () => {
  assert.equal(retryWindowLabel(3),'约 19 秒内重试')
  assert.equal(retryWindowLabel(1),'约 7 秒内重试')
  assert.equal(retryWindowLabel(10),'约 30 秒内重试')
})
