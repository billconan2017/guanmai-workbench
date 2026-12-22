import test from 'node:test'
import assert from 'node:assert/strict'
import {marketBins} from './marketBins.js'

test('no attributable quotes produce an empty state; flat quotes are real observations', () => {
  assert.deepEqual(marketBins([{pct_chg: null}, {}, {pct_chg: NaN}]), [])
  assert.deepEqual(marketBins([{pct_chg: 0}, {pct_chg: -5}]).map(b => b.count), [1,0,0,1,0,0,0])
  assert.deepEqual(marketBins([{auction_pct: 1, pct_chg: null}], 'auction_pct').map(b => b.count), [0,0,0,0,1,0,0])
})
