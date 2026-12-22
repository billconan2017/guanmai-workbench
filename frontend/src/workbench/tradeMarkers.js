export function tradeLabel(order) {
  if (order.action === 'add') return '补仓'
  if (order.action === 'reduce') return '减仓'
  if (order.action === 'close') return '清仓'
  if (order.action === 'open') return '建仓'
  return order.side === 'buy' ? '买入' : '卖出'
}

// A five-minute category is labelled by the END of the bar, including its final second.
export function barEnd(time) {
  const [h,m,s]=time.split(':').map(Number)
  const seconds=h*3600+m*60+s
  if (!((seconds>=34200 && seconds<=41400)||(seconds>=46800 && seconds<=54000))) return null
  const minute=Math.max(seconds>=46800?785:575,Math.ceil(seconds/300)*5)
  return String(Math.floor(minute/60)).padStart(2,'0')+':'+String(minute%60).padStart(2,'0')
}

export function chartFills(orders,code,day,intraday,cutoff) {
  return orders.filter(o=>o.code===code && ['buy','sell'].includes(o.side) && o.price>0 && o.shares>0)
    .map(o=>{
      // The account writer records execution timestamps in Asia/Shanghai (+08:00).
      const date=o.at.slice(0,10),time=o.at.slice(11,19)
      return {...o,date,time,key:[o.at,o.side,o.code].join('/'),axis:intraday?barEnd(time):date,
        text:tradeLabel(o)+' '+date+' '+time+' · '+Number(o.price).toFixed(2)+'元 × '+o.shares+'股'}
    }).filter(o=>intraday?o.date===day:(!cutoff||o.date<cutoff)).sort((a,b)=>a.at.localeCompare(b.at))
}
