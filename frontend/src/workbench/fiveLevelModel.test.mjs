import assert from 'node:assert/strict'
import test from 'node:test'
import {boardFacts, canRequestLive, flowBar, flowMax, flowRows, hasFlow, isTradableBoard, quoteHead, resolveLevels, sparkPath, visibleLevels} from './fiveLevelModel.js'

const liveBoard = {
  code: '605011', price: 17.0, pct: -5.71, high_limit: 18.7, low_limit: 15.3,
  bids: [{price: 17.0, volume: 139600}, {price: 16.99, volume: 6700}, {price: 16.98, volume: 1000}, {price: 16.97, volume: 400}, {price: 16.96, volume: 3400}],
  asks: [{price: 17.01, volume: 600}, {price: 17.23, volume: 3800}, {price: 17.27, volume: 3300}, {price: 17.3, volume: 6400}, {price: 17.31, volume: 2000}],
  flows: {main: {net: 11000000}, super: {net: 160000000}, large: {net: -5000000}, mid: {net: 1000000}, small: {net: -13000000}},
}
const zeroBoard = {
  code: '605011', price: 0, pct: 0, high_limit: 18.7, low_limit: 15.3,
  bids: Array.from({length: 5}, () => ({price: 0, volume: 0})),
  asks: Array.from({length: 5}, () => ({price: 0, volume: 0})),
  flows: {main: {net: 0}, super: {net: 0}, large: {net: 0}, mid: {net: 0}, small: {net: 0}},
}
const packet = {levels: [{level: 1, ask: 17.01, ask_volume: 6, bid: 17.0, bid_volume: 1396}]}

test('量脉五档优先，量脉有档时不看柚子', () => {
  assert.deepEqual(resolveLevels(packet, liveBoard), packet.levels)
})

test('量脉无档才用柚子，且盘后全 0 的柚子快照不算盘口', () => {
  const levels = resolveLevels({levels: []}, liveBoard)
  assert.equal(levels.length, 5)
  assert.deepEqual(levels[0], {level: 1, ask: 17.01, ask_volume: 600, bid: 17.0, bid_volume: 139600})
  assert.equal(isTradableBoard(liveBoard), true)
  assert.equal(isTradableBoard(zeroBoard), false)
  assert.equal(isTradableBoard(null), false)
  assert.deepEqual(resolveLevels({levels: []}, zeroBoard), [])
  assert.deepEqual(resolveLevels(null, null), [])
})

test('柚子价格>0 但没有有效买卖档时也不顶替五档', () => {
  const half = {...liveBoard, bids: [{price: 0, volume: 0}], asks: [{price: 0, volume: 0}]}
  assert.equal(isTradableBoard(half), false)
  assert.deepEqual(resolveLevels({levels: []}, half), [])
})

test('资金净额五行按固定顺序给出，缺失为 null 而不是 0', () => {
  const rows = flowRows(liveBoard)
  assert.deepEqual(rows.map(r => r.key), ['main', 'super', 'large', 'mid', 'small'])
  assert.deepEqual(rows.map(r => r.label), ['主力', '超大单', '大单', '中单', '小单'])
  assert.equal(rows[0].value, 11000000)
  assert.equal(rows[2].value, -5000000)
  const empty = flowRows({})
  assert.ok(empty.every(r => r.value === null))
  assert.deepEqual(flowRows(null).map(r => r.value), [null, null, null, null, null])
})

test('比例条按最大绝对值归一，不超过 100%', () => {
  const rows = flowRows(liveBoard)
  const max = flowMax(rows)
  assert.equal(max, 160000000)
  assert.equal(flowBar(160000000, max), '100.0%')
  assert.equal(flowBar(-160000000, max), '100.0%')
  assert.equal(flowBar(0, max), '0.0%')
  assert.equal(flowBar(null, max), '0.0%')
  assert.equal(flowBar(5, 0), '0%')
})

test('sparkline：少于两个点返回空串，正常时生成路径', () => {
  assert.equal(sparkPath([]), '')
  assert.equal(sparkPath([{main: 1}]), '')
  assert.equal(sparkPath([{main: null}, {main: null}]), '')
  const path = sparkPath([{main: 0}, {main: 100}, {main: 50}])
  assert.match(path, /^M0\.0 32\.0 L60\.0 2\.0 L120\.0 17\.0$/)
})

test('复盘模式或非当日不发实时请求', () => {
  assert.equal(canRequestLive({readOnly: false, isToday: true}), true)
  assert.equal(canRequestLive({readOnly: true, isToday: true}), false)
  assert.equal(canRequestLive({readOnly: false, isToday: false}), false)
  assert.equal(canRequestLive({readOnly: true, isToday: false}), false)
})

test('全 0 的资金净额不算有效资金（开盘前/无成交不显示 0.00 亿）', () => {
  assert.equal(hasFlow(flowRows(liveBoard)), true)
  assert.equal(hasFlow(flowRows(zeroBoard)), false)
  assert.equal(hasFlow(flowRows({})), false)
  assert.equal(hasFlow([]), false)
  // 只有一个分类非 0 也算有资金
  assert.equal(hasFlow(flowRows({flows: {small: {net: 5}}})), true)
})

test('价格为 0 的空档置空（盘前不显示 0.00 买价和对应数量）', () => {
  const out = visibleLevels([
    { level: 1, ask: 16.0, ask_volume: 1766, bid: 16.0, bid_volume: 1766 },
    { level: 2, ask: 0, ask_volume: 0, bid: 0, bid_volume: 455 },
    { level: 3, ask: '0.00', ask_volume: 12, bid: null, bid_volume: null },
  ])
  assert.equal(out.length, 3)
  assert.deepEqual(out[0], { level: 1, ask: 16, ask_volume: 1766, bid: 16, bid_volume: 1766 })
  assert.deepEqual(out[1], { level: 2, ask: null, ask_volume: null, bid: null, bid_volume: null })
  assert.deepEqual(out[2], { level: 3, ask: null, ask_volume: null, bid: null, bid_volume: null })
  // 全部为空 → 没有可展示盘口
  assert.equal(out.some(l => l.ask != null || l.bid != null), true)
  const empty = visibleLevels([{ level: 1, ask: 0, ask_volume: 0, bid: 0, bid_volume: 0 }])
  assert.equal(empty.some(l => l.ask != null || l.bid != null), false)
  assert.deepEqual(visibleLevels(null), [])
})

test('报价头融合：柚子现价/涨幅/涨跌停价合成一条，盘前全 0 整条不显示', () => {
  const q = quoteHead(liveBoard)
  assert.deepEqual(q, {price: 17.0, pct: -5.71, high_limit: 18.7, low_limit: 15.3, source: 'youzi'})
  assert.equal(quoteHead(zeroBoard), null)
  assert.equal(quoteHead(null), null)
  // 涨跌停价缺失/为 0 → null，不造数
  const noLimits = quoteHead({...liveBoard, high_limit: 0, low_limit: null})
  assert.equal(noLimits.high_limit, null)
  assert.equal(noLimits.low_limit, null)
  assert.equal(quoteHead({...liveBoard, pct: 'bad'}).pct, null)
})

test('盘口事实表：量比量脉优先柚子补位，量脉没有的维度柚子补并标来源', () => {
  const ind = {status: 'ready', volume_ratio: 1.35}
  const board = {...liveBoard, volume_ratio: 9.9, turnover_rate: 3.2, bid_ratio: -12.5,
                 bid_diff: -800, outer: 52000, inner: 61000}
  const facts = boardFacts(ind, board)
  const byKey = Object.fromEntries(facts.map(f => [f.key, f]))
  assert.equal(byKey.volume_ratio.value, 1.35)
  assert.equal(byKey.volume_ratio.source, 'liangmai')
  assert.equal(byKey.turnover_rate.unit, '%')
  assert.equal(byKey.bid_diff.value, -800)
  assert.equal(byKey.outer.source, 'youzi')
  assert.deepEqual(facts.map(f => f.key), ['volume_ratio', 'turnover_rate', 'bid_ratio', 'bid_diff', 'outer', 'inner'])
  // 量脉量比缺失 → 柚子补位并标 youzi
  const fallback = boardFacts({status: 'ready'}, board)
  assert.equal(fallback[0].value, 9.9)
  assert.equal(fallback[0].source, 'youzi')
  // indicator 非 ready 时不采信
  assert.equal(boardFacts({status: 'stale', volume_ratio: 1.35}, board)[0].source, 'youzi')
  // 盘前全 0 柚子：只剩量脉量比，不摆一排 0
  const pre = boardFacts(ind, zeroBoard)
  assert.deepEqual(pre.map(f => f.key), ['volume_ratio'])
  // 两源都空 → 空表
  assert.deepEqual(boardFacts(null, null), [])
  assert.deepEqual(boardFacts(null, zeroBoard), [])
})

test('盘口只补取 warming 资源，收齐或到达退避上限即停止',async()=>{
  const {nextFrameDelay,frameClock}=await import('./fiveLevelModel.js')
  assert.deepEqual(Array.from({length:6},(_,i)=>nextFrameDelay({status:'warming'},i)),
    [2000,3000,5000,8000,12000,null])
  assert.equal(nextFrameDelay({status:'ready'},0),null)
  assert.equal(nextFrameDelay({status:'missing'},0),null)
  assert.equal(nextFrameDelay({status:'ready',refreshing:true,retry_after:8},0),8000)
  assert.equal(frameClock('2026-12-18T09:31:01+08:00'),'09:31:01')
  assert.equal(frameClock('09:31:00'),'09:31:00')
  assert.equal(frameClock(null),'未核时')
})
