// A midday check is replaced only by a later recorded check for the same holding.
export function archiveMarks(row) {
  const marks = new Map()
  for (const [session, prices] of Object.entries(row?.valuation_checks || {}).sort(([a], [b]) => a.localeCompare(b))) {
    for (const [code, mark] of Object.entries(prices || {})) {
      if (mark && (!mark.day || mark.day === row.day)) marks.set(code, {...mark, code, session})
    }
  }
  return [...marks.values()].sort((a,b) => a.code.localeCompare(b.code))
}
