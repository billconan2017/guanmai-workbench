// Bucket labels are exchange end times; evidence rows retain their actual minute and source time.
// trend=true 时用逐点 trend_key（1分钟收盘标签）对齐分时轴；5分钟轴仍用 bucket。
// 分时轴 dates 是 'YYYY-MM-DD HH:MM'（无秒），键统一截到分钟，否则虚线桥/tooltip 全部 miss。
export const overlayKey = (point, trend=false) =>
  trend ? String(point.trend_key || point.bucket || '').slice(0,16) : point.bucket
// The raw repeat remains in the audit. Do not draw it over a newer genuine
// candle or price point. A sampled 5m range does not certify the missing grid.
export function displayedEvidence(evidence, bars, trend=false) {
  if(!evidence?.points?.some(p=>p.quality==='repeat')) return evidence
  const points=evidence.points.map(point=>{
    if(point.quality!=='repeat') return point
    const bar=bars.get(overlayKey(point,trend))
    if(!bar || bar.quality==='repeat' || bar.quality==='gappy' || bar.quality==='invalid' ||
       bar.quality==='unverified' || bar.provisional || bar.partial || !(bar.c>0)) return point
    if(!trend && (bar.complete!==true || bar.missing_minutes?.length ||
       bar.price_kind==='sampled_quote_ohlc' || bar.source==='wb_market_minute')) return point
    return {...point,displaySource:bar.source || (trend?'实收行情':'完整K线')}
  })
  const holes=[]
  for(const h of evidence.holes||[]){
    const repeats=points.filter(p=>p.quality==='repeat' && p.minute>=h.start && p.minute<=h.end)
    if(repeats.length!==h.minutes){holes.push(h); continue}
    let part=null
    for(const p of repeats){
      if(p.displaySource){part=null;continue}
      if(!part){part={start:p.minute,minutes:0};holes.push(part)}
      part.end=p.minute
      part.minutes++
    }
  }
  return {...evidence,points,holes}
}

export function minuteOverlay(evidence, trend=false) {
  const buckets = new Map(), runs = []
  let run = [], previous = null
  for (const point of evidence?.points || []) {
    const key = overlayKey(point, trend)
    if (!buckets.has(key)) buckets.set(key, [])
    buckets.get(key).push(point)
    const time = Date.parse(point.minute)
    const repeated = point.quality === 'repeat' && !point.displaySource && Number.isFinite(point.price)
    if (!repeated || time - previous !== 60000) {
      if (run.length) runs.push(run)
      run = []
    }
    if (repeated) run.push(point)
    previous = time
  }
  if (run.length) runs.push(run)
  return {buckets, runs, holes:evidence?.holes || []}
}

export function minuteTip(points = []) {
  const repeated = points.filter(p => p.quality === 'repeat' && !p.displaySource), last = repeated.at(-1)
  const native = points.filter(p => p.quality === 'backfill' && !p.public_fill)
  const fills = points.filter(p => p.quality === 'backfill' && p.public_fill)
  // 两条公开补洞腿（新浪/柚子）落同一本地仓：按 fill_source 分组标注，不混成一条。
  const legs = new Map()
  for (const p of fills) {
    const name = p.fill_source === 'youzi_xmin_1m' ? '柚子' : '公开'
    if (!legs.has(name)) legs.set(name, [])
    legs.get(name).push(p)
  }
  const parts = []
  const restored = points.find(p=>p.displaySource)
  if (restored) parts.push('原快照重复，图取自 '+restored.displaySource)
  if (last) parts.push('重复填充，源时间 ' + last.source_at.slice(11,19) + '，滞后 ' +
    (last.repeat_lag_seconds / 60).toFixed(1) + ' 分钟（采样分钟 ' + last.minute.slice(11,16) + '）')
  if (native.length) parts.push('盘后原生分钟补齐 ' + native.length + ' 条，末条源时间 ' + native.at(-1).source_at.slice(11,19))
  for (const [name, list] of legs) parts.push(name + '1分钟补洞 ' + list.length + ' 条（单分钟量），末条源时间 ' + list.at(-1).source_at.slice(11,19))
  return parts.join('\n')
}
