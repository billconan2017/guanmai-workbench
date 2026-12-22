import {localTime} from './inspectionModel.js'

const cents = value => Math.round(value*100)
const sameDay = (stamp,day) => localTime(stamp).slice(0,10)===day

export function lastSource(day, coverage, daily) {
  const candidates = []
  if (coverage?.day===day) candidates.push([coverage.source_at,'全市场快照'])
  if (daily?.day===day) {
    for (const session of Object.values(daily.valuation_checks||{})) {
      for (const mark of Object.values(session||{})) candidates.push([mark.bar_at,'持仓分钟线'])
    }
  }
  return candidates.filter(([at])=>at && sameDay(at,day)).sort((a,b)=>localTime(b[0]).localeCompare(localTime(a[0])))[0]
}

export function reviewEvidence(day, account, model) {
  const daily = model.daily
  const at = daily?.asof
  const dated = account?.ready && daily?.day===day && sameDay(at,day)
  const orders = model.orders || []
  const sells = orders.filter(o=>o.side==='sell')
  const buys = orders.filter(o=>o.side==='buy')
  const counted = dated && Array.isArray(account.orders) && daily.buys===buys.length && daily.sells===sells.length
  const fills = counted && orders.every(o=>Number.isInteger(o.shares)&&o.shares>0&&o.price>0&&sameDay(o.quote_at,day))
  const market = model.market
  const checked = account?.quality_day===day && market.total>0 && market.total===market.detailCount && sameDay(market.through,day)
  const realized = counted && Number.isFinite(daily.realized_pnl) && sells.every(o=>Number.isFinite(o.pnl)) &&
    sells.reduce((n,o)=>n+cents(o.pnl),0)===cents(daily.realized_pnl)
  const validClose = Object.values(daily?.valuation_checks?.['15:00']||{}).filter(mark=>
    mark.price>0 && sameDay(mark.bar_at,day) && localTime(mark.bar_at).slice(11,16)>='14:55')
  const risk = dated && [daily.cash,daily.equity,daily.market_value,daily.pause_ratio_actual].every(Number.isFinite) &&
    typeof daily.pause_basis==='string' && Array.isArray(daily.stale_codes) && !daily.stale_codes.length &&
    Number.isInteger(daily.positions) && daily.positions>=0 && validClose.length===daily.positions &&
    Math.abs(cents(daily.cash)+cents(daily.market_value)-cents(daily.equity))<=1
  function check(pass,evidence,reason,time=at) {
    return {verified:Boolean(pass),evidence:pass?evidence:reason,at:pass?time:null}
  }
  return {
    fills:check(fills,`日结与流水一致 · 买 ${buys.length} / 卖 ${sells.length} 笔`,'待核对日结笔数、成交数量与报价日期'),
    quotes:check(checked,`已核对 ${market.detailCount} 轮 · 其中行情不足 ${market.unavailable} 轮`,'缺少当日完整逐轮证据',market.through),
    outcomes:check(realized,`${sells.length} 笔卖出与日结已实现盈亏一致`,'待核对卖出盈亏与当日结算'),
    risk:check(risk,'资产等式、持仓估值和暂停依据均已核对','缺少同日持仓估值或暂停核验依据'),
  }
}
