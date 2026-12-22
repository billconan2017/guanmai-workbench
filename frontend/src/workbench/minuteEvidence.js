import {localTime} from './system/inspectionModel.js'

const nativePrefixes = new Set(['paper_morning_minute','minute_5','intraday_5','paper_live_minute'])
export function decisionMinuteEvidence(decision) {
  const inputs = decision?.signal_inputs ?? (decision?.signal_bar ? [decision.signal_bar] : [])
  const byTime = new Map()
  for (const bar of inputs) {
    if (bar?.t) byTime.set(bar.t,bar)
  }
  if (!byTime.size) return null
  const counts = {snapshot:0,native:0,calibrated:0,mixed:0,legacy:0,missing:0}
  const items = [...byTime.values()].sort((a,b)=>a.t.localeCompare(b.t)).map(bar=>{
    const prefix = (bar.source || '').split(':')[0]
    const native = nativePrefixes.has(prefix)
    const calibrated = prefix==='calibrated_1m'
    const mixed = prefix==='sampled_calibrated_1m'
    const snapshot = prefix==='wb_market_minute'
    const legacy = prefix==='obs'
    const gaps = bar.snapshot_missing_minutes ?? bar.missing_minutes ?? []
    // Current decisions explicitly separate completed price bars from volume verification.
    // Preserve the older conservative display only for receipts without that flag.
    const unusable = bar.usable===false || !(snapshot || native || calibrated || mixed || legacy) || bar.usable!==true && snapshot &&
      (bar.quality==='gappy' || bar.snapshot_quality==='gappy' || bar.snapshot_volume_missing)
    const received = localTime(native ? bar.native_observed_at || bar.observed_at : bar.observed_at)
    const kind = unusable?'missing':native?'native':mixed?'mixed':calibrated?'calibrated':legacy?'legacy':'snapshot'
    counts[kind]++
    return {
      time:localTime(bar.t).slice(11,16), label:{missing:'缺采',native:'原生补缺',mixed:'分钟校准 + 快照',calibrated:'分钟校准',legacy:'原采集',snapshot:'快照合成'}[kind],
      source:bar.source, volumeSource:snapshot ? bar.native_volume_source : null, received:received.slice(11,19), gaps,
    }
  })
  const sources = {calibrated:'分钟校准',mixed:'混合',snapshot:'快照合成',native:'原生补缺',legacy:'原采集',missing:'缺采'}
  const summary = [`5分线 ${items.length-counts.missing}/${items.length}`,
    ...Object.entries(sources).filter(([key])=>counts[key]).map(([key,label])=>`${label} ${counts[key]}`)]
  if(decision.signal_issue==='verification') summary.push('待核量')
  return {...counts, items, summary:summary.join(' · ')}
}

export function visibleWatchSignals(decisions=[], live=[],review,now) {
  const byCode=new Map()
  for(const d of decisions || []) {
    if(d.signal_level==='confirmed' || (review && d.signal_level==='pre'))byCode.set(d.code,d)
    else byCode.delete(d.code)
  }
  if(!review) for(const d of live || []) {
    const expires=Date.parse(d.pre_signal?.expires_at)
    if(d.signal_level==='pre' && now<=expires && byCode.get(d.code)?.signal_level!=='confirmed')byCode.set(d.code,d)
  }
  return [...byCode.values()]
}
