export const navGroups = [
  {name: '盘前', mode: 'live', items: [{key:'auction', name:'竞价复盘'}]},
  {name: '盘中', mode: 'live', items: [
    {key:'overview', name:'今日总览'}, {key:'wire', name:'实时要闻'}, {key:'screen', name:'标的工作台'},
    {key:'execution', name:'模拟账户'}, {key:'mood', name:'盘中情绪'}, {key:'monitor', name:'监控雷达'},
    {key:'industry', name:'行业热力'}, {key:'pool', name:'涨跌停池'}, {key:'fundflow', name:'盘中资金流'}
  ]},
  {name: '盘后', mode: 'review', items: [
    {key:'diary', name:'涨停日记'}, {key:'review', name:'复盘报告'}, {key:'dragon', name:'龙虎榜'},
    {key:'capital', name:'资金流向'}, {key:'sector', name:'板块与竞价'},
    {key:'replay', name:'历史回溯'}, {key:'research', name:'次日备选'}, {key:'plans', name:'观察计划'},
    {key:'news', name:'要闻与热点'}
  ]},
  {name: '资料', mode: 'review', items: [
    {key:'strategy', name:'策略选股'}, {key:'data', name:'数据与证据'}, {key:'system', name:'系统全览'}
  ]}
]
export const navigation = navGroups.flatMap(group => group.items)
// 实盘只挂盘前/盘中，复盘只挂盘后/资料：两面导航不再混在一栏。
export const navGroupsFor = mode => navGroups.filter(group => group.mode === (mode === 'review' ? 'review' : 'live'))
export const pagesForMode = mode => new Set(navGroupsFor(mode).flatMap(group => group.items.map(item => item.key)))
export const defaultPageFor = mode => mode === 'review' ? 'review' : 'overview'
export const historyPages = new Set(['replay'])
export const panelPages = new Set(['auction','dragon','capital','mood','sector','monitor'])
const shDate = new Intl.DateTimeFormat('en-CA', {timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit'})
export const tradingDay = (at = Date.now()) => shDate.format(at)

export function validReviewDay(day, today) {
  return typeof day === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(day) && day <= today
    && Number.isFinite(Date.parse(day)) && new Date(day).toISOString().slice(0,10) === day
}

export function routeContext(search, today) {
  const query = new URLSearchParams(search)
  const requested = query.get('page')
  // Keep bookmarks created when the diary lived under the mood panel.
  const key = requested==='wire' && query.get('mode')==='review' ? 'news'
    : requested==='mood' && query.get('panel')==='diary' ? 'diary'
    : requested==='portfolio' ? 'execution'
    : requested==='risk' ? 'review' : requested
  const page = navigation.some(n=>n.key===key) ? key : 'overview'
  // 只属于复盘面的页面（盘后/资料、非盘中共用面板）直接进复盘，
  // 否则侧栏里没有可高亮项；盘中共用面板仍按传入 mode 或默认实盘。
  const reviewOnly = pagesForMode('review').has(page) && !panelPages.has(page)
  const mode = reviewOnly || historyPages.has(page) || query.get('mode') === 'review' ? 'review' : 'live'
  const day = query.get('day') || today
  return {page, mode, day:mode === 'review' && validReviewDay(day,today) ? day : today}
}
export const healthSources = [
  ['market_snapshot_all','行情'], ['stockpool_limit_up','涨停'],
  ['stockpool_broken_board','炸板'], ['anomaly_emotion_cycle','情绪']
]
