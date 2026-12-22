// Account and collector timestamps are Shanghai time. An explicit offset can also
// occur on archived records (including UTC from PostgreSQL).
const shanghaiClock = new Intl.DateTimeFormat('sv-SE', {
  timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit',
  hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
})

export function localTime(value) {
  if (!value) return ''
  if (typeof value === 'string') {
    const stamp = value.replace('T', ' ')
    if ((!/(?:Z|[+-]\d\d:?\d\d)$/i.test(stamp) || stamp.endsWith('+08:00')) &&
        /^\d{4}-\d\d-\d\d \d\d:\d\d/.test(stamp)) return stamp.slice(0, 19)
  }
  const time = new Date(value)
  return Number.isFinite(+time) ? shanghaiClock.format(time) : ''
}

function timeNumber(value) {
  const text = String(value).replace(' ', 'T')
  return Date.parse(/(?:Z|[+-]\d\d:?\d\d)$/i.test(text) ? text : text + '+08:00')
}

function minuteOfDay(stamp) {
  return stamp ? Number(stamp.slice(11, 13)) * 60 + Number(stamp.slice(14, 16)) : NaN
}

function axisMinute(minute) {
  if (minute >= 570 && minute < 690) return minute - 570
  if (minute >= 780 && minute < 900) return minute - 780 + 120
  return null
}

const count = value => Number.isInteger(value) && value >= 0 ? value : null
const percent = (part, total) => total > 0 ? Math.round(1000 * part / total) / 10 : null

function snapshotSeries(rows, sessions) {
  const minutes = Array.from({length: 240}, (_, i) => {
    const minute = (i < 120 ? 570 : 660) + i
    const time = [Math.floor(minute / 60), minute % 60].map(n => String(n).padStart(2, '0')).join(':')
    return {x: i * 100 / 240, label: time, band: 'unseen', row: null, observations: []}
  })
  let detailCount = 0, observedFresh = 0, zero = 0, partial = 0
  let first = '', last = ''
  for (const row of rows) {
    const stamp = localTime(row.asof)
    const minute = minuteOfDay(stamp)
    const index = axisMinute(minute)
    const n = count(row.market?.sample)
    if (index === null || n === null || row.market.active === false) continue
    const slot = minutes[index]
    slot.observations.push(row)
    // Input is sorted chronologically. Keep all real checks for the tooltip.
    slot.row = row
    slot.band = n === 0 ? 'block' : n < 1000 ? 'warn' : 'pass'
    if (minute < 575) continue   // Same denominator as the server's session_quality.
    detailCount++
    if (!first) first = row.asof
    last = row.asof
    if (n >= 1000) observedFresh++
    else if (n === 0) zero++
    else partial++
  }
  const summaries = (sessions || []).filter(s => count(s.rounds) !== null &&
    count(s.insufficient) !== null && s.insufficient <= s.rounds)
  const total = summaries.length ? summaries.reduce((sum, s) => sum + s.rounds, 0) : detailCount
  const covered = detailCount === total
  const fresh = covered ? observedFresh : summaries.reduce((sum, s) => sum + s.rounds - s.insufficient, 0)
  const stamps = summaries.flatMap(s => [s.first, s.last]).filter(Boolean).sort((a, b) => timeNumber(a) - timeNumber(b))
  return {minutes, market: {total, fresh, rate: percent(fresh, total), zero: covered ? zero : null,
    partial: covered ? partial : null, unavailable: total - fresh, from: stamps[0] || first,
    through: stamps.at(-1) || last, detailCount}}
}

function candidateReasons(round) {
  if (!Array.isArray(round?.decisions)) return {candidates: null, blockedCount: null, blocked: []}
  const byCode = new Map()
  for (const decision of round.decisions) {
    if (decision.signal_id != null && decision.code) byCode.set(decision.code, decision)
  }
  const counts = new Map()
  for (const d of byCode.values()) {
    if (d.state === 'bought' || d.state === 'processed') continue
    const reason = d.reason || '未记录原因'
    counts.set(reason, (counts.get(reason) || 0) + 1)
  }
  const blocked = Array.from(counts, ([reason, value]) => ({reason, count: value}))
    .sort((a, b) => b.count - a.count || a.reason.localeCompare(b.reason, 'zh-CN'))
  return {candidates: byCode.size, blocked, blockedCount: blocked.reduce((n, b) => n + b.count, 0)}
}

// The live account contains fills across dates. Walk only fills visible by the
// selected date, tracking campaigns by position id. Old sells can lack evidence.
function orderTimeline(allOrders, day) {
  const states = new Map()
  const orders = []
  const visible = (allOrders || []).filter(o => o.code && o.at && localTime(o.at).slice(0, 10) <= day)
    .slice().sort((a, b) => timeNumber(a.at) - timeNumber(b.at))
  for (const order of visible) {
    const stamp = localTime(order.at)
    const key = order.position_id == null ? order.code : order.code + ':' + order.position_id
    const previous = states.get(key)
    const buy = order.side === 'buy'
    const opens = buy && (order.action === 'open' ||
      (!order.action && (!previous || previous.balance === 0)))
    const before = opens ? null : previous
    const eventVersion = order.evidence?.rule_version ?? order.rule_version
    const shares = count(order.shares)
    let balance = count(order.evidence?.remaining_shares)
    // Without a known opening balance, a historic add/reduction alone cannot
    // establish the remaining shares. Explicit close records do establish zero.
    if (balance === null && shares !== null) {
      if (opens) balance = shares
      else if (order.action === 'close') balance = 0
      else if (before?.balance != null) {
        const after = before.balance + (buy ? shares : -shares)
        if (after >= 0) balance = after
      }
    }
    const entryVersion = buy && eventVersion ? eventVersion : before?.entryVersion
    states.set(key, {balance, entryVersion})
    if (stamp.slice(0, 10) !== day) continue
    const minute = minuteOfDay(stamp)
    const position = axisMinute(minute)
    const x = minute === 900 ? 100 : position === null ? null :
      (position + (Number(stamp.slice(17, 19)) || 0) / 60) * 100 / 240
    orders.push({...order, x, remainingShares: balance,
      ruleVersion: eventVersion || entryVersion || null,
      versionBasis: eventVersion ? '本笔记录' : entryVersion ? '建仓记录' : null})
  }
  return orders
}

function tradingMinutes(minute) {
  return Math.min(120, Math.max(0, minute - 570)) + Math.min(120, Math.max(0, minute - 780))
}

function expectedBars(day, checkedAt, frequency) {
  const minute = minuteOfDay(checkedAt)
  if (!day || !checkedAt || !['1m', '5m'].includes(frequency)) return null
  if (day > checkedAt.slice(0, 10)) return null
  const elapsed = day < checkedAt.slice(0, 10) ? 240 : tradingMinutes(minute)
  if (frequency === '5m') return Math.floor(elapsed / 5)
  return elapsed + (day < checkedAt.slice(0, 10) || minute >= 570 ? 1 : 0)
}

// Match the collector's five-second publication allowance and native bar ends.
// At 13:00 the last completed bar in both frequencies still belongs to 11:30.
function nativeDue(day, frequency, nowMs) {
  const dueAt = localTime(new Date(nowMs - 5000))
  const minute = minuteOfDay(dueAt)
  if (dueAt.slice(0, 10) !== day || !['1m','5m'].includes(frequency)) return null
  if (minute < (frequency === '5m' ? 575 : 570)) return null
  if (minute >= 900) return 900
  if (minute >= 690 && minute < (frequency === '5m' ? 785 : 781)) return 690
  return frequency === '5m' ? Math.floor(minute / 5) * 5 : minute
}

function collectorView(feed, account, day, historical, nowMs) {
  const empty = {stale: null, tracked: null, holders: null, watched: null, watchLimit: null,
    autoLimit: null, lastCheck: null, heartbeatLate: false, heartbeatAgeSeconds: null,
    heartbeatLimitSeconds: null, heartbeatUnknown: true}
  if (historical || !feed) return {feedRows: [], feedSummary: empty}
  const unique = new Map()
  // This endpoint returns at most 16 recent attempts, potentially across dates.
  for (const row of feed.recent || []) {
    if (row?.day !== day || !row.code) continue
    if (!unique.has(row.code) || timeNumber(row.checked_at) > timeNumber(unique.get(row.code).checked_at)) unique.set(row.code, row)
  }
  const labels = {fresh: '正常', stale: 'stale', pending: '等待采集', closed: '休市',
    empty: '无行情', missing: '缺数据', error: '采集失败', partial: '部分数据'}
  const feedRows = [...unique.values()].sort((a, b) => timeNumber(b.checked_at) - timeNumber(a.checked_at)).map(row => {
    const checked = localTime(row.checked_at), source = localTime(row.source_time)
    const comparable = checked && source && source.slice(0, 10) === day && checked.slice(0, 10) >= day
    const checkedMinute = checked.slice(0, 10) === day ? minuteOfDay(checked) : 900
    const sourceMinute = minuteOfDay(source)
    const due = nativeDue(day, row.frequency, nowMs)
    const staleAtCheckMinutes = comparable ? Math.max(0, tradingMinutes(checkedMinute) - tradingMinutes(sourceMinute)) : null
    const staleMinutes = comparable && due !== null ? Math.max(0, tradingMinutes(due) - tradingMinutes(sourceMinute)) : null
    const expected = row.status === 'closed' ? 0 : expectedBars(day, checked, row.frequency)
    const dueExpected = due === null ? null :
      (row.frequency === '5m' ? Math.floor(tradingMinutes(due) / 5) : tradingMinutes(due) + 1)
    const checkedMs = timeNumber(row.checked_at)
    const checkedAgeSeconds = Number.isFinite(checkedMs) ? Math.max(0, Math.floor((nowMs - checkedMs) / 1000)) : null
    let status = row.status
    if (status === 'fresh' && due !== null) {
      if (!comparable) status = 'missing'
      else if (sourceMinute < due) status = 'stale'
    }
    const tone = ['error', 'missing', 'empty'].includes(status) ? 'block' :
      ['stale', 'partial', 'pending'].includes(status) ? 'warn' : status === 'fresh' ? 'pass' : 'unseen'
    return {...row, status, sourceStatus:row.status, expected, dueExpected, staleMinutes, staleAtCheckMinutes,
      checkedAgeSeconds, tone, statusLabel: status === 'stale' && staleMinutes !== null ?
        'stale ' + staleMinutes + ' 分钟' : labels[status] || status || '未记录'}
  })
  const tick = timeNumber(feed.last_tick)
  const heartbeatAgeSeconds = Number.isFinite(tick) ? Math.max(0, Math.floor((nowMs - tick) / 1000)) : null
  // A request can legitimately occupy one 25-second provider timeout.
  const heartbeatLimitSeconds = Math.max(30, (count(feed.interval_seconds) || 3) * 3)
  return {feedRows, feedSummary: {tracked: feedRows.length, stale: feedRows.length ? feedRows.filter(r => r.status === 'stale').length : null,
    heartbeatAgeSeconds, heartbeatLimitSeconds, heartbeatLate: heartbeatAgeSeconds !== null && heartbeatAgeSeconds > heartbeatLimitSeconds,
    heartbeatUnknown: heartbeatAgeSeconds === null,
    holders: Array.isArray(account?.positions) ? new Set(account.positions.filter(p => p.shares > 0).map(p => p.code)).size : null,
    watched: count(feed.active_watches), watchLimit: count(feed.max_watch), autoLimit: count(feed.limits?.automatic_codes),
    lastCheck: feed.last_tick || null}}
}

export function inspectionModel({day, account, feed = null, now = new Date(), historicalView = false}) {
  // Historical is a review-mode concern only. In live mode `day` is the resolved latest
  // trading day (display_date on weekends/holidays), which can legally precede today, so a
  // plain `day < now` comparison must not flip the page into a frozen historical view.
  const historical = historicalView
  const daily = account?.days?.find(d => d.day === day) || null
  const rows = (account?.audit || []).filter(r => localTime(r.asof).slice(0, 10) === day)
    .slice().sort((a, b) => timeNumber(a.asof) - timeNumber(b.asof))
  const selectedSummaries = account?.quality_day === day ? account.market_quality : []
  const {minutes, market} = snapshotSeries(rows, selectedSummaries)
  const last = rows.at(-1)
  const decisions = candidateReasons(last || daily)
  const orders = orderTimeline(account?.orders, day)
  const asof = [daily?.asof, last?.asof, orders.at(-1)?.at].filter(Boolean)
    .sort((a, b) => timeNumber(a) - timeNumber(b)).at(-1) || null
  const freezeTime = historical && daily?.status === '收盘估值已核对' && daily?.valuation_checks?.['15:00'] ? '15:00:00' : null
  const known = !!daily || rows.length > 0 || orders.length > 0
  let summary = '该日没有账户执行记录，候选、成交与权益无法核验。'
  if (known) {
    const c = decisions.candidates === null ? '候选数未留存' : decisions.candidates + ' 只候选'
    const top = decisions.blocked[0]
    const cause = top ? top.count + ' 只因「' + top.reason + '」受阻' :
      market.unavailable ? market.unavailable + ' 轮快照不足' : daily?.note ||
      (orders.length ? '末轮无候选拦截' : decisions.candidates === 0 ? '末轮未登记候选' : '未留存未成交归因')
    const equity = daily?.return_pct ?? last?.return_pct
    summary = c + '，' + cause + '，成交 ' + orders.length + ' 笔，权益' +
      (Number.isFinite(equity) ? (equity > 0 ? ' +' : ' ') + equity.toFixed(2) + '%' : '收益未留存') + '。'
  }
  return {historical, daily, asof, summary, ...decisions, blockedAt: last?.asof || daily?.asof || null,
    market, minutes, orders, freezeTime, missingDetails: Math.max(0, market.total - market.detailCount),
    ...collectorView(feed, account, day, historical, now instanceof Date ? +now : timeNumber(now))}
}
