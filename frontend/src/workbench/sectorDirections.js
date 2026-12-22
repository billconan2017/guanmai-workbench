// Locally archived board-level series. Never fill these with sums of
// individual-stock flows or with a different board that shares a name.
export function tradingWindow(days, day) {
  const sorted=[...new Set((days||[]).filter(d=>typeof d==='string' && d<=day))].sort()
  return sorted.at(-1)===day?sorted.slice(-3):[day]
}

export function directionRows(packet, day, kind) {
  if (packet?.day!==day || packet.source_date!==day || packet.kind!==kind ||
    !['ready','partial','local'].includes(packet.status) || !Array.isArray(packet.rows))return []
  const seen=new Set(), ambiguous=new Set()
  for(const r of packet.rows){
    if(seen.has(r.code))ambiguous.add(r.code)
    seen.add(r.code)
  }
  return packet.rows.filter(r=>r.date===day && r.name && r.code && !ambiguous.has(r.code)
    && (!r.update_time || r.update_time.slice(0,10)===day))
}

export function buildDirections(packets,days,kind) {
  const histories=days.map(day=>{
    const rows=directionRows(packets[day],day,kind)
    return new Map(rows.map(r=>[r.code,r]))
  })
  const rows=[...(histories.at(-1)?.values()||[])].map(row=>{
    const points=histories.map((series,i)=>{
      const match=series.get(row.code)
      return {day:days[i],item:match?.name===row.name?match:null}
    })
    const complete=points.length===3 && points.every(p=>Number.isFinite(p.item?.net))
    const net3=complete ? Math.round(points.reduce((a,p)=>a+p.item.net,0)*100)/100:null
    const daysIn=complete?points.filter(p=>p.item.net>0).length:null
    return {...row,points,net3,daysIn,rank3:null}
  })
  const ranked=rows.filter(r=>r.net3!=null).sort((a,b)=>b.net3-a.net3)
  ranked.forEach((r,i)=>{r.rank3=i>0 && ranked[i-1].net3===r.net3?ranked[i-1].rank3:i+1})
  return rows
}

export function directionSort(key,desc) {
  return (a,b)=>{
    const x=a[key], y=b[key]
    if(!Number.isFinite(x)||!Number.isFinite(y))return Number(Number.isFinite(y))-Number(Number.isFinite(x))
    return (desc?y-x:x-y)||String(a.code).localeCompare(String(b.code))
  }
}

export function exactLeader(items,name) {
  const found=(items||[]).filter(r=>r.name===name && /^\d{6}$/.test(r.code))
  return found.length===1?found[0]:null
}

// The screener and the industry board are independent snapshots. Keep the
// individual quote times and never claim these are the index constituents.
export function industryPeers(rows,query) {
  const {code,name,day}=query
  const items=rows.filter(r=>r.board===name && (!code || String(r.board_code)===String(code)) &&
    r.board_src && !['unclassified','local_fit'].includes(r.board_src) &&
    (!r.board_as_of || r.board_as_of.slice(0,10)<=day) && /^\d{6}$/.test(r.code) &&
    r.name && Number.isFinite(r.pct_chg) && r.price>0 &&
    r.source_at?.slice(0,10)===day && ['history','off_session','fresh'].includes(r.freshness?.state))
    .map(r=>({name:r.name,code:r.code,pct:r.pct_chg,time:r.source_at.slice(11,19)}))
  return items.length ? {items,status:'ready',label:'同业行情',reason:'按当日行业映射，独立报价时间，仅供分类参考'}
    : {status:'missing',reason:'当日未匹配到同业有效报价',items}
}
