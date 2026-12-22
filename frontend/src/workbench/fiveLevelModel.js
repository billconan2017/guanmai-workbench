// 盘口与资金面板的纯计算：五档优先级、柚子资金行、比例条与 sparkline。
// 单独成模块便于 node --test 直接验证（不依赖 DOM）。
export const FLOW_FIELDS = [
  ['main', '主力'],
  ['super', '超大单'],
  ['large', '大单'],
  ['mid', '中单'],
  ['small', '小单'],
]

// 柚子 bid-ask 在盘前/盘后一次性快照可能返回全 0（price=0、买卖档全 0），
// 这不是有效盘口，不能拿来顶替五档。
export function isTradableBoard(board) {
  if (!board) return false
  const price = Number(board.price)
  if (!Number.isFinite(price) || price <= 0) return false
  const bids = Array.isArray(board.bids) ? board.bids : []
  const asks = Array.isArray(board.asks) ? board.asks : []
  const live = (lv) => lv && Number(lv.price) > 0
  return bids.some(live) && asks.some(live)
}

// 五档只展示一份：量脉 market_five 为主；量脉缺档时用柚子 bid-ask 顶替（仍需通过 isTradableBoard）。
export function resolveLevels(packet, board) {
  const packetLevels = packet && Array.isArray(packet.levels) ? packet.levels : []
  if (packetLevels.length) return packetLevels
  if (!isTradableBoard(board)) return []
  const n = Math.max(board.bids.length, board.asks.length)
  const out = []
  for (let i = 0; i < n; i++) {
    out.push({
      level: i + 1,
      ask: board.asks[i]?.price ?? null,
      ask_volume: board.asks[i]?.volume ?? null,
      bid: board.bids[i]?.price ?? null,
      bid_volume: board.bids[i]?.volume ?? null,
    })
  }
  return out.filter(lv => Number(lv.ask) > 0 || Number(lv.bid) > 0)
}

// 档位展示归一化：盘前量脉 market_five 会返回价格 0.00 的空档（同时可能带一个无意义的数量），
// 这不是真实挂单。价格 <= 0 的档一律置空，由视图显示 “—”，不要显示成 0.00 买价。
export function visibleLevels(levels) {
  const ok = (x) => Number.isFinite(Number(x)) && Number(x) > 0
  return (levels || []).map(lv => ({
    level: lv.level,
    ask: ok(lv.ask) ? Number(lv.ask) : null,
    ask_volume: ok(lv.ask) ? (lv.ask_volume ?? null) : null,
    bid: ok(lv.bid) ? Number(lv.bid) : null,
    bid_volume: ok(lv.bid) ? (lv.bid_volume ?? null) : null,
  }))
}

// 盘口报价头：量脉 market_indicator 只有量比/涨速，没有现价；柚子 bid-ask 带现价/涨幅/涨跌停价。
// 融合成一条报价头：现价与涨幅优先柚子快照（量脉五档接口不含现价），涨跌停价同源；
// 柚子无效（盘前全 0）时整条不显示，而不是摆一个独立的「柚子报价」块。
export function quoteHead(board) {
  if (!board) return null
  const price = Number(board.price)
  if (!Number.isFinite(price) || price <= 0) return null
  const pct = Number(board.pct)
  return {
    price,
    pct: Number.isFinite(pct) ? pct : null,
    high_limit: Number(board.high_limit) > 0 ? Number(board.high_limit) : null,
    low_limit: Number(board.low_limit) > 0 ? Number(board.low_limit) : null,
    source: 'youzi',
  }
}

// 统一盘口事实表：量脉 indicator 优先（量比/涨速/N日涨幅），柚子只补量脉没有的维度
// （委比/委差、外盘/内盘、换手）。每个字段带 source 标注，缺失为 null 不造数。
// 量比两源都有时取量脉（主源），柚子量比仅在该字段缺失时补位。
export function boardFacts(packetIndicator, board) {
  const ind = packetIndicator && packetIndicator.status === 'ready' ? packetIndicator : null
  const yz = isTradableBoard(board) ? board : null
  const num = (v) => (v == null || !Number.isFinite(Number(v)) ? null : Number(v))
  const pick = (primary, fallback, source, fallbackSource) => {
    const v = num(primary)
    if (v != null) return { value: v, source }
    const f = num(fallback)
    return f != null ? { value: f, source: fallbackSource } : null
  }
  const facts = []
  const vr = pick(ind?.volume_ratio, yz?.volume_ratio, 'liangmai', 'youzi')
  if (vr) facts.push({ key: 'volume_ratio', label: '量比', ...vr })
  const tr = num(yz?.turnover_rate)
  if (tr != null) facts.push({ key: 'turnover_rate', label: '换手', value: tr, unit: '%', source: 'youzi' })
  const br = num(yz?.bid_ratio)
  if (br != null) facts.push({ key: 'bid_ratio', label: '委比', value: br, source: 'youzi' })
  const bd = num(yz?.bid_diff)
  if (bd != null) facts.push({ key: 'bid_diff', label: '委差', value: bd, source: 'youzi' })
  const outer = num(yz?.outer)
  if (outer != null) facts.push({ key: 'outer', label: '外盘', value: outer, source: 'youzi' })
  const inner = num(yz?.inner)
  if (inner != null) facts.push({ key: 'inner', label: '内盘', value: inner, source: 'youzi' })
  return facts
}

// 资金净额行（柚子 flows.*.net，单位元）。
export function flowRows(board) {
  const flows = board && board.flows ? board.flows : {}
  return FLOW_FIELDS.map(([key, label]) => {
    const v = flows[key] ? flows[key].net : null
    const n = Number(v)
    return { key, label, value: v == null || !Number.isFinite(n) ? null : n }
  })
}

export function flowBar(value, max) {
  const n = Math.abs(Number(value) || 0)
  const m = Number(max)
  if (!Number.isFinite(m) || m <= 0) return '0%'
  return Math.min(100, n / m * 100).toFixed(1) + '%'
}

// 开盘前/无成交时柚子返回全 0：不要把一排 0.00 亿当成真实资金数据展示。
export function hasFlow(rows) {
  return (rows || []).some(r => r && r.value != null && Number(r.value) !== 0)
}

export function flowMax(rows) {
  return Math.max(1, ...(rows || []).map(r => Math.abs(Number(r.value) || 0)))
}

// 1 分钟资金累计的 sparkline 路径（viewBox 120x34）。
export function sparkPath(series) {
  const list = (series || []).filter(r => r && r.main != null && Number.isFinite(Number(r.main)))
  if (list.length < 2) return ''
  const vals = list.map(r => Number(r.main))
  const min = Math.min(...vals), max = Math.max(...vals), span = max - min || 1
  return vals.map((v, i) => `${i ? 'L' : 'M'}${(i / (vals.length - 1) * 120).toFixed(1)} ${(32 - (v - min) / span * 30).toFixed(1)}`).join(' ')
}

// 复盘模式（readOnly）或非当日的日期：不发任何 /api/live 请求，面板只显示说明。
export function canRequestLive({ readOnly, isToday }) {
  return !readOnly && Boolean(isToday)
}

// Cold reads only check the local worker. Stop polling after the first complete
// frame, on a symbol switch, or after the bounded sequence of retries.
export function nextFrameDelay(body, attempt) {
  if (body?.status !== 'warming' && !body?.refreshing) return null
  const interval = [2, 3, 5, 8, 12][attempt]
  if (!interval) return null
  return Math.max(interval, Number(body.retry_after) || 0) * 1000
}

export function frameClock(stamp) {
  const value = String(stamp || '').match(/(?:T|^| )(\d{2}:\d{2}(?::\d{2})?)/)
  return value?.[1] || '未核时'
}
