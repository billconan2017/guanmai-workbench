const isoDay = /^\d{4}-\d{2}-\d{2}$/
const shClock = new Intl.DateTimeFormat('en-GB', {
  timeZone:'Asia/Shanghai', hour:'2-digit', minute:'2-digit', hourCycle:'h23',
})
const shStamp = new Intl.DateTimeFormat('sv-SE', {
  timeZone:'Asia/Shanghai', year:'numeric', month:'2-digit', day:'2-digit',
  hour:'2-digit', minute:'2-digit', second:'2-digit', hourCycle:'h23',
})

export function panelWindow(day, mode, session, now = Date.now()) {
  if (mode === 'review' || !session || session.today !== day || session.state !== 'open') return 'archive'
  const time = shClock.format(now)
  return time >= '09:15' && time < '15:00' ? 'intraday' : 'archive'
}

export function completedDay(page, day, mode, session, previous, now = Date.now()) {
  if (mode === 'review') return day
  if (!session) return null
  // A `day` that differs from the calendar's natural today is already a resolved
  // trading day (a prior-session display date or a hand-picked history day): show it
  // as-is rather than rolling back a second time.
  if (session.today !== day) return day
  if (session.state !== 'open') return session.display_date || null
  const deadline = page === 'dragon' ? '18:40' : '15:35'
  return shClock.format(now) < deadline ? previous : day
}

export function olderPartitions(index, api, day, previous) {
  const days = [previous, ...(index?.panels?.[api] || [])].filter(d => isoDay.test(d) && d < day && (!previous || d <= previous))
  return [...new Set(days)].sort().reverse()
}

export function hasPanelData(panel, day, api) {
  if (!panel || panel.day !== day || !['ready','partial'].includes(panel.status)) return false
  const fields = api === 'lhb-daily' ? ['items','branches']
    : api === 'intraday-monitor' ? ['new_extremes','turnover_surge','volume_surge_days','day_streaks']
    : ['sectors','stocks']
  return fields.some(field => Array.isArray(panel[field]) && panel[field].length > 0)
}

function sourceStamp(value) {
  if (typeof value !== 'string') return ''
  if (/^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}$/.test(value)) return value.replace('T',' ')
  const epoch = Date.parse(value)
  return Number.isFinite(epoch) ? shStamp.format(epoch) : ''
}

export function isClosingPanel(panel, day, api) {
  if (!hasPanelData(panel,day,api)) return false
  if (panel.source_window?.kind) return panel.source_window.kind === 'eod'
  const stamp = sourceStamp(panel.updated_at)
  const cutoff = api === 'lhb-daily' ? '18:40' : '15:35'
  return stamp.startsWith(day+' ') && stamp.slice(11,16) >= cutoff
}

// Only known individual-stock industries contribute. The screener's "industries"
// facet counts selected names and is not an industry return series.
export function aggregateIndustries(screen, day, index) {
  // A single classification per board: unmapped stocks in a valid index stay outside
  // the average, even when the screener offers a different industry taxonomy.
  const lastDate = index?.through ?? index?.as_of
  const useIndex = index?.available === true && isoDay.test(index.as_of) && isoDay.test(lastDate) &&
    index.as_of <= lastDate && lastDate <= day &&
    typeof index.codes === 'object' && index.codes !== null && Object.keys(index.codes).length > 0
  const result = {rows:[], classified:0, total:0, at:null,
    classification:useIndex ? index.source : '行情附带行业',
    classificationDate:useIndex ? (lastDate===index.as_of ? lastDate : index.as_of+' 至 '+lastDate) : null}

  if (screen?.date !== day || screen?.phase !== 'live') return result
  const byCode = new Map()
  for (const row of screen.rows || []) {
    if (row.quote_api !== 'market_snapshot_all' || !row.code || row.pct_chg == null ||
        row.pct_chg === '' || !Number.isFinite(Number(row.pct_chg))) continue
    const at = sourceStamp(row.source_at)
    if (!at.startsWith(day+' ') || byCode.get(row.code)?.at >= at) continue
    byCode.set(row.code, {at,row})
  }
  const groups = new Map()
  let latest = ''
  for (const {row,at} of byCode.values()) {
    result.total++
    const name = (row.board || (useIndex ? index.codes[row.code] : row.industry))?.trim()
    if (!name || ['未分类','未归类','未知','其他/未知','—'].includes(name)) continue
    result.classified++
    latest = at > latest ? at : latest
    const group = groups.get(name) || {name,count:0,sum:0,up:0,down:0}
    const change = Number(row.pct_chg)
    group.count++
    group.sum += change
    group.up += Number(change > 0)
    group.down += Number(change < 0)
    groups.set(name,group)
  }
  result.at = latest ? latest.replace(' ','T')+'+08:00' : null
  result.rows = [...groups.values()].map(g=>({...g,change:g.sum/g.count}))
    .sort((a,b)=>b.change-a.change || a.name.localeCompare(b.name,'zh-CN'))
  return result
}
