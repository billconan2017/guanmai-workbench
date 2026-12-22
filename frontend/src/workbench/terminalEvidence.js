// Price axis is expressed in yuan; the reference series are projected from
// their own previous closes onto the stock's zero-percent axis. No carry forward.
export function terminalOverlay(evidence, model, code, day) {
  const empty = {series:[], events:[], markers:new Map()}
  if (!evidence || evidence.code!==code || evidence.day!==day ||
      !model.dates.length || !model.dates.every(t=>t.startsWith(day+' '))) return empty
  const markers=new Map()
  const events=evidence.events.filter(e=>e.at.startsWith(day+'T'))
  for(const event of events){
    const axis=day+' '+event.at.slice(11,16)
    if(!model.dates.includes(axis)) continue
    if(!markers.has(axis)) markers.set(axis,[])
    markers.get(axis).push(event)
  }
  const series=[]
  for(const id of ['benchmark','industry']){
    const entry=evidence[id]
    if(!entry || !(model.base>0)) continue
    const data=model.dates.map(t=>{
      const pct=entry.points[t.slice(11,16)]
      return Number.isFinite(pct)? model.base*(1+pct/100):null
    })
    if(!data.some(Number.isFinite)) continue
    const label=id==='benchmark'?entry.name+' · 5分':entry.name+' · 同业样本'
    const title=id==='benchmark'?'指数按自身昨收比较，仅显示实收时点':
      '当日三股池内同行业，剔除本股后 '+entry.peers+' 只。每分钟至少两只新报价，取涨跌幅中位数，供复盘比较'
    series.push({id, label, title, data, points:entry.points})
  }
  return {series,events,markers}
}
