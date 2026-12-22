// Read the account's dated journal in chronological order. Never seed the
// opening portfolio from the selected day's residual shares or market price.
function weekOf(day) {
  const date=new Date(day+'T00:00:00Z')
  date.setUTCDate(date.getUTCDate()-(date.getUTCDay()+6)%7)
  return date.toISOString().slice(0,10)
}

function stamp(value) {
  // Server timestamps are normalized to Shanghai. Keep microseconds so a sale
  // followed by a buy within a single millisecond retains its exact order.
  if(typeof value!=='string' || !/(Z|[+-]\d\d:\d\d)$/.test(value))return null
  const instant=Date.parse(value)
  if(!Number.isFinite(instant))return null
  const fraction=value.match(/\.(\d+)/)?.[1]||''
  return {
    day:new Date(instant+8*3600000).toISOString().slice(0,10),
    us:instant*1000+Number(fraction.padEnd(6,'0').slice(3,6)),
  }
}

function period(key,day) {
  return {key,start:day,end:day,days:[],peak:0,issues:new Set(),members:new Map(),net:0,fills:0}
}

function visit(bucket,stock,day) {
  const {name,code,shares}=stock
  if(!bucket.members.has(code)){
    bucket.members.set(code,{code,name,day,opening:shares,buys:0,sells:0,days:new Set()})
  }
  const item=bucket.members.get(code)
  item.day=day
  item.days.add(day)
  return item
}

function snapshot(bucket,active,verified) {
  const stocks=[...bucket.members.values()].map(s=>({
    ...s,days:s.days.size,shares:verified?(active.get(s.code)?.shares || 0):null,
  })).sort((a,b)=>Number(!!b.shares)-Number(!!a.shares)||b.day.localeCompare(a.day)||a.code.localeCompare(b.code))
  return {
    key:bucket.key,start:bucket.start,end:bucket.end,days:bucket.days,stocks,
    held:verified?stocks.length:null,ending:verified?active.size:null,
    peak:verified && !bucket.uncertainPeak?bucket.peak:null,net:bucket.net==null?null:bucket.net/100,
    issues:[...bucket.issues],fills:bucket.fills,
  }
}

export function holdingRhythm(report,unit='week') {
  const notices=new Set()
  const days=new Map(),active=new Map(),byPosition=new Map(),seen=new Set()
  let reliable=true
  for(const row of report?.series||[]){
    const at=stamp(row.as_of)
    if(!at || at.day!==row.day || row.day>report.day || days.has(row.day)){
      notices.add('账户日期缺失或冲突')
      reliable=false
      continue
    }
    days.set(row.day,{row,at,fills:[]})
  }
  const ordered=[...days.keys()].sort()
  if(ordered.at(-1)!==report?.day)notices.add('末日账户记录不全')
  for(const position of report?.positions||[]){
    const {position_id:id,code,name}=position
    for(const f of position.fills||[]){
      const t=stamp(f.at)
      const target=days.get(t?.day)
      if(!target || t.us>target.at.us || !/^\d{6}$/.test(code) || !id || !f.order_id || seen.has(f.order_id)){
        notices.add('存在越界、重复或缺少关联的成交')
        reliable=false
        continue
      }
      seen.add(f.order_id)
      target.fills.push({id,code,name,f,us:t.us})
    }
  }
  if(report?.ledger?.consistent!==true || report?.ledger?.matched!==seen.size){
    notices.add('订单索引未核平，明细仅列可见成交')
  }
  if(report?.total?.fills!==seen.size){
    notices.add('成交总数与明细不符')
    reliable=false
  }
  const rows=[]
  let bucket
  for(const day of ordered){
    const {row,fills}=days.get(day)
    const key=unit==='day'?day:weekOf(day)
    if(!bucket || bucket.key!==key){
      if(bucket)rows.push(snapshot(bucket,active,reliable))
      bucket=period(key,day)
    }
    bucket.end=day
    bucket.days.push(day)
    bucket.peak=Math.max(bucket.peak,active.size)
    for(const stock of active.values())visit(bucket,stock,day)
    if(row.fills!==fills.length){
      reliable=false
      bucket.issues.add(day+' 成交数不符')
    }
    fills.sort((a,b)=>a.us-b.us)
    for(const [i,{f,code,name,id,us}] of fills.entries()){
      const before=byPosition.get(id)||0
      const delta=f.side==='buy'?f.shares:-f.shares
      if(!['buy','sell'].includes(f.side) || !Number.isSafeInteger(f.shares) || f.shares<=0 ||
         before!==f.shares_before || before+delta!==f.shares_after || f.shares_after<0){
        reliable=false
        bucket.issues.add(code+' 持仓变化待核')
        continue
      }
      if(f.ledger_matched!==true)bucket.issues.add(code+' 订单待核')
      if(i && fills[i-1].us===us && fills[i-1].f.side!==f.side){
        bucket.uncertainPeak=true
        bucket.issues.add('同刻买卖顺序待核')
      }
      byPosition.set(id,f.shares_after)
      const stock=active.get(code)||{code,name,shares:0}
      const item=visit(bucket,stock,day)
      item[f.side==='buy'?'buys':'sells']+=f.shares
      stock.shares+=delta
      if(stock.shares)active.set(code,stock)
      else active.delete(code)
      bucket.fills++
      bucket.peak=Math.max(bucket.peak,active.size)
    }
    if(Number.isFinite(row.market_value) && (row.market_value>0)!==(active.size>0)){
      reliable=false
      bucket.issues.add(day+' 持仓与市值不符')
    }
    if(!reliable)bucket.issues.add('持仓链缺失')
    if(!Number.isFinite(row.net) || row.difference!==0){
      bucket.issues.add(day+' 净额待核')
      bucket.net=null
    }else if(bucket.net!=null)bucket.net+=Math.round(row.net*100)
  }
  if(bucket)rows.push(snapshot(bucket,active,reliable))
  if(report?.status==='partial')notices.add('账户含未核数据')
  return {rows:rows.reverse(),days:ordered.length,fills:seen.size,notices:[...notices]}
}
