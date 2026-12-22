// A new account can start on a closed day, after the session shown in live mode.
// Keep the market date for looking up quotes, and the account date for its ledger.
export function accountPeriod(account, marketDay, readOnly) {
  const start = account?.started_at?.slice(0, 10)
  const previous = Boolean(!readOnly && start && marketDay < start)
  const day = previous ? (account.quality_day >= start ? account.quality_day : start) : marketDay
  return {day, start, previous}
}

export function allocationCopy(rules, readOnly) {
  if (!rules) return {label: '', budget: '待核验', capacity: '待核验'}
  const single = rules.allocation === 'single-cash-v1'
  const amount = rules.initial_cash
  const capital = Number.isFinite(amount) ? '本金 ' + amount.toLocaleString('zh-CN') + ' 元' : ''
  const label = [single ? '单仓' : readOnly ? '历史方案' : '', capital].filter(Boolean).join(' · ')
  const {max_positions: positions, daily_entries: entries, max_weight: weight, max_exposure: exposure} = rules
  const budget = single && weight === 1 && exposure === 1 ? '可用现金扣费后整手买入' :
    [weight, exposure].every(Number.isFinite) ? `单股≤${Math.round(weight*100)}% · 总仓≤${Math.round(exposure*100)}%` : '待核验'
  const capacity = [positions, entries].every(Number.isInteger)
    ? `最多${positions}只 · 每日买入≤${entries}次` : '待核验'
  return {label, budget, capacity, single}
}
