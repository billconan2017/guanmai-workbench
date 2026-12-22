export function provisionalDailyBar(quote, last, day) {
  if (!quote || quote.day !== day || !['fresh','archived'].includes(quote.state) || !last || last.t !== quote.previous_session || last.t >= day || quoteTime(quote)<'09:30:00') return null
  const {price, open, high, low, prev_close} = quote
  if (![price, open, high, low, prev_close, Number(last.c)].every(n => Number.isFinite(n) && n > 0)) return null
  if (low > Math.min(open, price) || high < Math.max(open, price) || Math.abs(last.c-prev_close) > .005) return null
  return {t:day, o:open, h:high, l:low, c:price, pc:prev_close, provisional:true}
}

export function quoteTime(quote) {
  return quote?.quote_at?.slice(11,19) || ''
}
