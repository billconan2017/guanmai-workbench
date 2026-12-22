// The owner can only trade the Shanghai/Shenzhen main boards (incl. the old
// SME board, merged into 00) and ChiNext. STAR (688/689) and BSE (43/83/87/
// 88/92) names stay visible as evidence but never lead a list: every module
// shows the tradable boards first. This is a stable partition, not a filter —
// the original ranking order is kept inside each group, and a column sort
// still wins because it runs after this.
export function boardPriority(code) {
  const c = String(code ?? '')
  if (!/^\d{6}$/.test(c)) return 1 // sectors, indices and unknown rows keep their place
  if (/^(60[0135]|00[0-3]|30[012])/.test(c)) return 0
  if (/^(68[89]|[489]\d|92)/.test(c)) return 2
  return 1 // B shares and anything unrecognised: shown, never promoted
}

export function rowCode(row) {
  if (!row || typeof row !== 'object') return null
  for (const key of ['code', 'stockCode', 'ts_code', 'full_code', 'symbol']) {
    const v = row[key]
    if (typeof v === 'string' && /^\d{6}$/.test(v)) return v
  }
  // Wrapped rows (e.g. the mood ladder pages {level, stock}).
  if (row.stock && typeof row.stock === 'object') return rowCode(row.stock)
  return null
}

export function preferTradable(rows) {
  const list = rows || []
  let tradable = 0
  for (const row of list) if (boardPriority(rowCode(row)) === 0) tradable++
  if (!tradable || tradable === list.length) return list
  const head = [], tail = []
  for (const row of list) (boardPriority(rowCode(row)) === 0 ? head : tail).push(row)
  return head.concat(tail)
}
