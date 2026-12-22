// Research-only calculations from one set of OHLC observations; never feeds order gates.
const positive = v => v !== null && v !== undefined && v !== '' && Number.isFinite(+v) && +v > 0 ? +v : null
export function intervalMetrics(items, previousClose) {
  const bars = (items || []).filter(b => b && typeof b.t === 'string' && ['o','h','l','c'].every(k => positive(b[k]) !== null) && +b.h >= Math.max(+b.o,+b.c) && +b.l <= Math.min(+b.o,+b.c)).slice().sort((a,b) => a.t.localeCompare(b.t))
  if (!bars.length) return null
  const dates = new Set(bars.map(b => b.t.slice(0,10)))
  if (dates.size !== 1) return null
  const first = bars[0], last = bars[bars.length-1], high = Math.max(...bars.map(b=>+b.h)), low = Math.min(...bars.map(b=>+b.l)), prior = positive(previousClose)
  return { start:first.t, end:last.t, count:bars.length, values:[
    {label:'较昨收',value:prior ? (+last.c/prior-1)*100 : null,formula:'(末根收盘价 ÷ 同口径昨收 − 1) × 100%',signed:true},
    {label:'较区间开盘',value:(+last.c/+first.o-1)*100,formula:'(末根收盘价 ÷ 首根开盘价 − 1) × 100%',signed:true},
    {label:'区间振幅',value:prior ? (high-low)/prior*100 : null,formula:'(区间最高 − 区间最低) ÷ 同口径昨收 × 100%'},
    {label:'区间价格位置',value:high>low ? (+last.c-low)/(high-low)*100 : null,formula:'(末根收盘价 − 区间最低) ÷ (区间最高 − 区间最低) × 100%'}
  ] }
}
