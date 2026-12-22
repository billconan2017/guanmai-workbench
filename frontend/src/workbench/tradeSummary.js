import {localTime} from './system/inspectionModel.js'

// The account endpoint provides every fill since inception; historical views
// apply the settlement-date boundary before accumulating buys and sell P&L.
export function tradesBySymbol(orders, through) {
  const groups = new Map()
  for (const order of orders || []) {
    const at = localTime(order.at)
    if (!at || !order.code || (through && at.slice(0,10) > through) || !['buy','sell'].includes(order.side)) continue
    let row = groups.get(order.code)
    if (!row) {
      row = {code:order.code, name:order.name, bought:0, sold:0, realized:0, lastAt:'', fills:[]}
      groups.set(order.code,row)
    }
    const key = order.side === 'buy' ? 'bought' : 'sold'
    row[key] = Number.isInteger(order.shares) && order.shares>0 && row[key]!=null ? row[key]+order.shares : null
    if (order.side==='sell') {
      row.realized = Number.isFinite(order.pnl) && row.realized!=null ? row.realized+Math.round(100*order.pnl) : null
    }
    if (at>=row.lastAt) { row.lastAt=at; row.name=order.name }
    row.fills.push(order)
  }
  for (const row of groups.values()) {
    row.remaining=row.bought!=null && row.sold!=null && row.bought>=row.sold ? row.bought-row.sold : null
    row.realized=row.realized==null ? null : row.realized/100
    row.fills.sort((a,b)=>localTime(b.at).localeCompare(localTime(a.at)))
  }
  return [...groups.values()].sort((a,b)=>b.lastAt.localeCompare(a.lastAt)||a.code.localeCompare(b.code))
}
