import test from 'node:test'
import assert from 'node:assert/strict'
import {boardPriority, rowCode, preferTradable} from './tradable.js'

test('board priority: main/SME/ChiNext tradable, STAR/BSE last, unknown neutral', () => {
  for (const c of ['600000', '601398', '603000', '605001', '000001', '001979', '002594', '003816', '300750', '301001', '302132'])
    assert.equal(boardPriority(c), 0, c)
  for (const c of ['688981', '689009', '430047', '830799', '871981', '889050', '920002', '899050'])
    assert.equal(boardPriority(c), 2, c)
  // B shares are not tradable for the owner either; suffixed/non-stock rows neutral.
  for (const c of ['900901', '200011'])
    assert.notEqual(boardPriority(c), 0, c)
  for (const c of ['000001.SH', '白酒', '', null, undefined])
    assert.equal(boardPriority(c), 1, String(c))
})

test('rowCode reads the common code fields and wrapped ladder rows', () => {
  assert.equal(rowCode({code: '300750'}), '300750')
  assert.equal(rowCode({stockCode: '600000'}), '600000')
  assert.equal(rowCode({ts_code: '002594.SZ'}), null) // suffixed codes are not bare six digits
  assert.equal(rowCode({level: 3, stock: {code: '688981'}}), '688981')
  assert.equal(rowCode({name: '板块'}), null)
  assert.equal(rowCode(null), null)
})

test('preferTradable is a stable partition, not a filter or a re-rank', () => {
  const rows = [
    {code: '688981', name: '科创A'}, {code: '600000', name: '主板A'},
    {code: '899050', name: '北证'}, {code: '300750', name: '创业A'},
    {code: '002594', name: '中小A'}, {code: '688001', name: '科创B'},
  ]
  const out = preferTradable(rows)
  assert.deepEqual(out.map(r => r.name), ['主板A', '创业A', '中小A', '科创A', '北证', '科创B'])
  assert.equal(rows[0].name, '科创A') // source untouched
  // All-tradable and all-untradable lists come back as-is.
  const same = [{code: '600000'}, {code: '300750'}]
  assert.equal(preferTradable(same), same)
  const none = [{code: '688981'}, {code: '899050'}]
  assert.equal(preferTradable(none), none)
  assert.deepEqual(preferTradable(null), [])
  // Sector rows without codes keep their relative order behind the stocks.
  const mixed = [{name: '行业'}, {code: '600000'}, {name: '概念'}]
  assert.deepEqual(preferTradable(mixed).map(r => r.code || r.name), ['600000', '行业', '概念'])
})
