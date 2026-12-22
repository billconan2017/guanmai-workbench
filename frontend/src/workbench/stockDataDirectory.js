// Only bind a stock to a documented equity symbol parameter.
// market_tick_today is retired: three trading days of unverified pulses and no
// verified row. The directory must not offer an endpoint the collector dropped.
const quoteApis = ['market_quote','market_quote_pro','market_five','market_tick_history','kline_history','kline_vip_history','kline_history','market_indicator']
const reviewApis = ['lhb_daily','lhb_stock_trader_records','sector_of_stock','flow_stock_history','kline_stop_price_history','anomaly_stock_history','market_limit_perf','auction_limit_perf']
export const stockTabs = ['盘口与分时','资金与复盘','个股因子','财报与持仓','公告与风险','技术指标']

export function stockEndpoints(catalog, code, tab) {
  const beijing = /^(4|8|92)/.test(code)
  const bindable = item => item.params.some(p => ['ts_code','full_code','stock_code','code'].includes(p.name))
  if (tab === '个股因子') return catalog.filter(x => x.api.startsWith('factors_') && bindable(x))
  if (tab === '财报与持仓' || tab === '技术指标' || tab === '公告与风险') {
    return catalog.filter(x => {
      if (!bindable(x)) return false
      if (tab === '公告与风险') return /^(announcement_|risk_)/.test(x.api)
      if (tab === '财报与持仓' && x.api.startsWith('corp_')) return true
      const prefix = tab === '财报与持仓' ? 'finance_' : 'indicator_'
      return x.api.startsWith(prefix) && x.api.startsWith(prefix + 'bj_') === beijing
    })
  }
  let keys = reviewApis
  if (tab === '盘口与分时') {
    if (beijing) keys = ['market_bj_quote','market_bj_five','market_tick_bj_today','market_tick_bj_history','market_bj_kline','kline_vip_history']
    else if (/^(688|689)/.test(code)) keys = ['market_kc_quote','market_kc_five',...quoteApis]
    else keys = quoteApis
  }
  const byName = new Map(catalog.map(item => [item.api,item]))
  return keys.map(k => byName.get(k)).filter(Boolean)
}

const workflows = {
  '盘前竞价': /^(auction_morning_|auction_one_word_|auction_limit_|basic_(trade_calendar|st_list|ipo_calendar)|trade_daily_tips)/,
  '盘中跟踪': /^(market_|quote_|kline_|idx_|index_|monitor_|flow_|stockpool_|anomaly_|sector_|northbound_)/,
  '盘后复盘': /^(lhb_|auction_tail_|stockpool_|flow_|sector_|northbound_|anomaly_|trade_|kline_|holding_|risk_)/,
  '选股研究': /^(factors_|indicator_|finance_|corp_|holding_|risk_|announcement_|rank_|monitor_|sector_|basic_|fund_stock_holding)/
}
export const workflowNames = [...Object.keys(workflows), '全部接口']
export function inWorkflow(api, workflow) {
  return workflow === '全部接口' || !!workflows[workflow]?.test(api)
}

function minuteWindow(day, now) {
  // End-labelled bars. A one-hour segment never straddles the midday recess.
  const parts = new Intl.DateTimeFormat('en-CA',{timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hourCycle:'h23'}).formatToParts(now)
  const clock = Object.fromEntries(parts.map(p => [p.type,p.value]))
  const today = [clock.year,clock.month,clock.day].join('-')
  let end = 900
  let sessionStart = 780
  if (day === today) {
    const minute = Number(clock.hour)*60 + Number(clock.minute)
    if (minute <= 780) {
      sessionStart = 570
      end = Math.min(690, Math.max(sessionStart,minute))
    } else {
      end = Math.min(end,minute)
    }
  }
  const stamp = m => day.replaceAll('-','') + String(Math.floor(m/60)).padStart(2,'0') + String(m%60).padStart(2,'0') + '00'
  return {st:stamp(Math.max(sessionStart,end-60)), et:stamp(end)}
}

export function defaultQuery(item, code, day, now = new Date()) {
  const params = {}
  for (const p of item.params) {
    let value = item.sample_params?.[p.name] ?? (p.required ? p.example ?? '' : '')
    if (day) {
      if (['trade_date','tradeDate','date','endDate'].includes(p.name)) value = day
      if (p.name === 'et') value = day.replaceAll('-','')
      if (p.name === 'st' || p.name === 'startDate') {
        const start = new Date(day+'T00:00:00Z')
        start.setUTCDate(start.getUTCDate() - (item.api.startsWith('finance_') ? 365 : 30))
        const iso = start.toISOString().slice(0,10)
        value = p.name === 'st' ? iso.replaceAll('-','') : iso
      }
    }
    if (code && ['ts_code','stock_code','full_code','code'].includes(p.name)) {
      const symbol = String(code).split('.')[0]
      const exchange = /^(4|8|92)/.test(symbol) ? 'BJ' : /^6/.test(symbol) ? 'SH' : 'SZ'
      value = p.name === 'full_code' ? symbol + '.' + exchange : symbol
    }
    params[p.name] = value
  }
  if ((code || ['kline_vip_history','kline_history','idx_bars_history'].includes(item.api)) && ['market_bj_kline','kline_history','idx_bars_history','kline_history','kline_vip_history'].includes(item.api)) {
    const minute = item.api === 'kline_vip_history'
    Object.assign(params, {interval:minute ? '1':'5',cq:'n',lt:minute ? 60:48})
    if (day) Object.assign(params, minute ? minuteWindow(day,now) : {st:day.replaceAll('-','')+'093000',et:day.replaceAll('-','')+'150000'})
  }
  return params
}

export function bookLevels(row){
  if(!row || !['pb','ps','vb','vs'].every(k=>Array.isArray(row[k]) && row[k].length===5))return null
  const price=n=>Number.isFinite(n) && n>0?n.toFixed(2):'—'
  const size=n=>Number.isFinite(n) && n>=0?n.toLocaleString('zh-CN'):'—'
  return row.pb.map((bid,i)=>({bid:price(bid),bidSize:size(row.vb[i]),ask:price(row.ps[i]),askSize:size(row.vs[i])}))
}

// 涨跌停结构 / 集合竞价表现：单股盘后日级序列，取不晚于所选日期的最新一条。
// 字段口径来自量脉文档（market_limit_perf：dr 方向 / su 涨停时间 / bu 炸板次数 /
// ua 涨停金额(元) / vr 封成比 / fr 封流比 / sc 几板；auction_limit_perf：ov/cv/fv 竞价量(手) / bp 竞昨比）。
const shTime = ms => {
  const n = Number(ms)
  if (!Number.isFinite(n) || n <= 0) return ''
  return new Intl.DateTimeFormat('zh-CN',{timeZone:'Asia/Shanghai',hour:'2-digit',minute:'2-digit',hourCycle:'h23'}).format(new Date(n))
}
export function limitPerfHighlights(api, rows, day) {
  const asDate = v => {
    const m = /^(\d{4})-?(\d\d)-?(\d\d)(?:$|[T ])/u.exec(String(v || ''))
    return m ? [m[1],m[2],m[3]].join('-') : ''
  }
  const dated = (rows || []).map(row => ({row, at: asDate(row.t)}))
    .filter(x => x.at && x.at <= day)
    .sort((a,b) => b.at.localeCompare(a.at))
  if (api === 'market_limit_perf') {
    // 只取真正触板（dr=1 涨停 / dr=2 跌停）的记录；没有触板就不出卡片。
    const {row, at} = dated.find(x => Number(x.row.dr) === 1 || Number(x.row.dr) === 2) || {}
    if (!row) return null
    const fields = [
      {key:'dr', label:'方向', value: Number(row.dr) === 1 ? '涨停' : '跌停'},
      {key:'su', label:'涨停时间', value: shTime(row.su) || '—'},
      {key:'sc', label:'几板', value: row.sc},
      {key:'bu', label:'炸板次数', value: row.bu},
      {key:'vr', label:'封成比', value: row.vr},
      {key:'fr', label:'封流比', value: row.fr},
      {key:'ua', label:'涨停金额', value: Number.isFinite(Number(row.ua)) && Number(row.ua) > 0 ? (Number(row.ua)/1e8).toFixed(2)+' 亿' : null}
    ].filter(f => f.value != null && f.value !== '')
    return fields.length ? {fields, at, period:null, kind:'最近一次触板'} : null
  }
  if (api === 'auction_limit_perf') {
    const {row, at} = dated[0] || {}
    if (!row) return null
    const fields = [
      {key:'ov', label:'开盘竞价量（手）', value: row.ov},
      {key:'cv', label:'收盘竞价量（手）', value: row.cv},
      {key:'fv', label:'盘后定价量（手）', value: row.fv},
      {key:'bp', label:'竞昨比（源字段）', value: row.bp}
    ].filter(f => f.value != null && f.value !== '')
    return fields.length ? {fields, at, period:null, kind:'当日集合竞价'} : null
  }
  return null
}

// Choose one dated observation; keep finance report period and first public date distinct.
export function researchHighlights(api, rows, day) {
  const columns = {
    factors_valuation: [['pe_ttm','市盈率 TTM（倍）'],['pb','市净率（倍）'],['ps_ttm','市销率 TTM（倍）']],
    finance_income_statement: [['yyzsr','营业总收入'],['jlr','净利润']],
    finance_balance_sheet: [['zczj','资产总计'],['fzhj','负债合计']],
    finance_cashflow_statement: [['jyhdcsdxjlj','经营现金流净额'],['jlr','净利润']],
    flow_stock_history: [['zmbtdcje','主买特大单成交额'],['zmstdcje','主卖特大单成交额'],['dddx','大单动向']]
  }
  if (['market_limit_perf','auction_limit_perf'].includes(api)) return limitPerfHighlights(api, rows, day)
  const family = String(api || '').replace('finance_bj_','finance_')
  if (!columns[family] || !day) return null
  const asDate = v => {
    const m = /^(\d{4})-?(\d\d)-?(\d\d)(?:$|[T ])/u.exec(String(v || ''))
    return m ? [m[1],m[2],m[3]].join('-') : ''
  }
  const finance = family.startsWith('finance_')
  const dated = (rows || []).map(row => ({row,at:asDate(finance?row.plrq:row.trade_date || row.t),period:asDate(row.jzrq)}))
    .filter(x=>x.at && x.at<=day && (!finance || x.period && x.period<=x.at))
    .sort((a,b)=>b.at.localeCompare(a.at) || b.period.localeCompare(a.period))
  if (!dated.length) return null
  const {row,at,period}=dated[0]
  const fields=columns[family].flatMap(([key,label])=>{
    const raw=row[key] ?? row.factors?.[key]
    if(typeof raw!=='number' && (typeof raw!=='string' || !raw.trim())) return []
    const value=Number(raw)
    return Number.isFinite(value) ? [{key,label,value}] : []
  })
  return fields.length ? {fields,at,period:finance?period:null,kind:finance?'财报披露日':'数据日期'} : null
}
