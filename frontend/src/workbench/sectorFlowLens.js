export const flowQuadrants = [
  { key: 'rise-in', label: '上涨 · 净流入', trend: 'rise' },
  { key: 'rise-out', label: '上涨 · 净流出', trend: 'rise' },
  { key: 'fall-in', label: '下跌 · 净流入', trend: 'fall' },
  { key: 'fall-out', label: '下跌 · 净流出', trend: 'fall' },
]

export const otherFlowGroups = [
  { key: 'flat', label: '涨跌或净额为零' },
  { key: 'missing', label: '字段缺失' },
  { key: 'other-window', label: '其他周期' },
]

export const sectorFlowWindows = [3, 5, 10]

function numeric(value) {
  if (typeof value === 'string' && value.trim()) value = Number(value)
  return Number.isFinite(value) ? value : null
}

// The legacy fields belong exclusively to their recorded window. Later
// windows must come from that exact entry in the same captured sector row.
export function sectorFlowRow(row, days) {
  const fields = days === 3
    ? (numeric(row.window_days) === 3 ? row : null)
    : row.flow_windows?.[days]
  return {
    ...row,
    window_days: days,
    net_inflow: numeric(fields?.net_inflow),
    change_pct: numeric(fields?.change_pct),
  }
}

export function sectorFlowGroup(row, selectedDays = 3) {
  const days = numeric(row?.window_days)
  if (days === null || days <= 0) return 'missing'
  if (days !== selectedDays) return 'other-window'
  const change = numeric(row.change_pct)
  const flow = numeric(row.net_inflow)
  if (change === null || flow === null) return 'missing'
  if (change === 0 || flow === 0) return 'flat'
  return (change > 0 ? 'rise-' : 'fall-') + (flow > 0 ? 'in' : 'out')
}
