import {sourceAfter,sourceStamp} from './marketFreshness.js'
const poolApis = {limit_up:'stockpool_limit_up', broken:'stockpool_broken_board'}
const valid = v => typeof v === 'number' && Number.isFinite(v) && v >= 0
const field = (value, at, source) => ({value:valid(value) ? value : null, at, source})
const sourceFor = (report, api) => report?.sources?.find(row => row.api === api && ['ready', 'local'].includes(row.status))
const millis = at => Number.isFinite(Date.parse(at)) ? Date.parse(at) : 0
const timeOf = f => f.value == null ? 0 : millis(f.at)
const shDay = new Intl.DateTimeFormat('sv-SE', {timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit'})

function poolCount(key, day, panel, report, clock) {
  const api = poolApis[key]
  const availability = panel?.source_availability?.[api]?.present
  const rows = panel?.[key]
  const source = sourceFor(report, api)
  // market-mood counts are dated by their evidence partition. Its pool reader
  // does not check row dates on a later backfill; prefer the validated panel there.
  const reportAt = millis(source?.fetched_at)
  const reportValue = field(reportAt && shDay.format(reportAt) === day ? report?.[key] : null, source?.fetched_at, api)
  const eligible = Array.isArray(rows) && panel.status !== 'missing' && availability !== false
  const codes = eligible ? new Set(rows.map(r=>r?.code).filter(c=>/^\d{6}$/.test(c))) : null
  const sourceTime = panel?.source_times?.[api]?.at
  const poolAt = sourceTime || panel?.updated_at
  const verified = eligible && (!sourceTime || clock(sourceTime, api)) && (codes.size > 0 || (!rows.length && availability === true))
  if (verified) {
    // updated_at applies to the whole snapshot; use the pool's own timestamp
    // when its independent report agrees, rather than advancing it on a poll.
    if (reportValue.value != null && (timeOf(reportValue) > millis(poolAt) || (!sourceTime && reportValue.value === codes.size))) return reportValue
    return field(codes.size, poolAt, api)
  }
  if (reportValue.value != null && (availability !== false || timeOf(reportValue) > millis(panel.updated_at))) return reportValue

  // The date-qualified emotion report may explicitly report a numeric zero.
  const emotionKey = key === 'broken' ? 'broken_count' : 'limit_up_count'
  if (panel?.source_availability?.anomaly_emotion_cycle?.present && valid(panel.emotion?.[emotionKey]))
    return field(panel.emotion[emotionKey], panel.updated_at, 'anomaly_emotion_cycle')
  return field(null, null, api)
}

function ladderFields(day, panel, report) {
  const rows = panel?.limit_up
  const present = panel?.source_availability?.stockpool_limit_up?.present
  if (Array.isArray(rows) && panel.status !== 'missing' && present !== false && (rows.length || present === true)) {
    const byCode = new Map()
    let unidentified = 0
    for (const row of rows) {
      if (!/^\d{6}$/.test(row?.code)) { unidentified++; continue }
      const height = Number.isInteger(row.limit_height) && row.limit_height >= 1 ? row.limit_height : null
      if (!byCode.has(row.code)) byCode.set(row.code, height)
      else if (byCode.get(row.code) !== height) byCode.set(row.code, null)
    }
    const known = [...byCode.values()].filter(h=>h != null)
    const missing = unidentified + byCode.size - known.length
    return {height:known.length ? Math.max(...known) : null,
      consecutive:known.length || !missing ? known.filter(h=>h>=2).length : null, missing}
  }
  const stamp = millis(sourceFor(report,'stockpool_limit_up')?.fetched_at)
  if (stamp && shDay.format(stamp) === day && report.limit_up > 0 && report.height_missing === 0)
    return {height:report.height,consecutive:report.consecutive,missing:0}
  return {height:null,consecutive:null,missing:null}
}

export function resolveMoodFields(day, rawReport, rawPanel, errors = [], now = Date.now()) {
  const clockGaps=[]
  function accepted(at,source) {
    if (!sourceAfter(sourceStamp(at,day),now)) return true
    clockGaps.push(source+'：采集时间超前，等待重新核验')
    return false
  }
  const report = rawReport?.day === day ? {...rawReport,
    sources:(rawReport.sources||[]).filter(r=>accepted(r.fetched_at,r.api))} : null
  const panel = rawPanel?.day === day && accepted(rawPanel.updated_at,'mood-snapshot') ? rawPanel : null
  const quote = sourceFor(report, 'market_snapshot_all')
  const breadthField = key => field(quote && report.sample > 0 ? report[key] : null, quote?.fetched_at, 'market_snapshot_all')
  const up = breadthField('up'), down = breadthField('down'), sample = breadthField('sample')
  const limit = poolCount('limit_up',day,panel,report,accepted), broken = poolCount('broken',day,panel,report,accepted)
  const denominator = limit.value != null && broken.value != null ? limit.value + broken.value : null
  const seal = denominator > 0 ? Math.round(1000 * limit.value / denominator) / 10 : null
  const breadth = up.value != null && sample.value > 0 ? Math.round(1000 * up.value / sample.value) / 10 : null
  let state = null
  if (breadth != null && seal != null) {
    if (breadth >= 60 && seal >= 70) state = '上涨扩散'
    else if (breadth < 40 || seal < 50) state = '分歧偏大'
    else state = '多空分化'
  }
  const stamp = [limit, broken, up, down].filter(f=>timeOf(f)).sort((a,b)=>timeOf(a)-timeOf(b))[0]?.at
  // A breadth outage and partial pool updates have independent source clocks.
  const poolReceipts = Object.entries(panel?.source_times || {}).filter(([api,receipt]) =>
    api.startsWith('stockpool_') && panel.source_availability?.[api]?.present === true &&
    sourceStamp(receipt.at, day)?.date === day && accepted(receipt.at, api))
  const poolAt = poolReceipts.map(([,receipt])=>receipt.at).concat([limit,broken].filter(timeOf).map(f=>f.at))
    .filter(Boolean).sort((a,b)=>millis(b)-millis(a))[0]
  const gaps = [...new Set([...(panel?.gaps || []), ...errors, ...clockGaps])]
  if (report && up.value == null && !gaps.some(g=>g.startsWith('market_snapshot_all')))
    gaps.push('market_snapshot_all：所选日没有有效广度样本')
  const ladder = ladderFields(day,panel,report)
  if (ladder.missing > 0) gaps.push('stockpool_limit_up：'+ladder.missing+' 条记录缺有效连板高度，已按确有高度的样本统计')
  return {up,down,sample,limit,broken,seal,breadth,state,stamp,poolAt,gaps,ladder}
}

export function moodMetricRows(model) {
  const {limit,broken,seal} = model
  return [
    {key:'limit_up',label:'涨停',value:limit.value,unit:'家',tone:'up',source:limit.source,at:limit.at},
    {key:'broken',label:'炸板',value:broken.value,unit:'家',tone:'warn',source:broken.source,at:broken.at,note:broken.value === 0 ? '尚无炸板' : ''},
    {key:'seal_rate',label:'封板占比',value:seal,unit:'%',tone:'info',source:'涨停 ÷（涨停 + 炸板）',
      note:seal == null && broken.value === 0 && limit.value === 0 ? '尚无炸板' : ''}
  ]
}
