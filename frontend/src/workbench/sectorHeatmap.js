import {sourceStamp} from './marketFreshness.js'
import {display,signed} from './marketPanelModel.js'

export function industrySnapshot(packet, day) {
  const stamp=sourceStamp(packet?.updated_at)
  if(packet?.day!==day || packet.source!=='wb_market_minute' || packet.unit!=='CNY' ||
    !['ready','partial'].includes(packet.status) || stamp?.date!==day ||
    !packet.classification_day || packet.classification_day>day || !Array.isArray(packet.items))return []
  return packet.items.filter(row=>row.name && row.count>0 && Number.isFinite(row.median_change_pct))
    .map(row=>({...row,turnover:row.amount_count===row.count && Number.isFinite(row.turnover)
      && row.turnover>=0 ? row.turnover : null}))
}

// Only a verified same-day industry snapshot carries cash turnover. Never use
// net flow or a different period's amount to size an auction or BK tile.
export function heatLayout(rows,field,width) {
  const daily=field==='median_change_pct'
  const values=rows.filter(r=>r.name && Number.isFinite(r[field]))
  const weighted=daily && values.length && values.every(r=>Number.isFinite(r.turnover) && r.turnover>0)
  const vertical=!(width>0) || width>=840
  const count=vertical ? 12 : 6
  const pool=weighted ? [...values].sort((a,b)=>b.turnover-a.turnover).slice(0,count) : []
  const items=pool.length?pool:values.slice(0,10)
  const missing=rows.length-values.length
  const equal={weighted:false,items,missing}
  if(!weighted)return equal
  // Unknown width (first paint before ResizeObserver) uses the desktop default
  // so the feasibility check matches the wide branch instead of failing at 0.
  const effectiveWidth=width>0?width:1180
  const [main,cross]=vertical ? [effectiveWidth,224] : [224,effectiveWidth]
  const fits=list=>{
    const total=list.reduce((sum,band)=>sum+band.sum,0)
    return !list.some(band=>band.sum/total*(main-4*(list.length-1))<(vertical?74:50) ||
      band.items.some(item=>item.turnover/band.sum*(cross-4*(band.items.length-1))<(vertical?50:74)))
  }
  // Balance column totals on wide screens and row totals on smaller ones.
  const spread=(pool,count)=>{
    const list=Array.from({length:count},()=>({sum:0,items:[]}))
    for(const row of pool){
      const band=list.reduce((best,current)=>current.sum<best.sum?current:best)
      band.items.push(row)
      band.sum+=row.turnover
    }
    return list
  }
  const layout=pool=>{
    let bands=spread(pool,Math.min(vertical?7:3,pool.length))
    for(let count=bands.length-1;!fits(bands)&&count>=2;count--)bands=spread(pool,Math.max(2,count))
    if(!fits(bands)){
      // Greedy balancing parks the smallest tiles inside the largest band where
      // they stay unreadable at any band count. Collect every sub-threshold tile
      // into one shared tail band; drop bands left empty by the move.
      const next=bands.map(b=>({sum:b.sum,items:[...b.items]}))
      const tail={sum:0,items:[]}
      for(const band of next){
        if(band.items.length<2)continue
        const tiny=band.items.filter(item=>item.turnover/band.sum*(cross-4*(band.items.length-1))<(vertical?50:74))
        for(const item of tiny){
          band.items.splice(band.items.indexOf(item),1)
          band.sum-=item.turnover
          tail.items.push(item)
          tail.sum+=item.turnover
        }
      }
      const cleaned=next.filter(b=>b.items.length)
      if(tail.items.length)cleaned.push(tail)
      bands=cleaned
    }
    return fits(bands)?bands:null
  }
  const bands=layout(pool)
  if(bands)return {weighted:true,items:pool,bands,vertical,missing}
  // One unreadable tail tile must not sink the whole weighted layout. Shed the
  // smallest turnover entries one at a time (12→11→…→6) and retry; the dropped
  // tail is reported through dropped so the caption can say so honestly.
  for(let size=items.length-1;size>=Math.min(6,items.length);size--){
    const sub=items.slice(0,size)
    const retry=layout(sub)
    if(retry)return {weighted:true,items:sub,bands:retry,vertical,missing,dropped:items.length-size}
  }
  return {...equal,skewed:true}
}

export function industryFacts(row,feed) {
  return {
    title:row.name,context:'当日行业 · 涨幅中位数',day:feed.day,at:feed.updated_at,timeLabel:'行情截面',memberQuery:null,
    metrics:[
      {label:'涨幅中位',value:display(row.median_change_pct,'pct'),tone:signed(row.median_change_pct)},
      {label:'当日成交额',value:display(row.turnover,'money','样本不全')},
      {label:'上涨 / 样本',value:row.up+' / '+row.count},
      {label:'分类日期',value:feed.classification_day},
    ],
  }
}
