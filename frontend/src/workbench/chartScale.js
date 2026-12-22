// Both axes use the same price coordinates; only the right-hand labels convert to %.
export function percentageLabel(price, base) {
  if (!(Number.isFinite(base) && base > 0) || !Number.isFinite(price)) return '—'
  const pct = (price / base - 1) * 100
  const rounded = Math.abs(pct) < .005 ? 0 : pct
  return `${rounded > 0 ? '+' : ''}${rounded.toFixed(2)}%`
}
export function priceScale(values, base, symmetric = false, signed = false) {
  const valid = values.filter(v => Number.isFinite(v) && (signed || v > 0))
  if (!valid.length) return {min: 0, max: 1, interval: .25}
  let min = Math.min(...valid), max = Math.max(...valid)
  if (symmetric && Number.isFinite(base) && base > 0) {
    const extent = Math.max(Math.abs(max-base), Math.abs(min-base), base*.002) / base * 100 * 1.05
    const unit = extent > 5 ? 1 : extent > 1 ? .5 : .1
    const span = Math.ceil(extent/unit) * unit / 100 * base
    min = base-span; max = base+span
  } else {
    const pad = Math.max((max-min)*.08, Math.abs(max)*.002,.001)
    min -= pad; max += pad
  }
  return {min, max, interval: (max-min)/4}
}

// Daily-chart zoom window, expressed as start/end percentages of the full
// history. The minimum visible width is derived from the candle COUNT (at
// least `minCandles` bars, at most the whole history), never a fixed percent:
// a fixed 2% floor exceeds the default 60-bar window on long histories
// (e.g. 8438 bars), so the first "+" press widened the view instead of
// zooming in and every later press was clamped to a no-op (2026-12-11 audit).
export function zoomWindow(start, end, factor, n, minCandles = 5) {
  const span = Math.max(0, n - 1)
  const minWidth = span ? Math.min(100, 100 * (minCandles - 1) / span) : 100
  const width = Math.min(100, Math.max(minWidth, (end - start) * factor))
  const middle = (end + start) / 2
  const s = Math.max(0, Math.min(100 - width, middle - width / 2))
  return {start: s, end: s + width}
}

// Default visible candle count per period. Multi-day windows (5m = 5 sessions
// × 48 = 240; 1h = 110 sessions × 4 = 440; 4h = 110) fit whole like 同花顺's
// 5–10 month cost-effective view; the warehouse serves them from local Parquet.
export function defaultWindow(period, n) {
  const cap = period === '1h' ? 440 : period === '4h' ? 110 : period === '5m' ? 240 : period === 'trend' ? Infinity : 60
  if (n <= cap) return {start: 0, end: 100}
  return {start: 100 * (n - cap) / Math.max(1, n - 1), end: 100}
}

// Expand the portion of the session with actual prices. Keep missing minutes
// between observations on the axis, and leave a small margin for the next tick.
export function intradayWindow(dates,bars){
  const first=dates.findIndex(t=>bars.has(t)),last=dates.findLastIndex(t=>bars.has(t))
  if(first<0 || dates.length<2)return {start:0,end:100}
  const n=dates.length-1
  const right=Math.min(n,last+Math.max(1,Math.ceil((last-first)*.035)))
  const left=Math.max(0,Math.min(first-1,right-8))
  return {start:100*left/n,end:100*Math.min(n,Math.max(8,right))/n}
}

// X-axis label: multi-day minute/hour windows need the date on every label
// because adjacent candles can belong to different sessions.
export function axisLabel(period, v) {
  if (period === 'year') return v.slice(0, 4)
  if (period === 'month') return v.slice(0, 7)
  if (period === 'five') return v.slice(5, 10)
  return v.length > 10 ? v.slice(5, 16) : v
}
