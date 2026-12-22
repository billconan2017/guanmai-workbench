// The coverage endpoint includes both dates. Count sessions strictly after the last bar.
export function coverageStart(reference, selected) {
  if (!reference || !selected || reference >= selected) return null
  const first = Date.parse(reference)
  const last = Date.parse(selected)
  const day = 86400000
  if (!Number.isFinite(first) || !Number.isFinite(last) || last - first <= 3 * day) return null
  return new Date(first + day).toISOString().slice(0, 10)
}

export function referenceLabel(day, sessions) {
  return sessions > 3 ? `该股停牌或数据中断 · 图取自 ${day}` : `所选日缺行情 · 图取自 ${day}`
}
