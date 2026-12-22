// 实盘与复盘接口面的静态分流：把 /api/workbench/<x> 改写到 /api/live 或 /api/review。
// 只有清单内的端点会改道；未登记的端点继续走 /api/workbench 兼容层。
// 两面共用的读模型（账户快照、图表、筛选）按当前工作模式选面：复盘页绝不发 /api/live。
export const LIVE_ENDPOINTS = [
  'session','stream','market-feed-status','market-feed-retry','intraday-status','live-quote',
  'intraday','auction-poll','execution-ledger','trend-workspace','trend-paths','trend-plans',
  'tick-pulse','session-watch','five','indicator',
  'chart-feed-status','chart-watch','collect','jobs','minute-watch','automation',
]
export const REVIEW_ENDPOINTS = [
  'daily-review','lhb-daily','limit-diary','sector-evolution','concept-evidence','sector-members',
  'history','preparation','readiness','interface-audit','data-catalog','data-query',
  'data-quality-gate','data-quality-gate.csv','candidate-basis','trade-attribution',
  'holdout-comparison','strategy-evidence','leader-first-yin','legacy-research',
  'legacy-portfolio','legacy-replay','integration-status','history-study','recent-replay',
  'archive-segments','primary-replay','experiment-lab','auction-coverage-audit',
  'blogger-review','context-hold-study','context-timeline-replay','daily-backfill',
  'daily-backfill-progress','data-sample','entry-filter-audit','evolved-research','evolved-v2',
  'exit-study','expanded-strategy-sample','extended-holds-v6','five-day-exits',
  'gateway-opening-budget','history-coverage','hot-sector-exits','limit-lhb-iteration',
  'market-confirm-v3','market-minute-coverage','minute-anomalies','morning-setup-audit',
  'portfolio-v4','qfq-history-status','research-factor','sample-iteration','short-monthly-v5',
  'storage-management','strategy-brief','strategy-walkforward','risk-watch',
]
// 两面共用：跟随当前工作模式选择接口面，不再留在 /api/workbench 兼容层。
export const SHARED_ENDPOINTS = [
  'fuyao',
  'screen','mood-snapshot','capital-flow','simulation-account','shadow-account',
  'snapshot','classify','breadth','kline','chart-period','chart-warm','quote-search','market-minute-industries','feed-cadence','paper-observer',
  'auction-review','execution-desk','market-mood','plans','terminal-evidence','chart-overlay','index-chart','index-strip','sector-catalog','sector-kline',
]
const live = new Set(LIVE_ENDPOINTS), review = new Set(REVIEW_ENDPOINTS), shared = new Set(SHARED_ENDPOINTS)
let surface = 'live'
export const setSurface = mode => { surface = mode === 'review' ? 'review' : 'live' }
export const getSurface = () => surface

function head(url) {
  const prefix = '/api/workbench/'
  if (!url.startsWith(prefix)) return null
  const rest = url.slice(prefix.length)
  return rest.split(/[/?]/)[0]
}

export function surfacePath(url, params, mode = surface) {
  const name = head(url)
  if (!name) return url
  const rest = url.slice('/api/workbench/'.length)
  // `screen` 是两面共用的名字：显式 phase=review 或复盘模式才走复盘面。
  if (name === 'screen') {
    const phase = params?.phase
    return (phase ? phase === 'review' : mode === 'review') ? '/api/review/screen' : '/api/live/screen'
  }
  if (shared.has(name)) return (mode === 'review' ? '/api/review/' : '/api/live/') + rest
  if (live.has(name) && review.has(name)) return (mode === 'review' ? '/api/review/' : '/api/live/') + rest
  if (live.has(name)) return '/api/live/' + rest
  if (review.has(name)) return '/api/review/' + rest
  return url
}

// Arbitrary symbols, date ranges or intraday auctions cannot all be pre-fetched.
// These are the only synchronous cold reads. Matching requests reuse local receipts.
export const ON_DEMAND = ['sector-kline','stock-kline','minute','auction-curve','data-query']
