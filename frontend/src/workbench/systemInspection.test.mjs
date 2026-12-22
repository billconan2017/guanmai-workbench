import test from 'node:test'
import assert from 'node:assert/strict'
import {inspectionModel} from './system/inspectionModel.js'

const day = '2026-12-08'
const now = new Date('2026-12-09T09:31:00+08:00')
const at = hm => day + 'T' + hm + '+08:00'
const audit = (hm, sample, extra = {}) => ({asof: at(hm), market: {sample}, ...extra})
const dayRecord = {day, asof: at('15:01:20'), return_pct: -0.84,
  status: '收盘估值已核对', valuation_checks: {'15:00': {}}}
const make = (account, extras = {}) => inspectionModel({day, now, account, ...extras})

test('compresses lunch and retains multiple audits in one minute, with missing distinct from zero', () => {
  const rows = [audit('09:35:44', 0), audit('09:35:05', 5060), audit('12:42:00', 0),
    audit('13:00:08', 832), audit('13:01:11', 5000), audit('13:03:00', 0, {market:{active:false, sample:0}}),
    audit('09:32:22', 5050)]
  const m = make({audit: rows, days: [dayRecord]})
  assert.equal(m.minutes.length, 240)
  assert.deepEqual([m.minutes[0].label, m.minutes[119].label, m.minutes[120].label, m.minutes.at(-1).label],
    ['09:30', '11:29', '13:00', '14:59'])
  assert.equal(m.minutes[5].observations.length, 2)
  assert.equal(m.minutes[5].band, 'block')
  assert.equal(m.minutes[5].row.asof, at('09:35:44'))
  assert.equal(m.minutes[120].band, 'warn')
  assert.equal(m.minutes[121].band, 'pass')
  assert.equal(m.minutes[122].band, 'unseen')
  assert.equal(m.minutes[123].band, 'unseen')
  assert.deepEqual([m.market.total, m.market.fresh, m.market.zero, m.market.partial, m.market.rate],
    [4, 2, 1, 1, 50])
})

test('all-day denominator survives the 360-round detail cap without labelling unseen minutes as failures', () => {
  const m = make({quality_day: day, market_quality: [
    {rounds: 200, insufficient: 15, first: at('09:35:15'), last: at('11:29:48')},
    {rounds: 175, insufficient: 9, first: at('13:01:22'), last: at('14:59:15')},
  ], audit: [audit('14:59:15', 5100), audit('13:01:22', 0)]})
  assert.equal(m.market.total, 375)
  assert.equal(m.market.fresh, 351)
  assert.equal(m.market.unavailable, 24)
  assert.equal(m.market.rate, 93.6)
  assert.equal(m.market.through, at('14:59:15'))
  assert.deepEqual([m.market.zero, m.market.partial, m.missingDetails], [null, null, 373])
  assert.equal(m.minutes[5].band, 'unseen')
  assert.equal(make({quality_day:'2026-12-09', market_quality:[{rounds:500,insufficient:1}]}).market.total, 0)
})

test('last-round candidate counts are by symbol and never include holding exits or processed signals as blockers', () => {
  const last = audit('14:59:07', 5000, {decisions: [
    {code:'123456', state:'blocked', reason:'仅持仓'},
    {code:'600190', signal_id:3, state:'bought'},
    {code:'600191', signal_id:4, state:'waiting', reason:'等待报价'},
    {code:'600191', signal_id:5, state:'filtered', reason:'买入价偏离'},
    {code:'600192', signal_id:6, state:'processed'},
  ]})
  // This is a past-day review: the close-valuation freeze only applies in review mode.
  const m = make({days:[dayRecord], audit:[last, audit('09:30:01',4000)]}, {historicalView:true})
  assert.deepEqual([m.candidates,m.blockedCount,m.blockedAt], [3,1,last.asof])
  assert.deepEqual(m.blocked, [{reason:'买入价偏离',count:1}])
  assert.match(m.summary, /3 只候选.*买入价偏离.*成交 0 笔.*-0.84%/)
  assert.equal(m.freezeTime, '15:00:00')
})

test('historical is review-mode only: a live resolved trading day that precedes today is not historical', () => {
  // Live mode rolls day down to display_date (e.g. a Friday shown over a weekend); that day is
  // legally earlier than today but must still render the live collector status, not a frozen view.
  const live = inspectionModel({day, account: {}, now: new Date('2026-12-13T10:00:00+08:00'), historicalView: false})
  assert.equal(live.historical, false)
  const review = inspectionModel({day, account: {}, now: new Date('2026-12-13T10:00:00+08:00'), historicalView: true})
  assert.equal(review.historical, true)
})

test('historical orders use only the same campaign and time; selected historical day omits current collector status', () => {
  const order = (timestamp, code, id, side, shares, extra = {}) =>
    ({at:timestamp, code, position_id:id, side, shares, ...extra})
  const rows = [
    order('2026-12-09T09:31:00+08:00','600198','c','buy',400,{evidence:{rule_version:'future'}}),
    order(at('13:10:00'),'600198','a','sell',300, {action:'reduce'}),
    order(at('09:35:00'),'600198','c','sell',200, {action:'reduce'}),
    order('2026-12-07T09:45:00+08:00','600198','a','buy',800,{evidence:{rule_version:'as-bought'}}),
    order(at('13:20:00'),'600198','a','sell',200,{evidence:{remaining_shares:300,rule_version:'archived'}}),
  ]
  const m = make({orders:rows, positions:[{code:'600198',shares:900}]},
    {feed:{recent:[{code:'600198',day:'2026-12-09'}]}})
  assert.equal(m.orders.length,3)
  assert.deepEqual(m.orders.map(x=>[x.remainingShares,x.ruleVersion,x.versionBasis]),[
    [null,null,null],[500,'as-bought','建仓记录'],[300,'archived','本笔记录'],
  ])
  assert.ok(m.orders[1].x > 50 && m.orders[1].x < 55)
  assert.equal(m.feedSummary.stale,null)
  assert.deepEqual(m.feedRows,[])
})

test('collector expected bars account for native frequency, data date, open, lunch and close', () => {
  const row = (code, frequency, source, checked, status='stale') => ({
    code, day, frequency, source_time:at(source), checked_at:at(checked), rows:12, status,
  })
  const feed = {active_watches:2,max_watch:16,limits:{automatic_codes:8},last_tick:at('15:00:00'), recent:[
    row('000001','1m','09:31:00','09:32:00'), row('000001','1m','11:27:00','12:30:00'),
    row('000002','5m','11:30:00','12:30:00','fresh'),row('000003','5m','11:30:00','13:05:00'),
    row('000004','1m','14:58:00','15:35:00'),row('000005','5m','14:55:00','15:35:00'),
    {...row('000006','5m','14:55:00','15:35:00'), day:'2026-12-07'},
  ]}
  const m=make({positions:[{code:'000001',shares:100},{code:'000002',shares:0}]}, {now:at('15:35:00'),feed})
  const by=Object.fromEntries(m.feedRows.map(r=>[r.code,r]))
  assert.deepEqual([by['000001'].expected,by['000001'].staleAtCheckMinutes,by['000001'].staleMinutes],[121,3,123])
  assert.equal(by['000001'].statusLabel, 'stale 123 分钟')
  assert.equal(by['000002'].expected,24)
  assert.deepEqual([by['000003'].expected,by['000003'].staleAtCheckMinutes],[25,5])
  assert.deepEqual([by['000004'].expected,by['000005'].expected],[241,48])
  assert.deepEqual([m.feedSummary.holders,m.feedSummary.tracked,m.feedSummary.stale,m.feedSummary.watched],[1,5,5,2])
})

test('missing selected date and unverified close stay unknown even when the live account has a balance', () => {
  const m=make({days:[{day:'2026-12-09',return_pct:25}],return_pct:25,orders:[],
    audit:[{asof:'2026-12-09T01:45:00Z',market:{sample:0}}]})
  assert.match(m.summary,/无法核验/)
  assert.equal(m.candidates,null)
  assert.equal(m.market.rate,null)
  assert.equal(m.freezeTime,null)
  assert.equal(make({days:[{...dayRecord,status:'收盘估值待核验'}]}).freezeTime,null)
})

test('a new legacy holding of the same symbol does not inherit its earlier campaign rule version', () => {
  const m = make({orders:[
    {at:'2026-12-01T09:40:00+08:00',code:'600198',side:'buy',shares:200,evidence:{rule_version:'old'}},
    {at:'2026-12-02T10:10:00+08:00',code:'600198',side:'sell',shares:200},
    {at:at('10:15:00'),code:'600198',side:'buy',shares:300},
  ]})
  assert.equal(m.orders[0].remainingShares, 300)
  assert.equal(m.orders[0].ruleVersion, null)
})

test('stalled heartbeat is separate from missing due native bars; lunch and publication grace do not age bars', () => {
  const snapshot = (code, frequency, source) => ({
    day, code, status:'fresh', frequency, rows:12, source_time:at(source), checked_at:at(source),
  })
  const feed = {running:true, leader:true, interval_seconds:3, last_tick:at('11:30:00'), recent:[
    snapshot('000111','1m','11:30:00'),snapshot('000222','5m','11:30:00'),
  ]}
  const evaluate = hm => make({}, {now:at(hm),feed})
  const lunch = evaluate('12:20:00')
  assert.equal(lunch.feedSummary.heartbeatLate,true)
  assert.equal(lunch.feedSummary.heartbeatAgeSeconds,3000)
  assert.equal(lunch.feedSummary.stale,0)
  assert.equal(evaluate('13:01:04').feedSummary.stale,0)
  const minute = evaluate('13:01:05')
  assert.equal(minute.feedSummary.stale,1)
  assert.deepEqual([minute.feedRows[0].sourceStatus,minute.feedRows[0].status,minute.feedRows[0].staleMinutes],
    ['fresh','stale',1])
  assert.equal(evaluate('13:04:59').feedSummary.stale,1)
  assert.equal(evaluate('13:05:05').feedSummary.stale,2)
  feed.last_tick=at('16:00:00')
  feed.recent=[snapshot('000123','1m','15:00:00')]
  assert.equal(evaluate('16:00:10').feedSummary.heartbeatLate,false)
  assert.equal(evaluate('16:00:10').feedSummary.stale,0)
  delete feed.last_tick
  assert.equal(evaluate('16:00:10').feedSummary.heartbeatUnknown,true)
})
