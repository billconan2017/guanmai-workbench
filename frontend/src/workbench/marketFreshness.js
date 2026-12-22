const shanghai = new Intl.DateTimeFormat('sv-SE', {
  timeZone: 'Asia/Shanghai', dateStyle: 'short', timeStyle: 'medium', hourCycle: 'h23',
})
const weekday = new Intl.DateTimeFormat('en-US', {timeZone: 'Asia/Shanghai', weekday: 'short'})

// Source APIs use both offset-qualified ISO strings and Shanghai wall-clock timestamps.
export function sourceStamp(at, day) {
  if (typeof at !== 'string') return null
  const input = /^\d{2}:\d{2}(?::\d{2})?$/.test(at) && day ? day+'T'+at : at
  if (!/^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}/.test(input)) return null
  const iso = input.trim().replace(' ', 'T')
  const ms = Date.parse(/(?:Z|[+-]\d{2}:?\d{2})$/i.test(iso) ? iso : iso+'+08:00')
  if (!Number.isFinite(ms)) return null
  const full = shanghai.format(ms)
  return {ms, full, date: full.slice(0,10), clock: full.slice(-8)}
}

export const sourceAfter = (stamp, asOfMs) => stamp != null && stamp.ms > asOfMs

// Minute bars stream during continuous trading in the selected Shanghai session.
export function minuteSessionOpen(session, day, now) {
  if (session?.state !== 'open' || session.today !== day) return false
  const local = shanghai.format(now)
  const hm = local.slice(-8,-3)
  return local.slice(0,10) === day && (hm >= '09:30' && hm < '11:30' || hm >= '13:00' && hm < '15:00')
}

export function freshness({at, day, interval = 180, archive = false, archiveLabel = '收盘归档',
  openDay, loading = false, sectorClock = false, now = Date.now()}) {
  const stamp = sourceStamp(at, day)
  const today = shanghai.format(now).slice(0,10)
  const hm = shanghai.format(now).slice(-8,-3)
  const old = Boolean(day && day < today)
  const closed = openDay === false || ['Sat','Sun'].includes(weekday.format(now)) ||
    hm < '09:15' || (hm >= '11:30' && hm < '13:00') || hm >= '15:00'
  const result = (state, label) => ({state, label, stamp})
  if (loading) return result('loading', '刷新中')
  if (!stamp) return result('missing', !old && !archive && closed ? '休市 · 暂无快照' : '数据时间待采')
  if (sourceAfter(stamp,now) || (day && day > today)) return result('missing', '数据时间待核')
  if (archive || old) return result('archive', archiveLabel)
  if (closed) return result('closed', '休市')
  const age = (now - stamp.ms) / 1000
  if (sectorClock && age>90) {
    if (age<=300) return result('lagging','滞后 '+Math.floor(age)+' 秒')
    return result('stale','stale '+Math.floor(age/60)+' 分钟（数据时间 '+(stamp.date===today?stamp.clock:stamp.full)+'）')
  }
  if (sectorClock) return result('live', stamp.clock.slice(0,5)+' 实时')
  if (stamp.date !== today || age > 2 * interval) {
    const minutes = Math.floor(age / 60)
    return result('stale', 'stale '+minutes+' 分钟（数据时间 '+(stamp.date===today?stamp.clock:stamp.full)+'）')
  }
  return result('live', stamp.clock.slice(0,5)+' 实时')
}

function suggestedAction(reason, archived) {
  if (reason.includes('未提供') || reason.includes('不提供')) return '可在「数据与证据」核对来源提供的字段'
  if (archived || reason.includes('收盘')) return '核对该交易日归档和来源时间'
  return '可重新读取最新截面，并在「数据与证据」核对来源'
}

export function gapDetails(gaps = [], archived = false) {
  const entries = Array.isArray(gaps) ? gaps :
    Object.entries(gaps || {}).map(([source, value]) => typeof value === 'string' ? {source, reason:value} : {source,...value})
  const unique = new Map()
  for (const entry of entries) {
    if (!entry) continue
    let source, reason, action
    if (typeof entry === 'string') {
      const parts = entry.match(/^([a-z_][a-z0-9_]*)\s*[：:]\s*(.+)$/i)
      source = parts?.[1] || ''
      reason = parts?.[2] || entry
    } else {
      source = entry.source || entry.api || ''
      reason = entry.reason || entry.message || ''
      action = entry.action
    }
    if (!source && !reason) continue
    const key = source+' '+reason
    unique.set(key, {key, source, reason, action:action || suggestedAction(reason, archived)})
  }
  return [...unique.values()]
}
