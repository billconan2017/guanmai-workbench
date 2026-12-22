// Stable across pages, sorting and pagination. Prefer the exchange's sector
// identifier when present; snapshots without one carry the sector name.
export function sectorTone(identifier) {
  const key = String(identifier ?? '').trim()
  if (!key) return ''
  let hash = 0
  for (const char of key) hash = (Math.imul(hash, 31) + char.codePointAt(0)) >>> 0
  return 'sector-tag sector-' + (hash % 8)
}
