// Prefer upstream ranks. The tail close list has no corresponding sort field.
const choices = {
  amount: ['抢筹委托', 'order_amount'],
  turnover: ['抢筹成交', 'turnover'],
  open: ['开盘金额', 'open_amount'],
  change: ['抢筹涨幅', 'auction_change'],
  one: ['一字板'],
  auctions: ['竞价板块', 'auction_change'],
  tailAmount: ['尾盘抢筹', 'order_amount'],
  tailTurnover: ['尾盘成交', 'turnover'],
  tailClose: ['收盘榜'],
  tailChange: ['尾盘涨幅', 'auction_change'],
}

const shortLabel = {order_amount:'委托额', turnover:'成交额', open_amount:'开盘额',
  auction_change:'涨幅', up:'上涨', down:'下跌', members:'成分'}

export function auctionSections(sections) {
  return sections.map(section=>{
    const [caption,primary] = choices[section.id] || [section.label,'auction_change']
    const columns = section.columns.map(column=>({...column,short:shortLabel[column.key] || column.label}))
    const index = columns.findIndex(c=>c.key===primary)
    if(index>1)columns.splice(1,0,...columns.splice(index,1))
    return {...section, caption, columns, primary,
      count:section.rows.length || (section.id==='one' && section.empty && !section.unavailable ? 0 : null)}
  })
}

export function auctionTime(feed,view) {
  if(view==='lateBoards')return {label:'开盘补录 · 首次收到',at:feed?.late_sectors
    ?.filter(r=>r.late && r.day===feed.day && r.received_at?.slice(0,10)===feed.day)
    .map(r=>r.received_at).sort()[0]}
  if(view?.startsWith('tail'))return {label:'尾盘 · 归档时间',at:feed?.updated_at}
  return feed?.auction_captured_at ? {label:'早盘 · 现场采集',at:feed.auction_captured_at}
    : {label:'竞价 · 归档时间',at:feed?.updated_at}
}
