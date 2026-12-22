import {sourceStamp} from './marketFreshness.js'
import {sectorFlowRow} from './sectorFlowLens.js'
import {preferTradable} from './tradable.js'

const apis={
  dragon:['lhb-daily'],capital:['capital-flow'],auction:['auction-review'],
  sector:['auction-review','capital-flow'],mood:['mood-snapshot'],monitor:['intraday-monitor']
}
export const sourcesFor=page=>apis[page] || []
export const titleFor=page=>({dragon:'上榜交易明细',capital:'资金流向排名',auction:'早盘竞价结果',sector:'板块强弱对照',mood:'市场情绪与股池',monitor:'盘中监控雷达'})[page]
export const signed=v=>v>0?'wb-up':v<0?'wb-down':''

function hasNumber(v) {return v!==null && v!==undefined && v!=='' && Number.isFinite(+v)}
export function display(v,format='text',missing='—（盘中未采）') {
  if(v==null || v==='')return missing
  if(format==='text')return String(v)
  if(format==='clock'){
    const text=String(v).padStart(6,'0')
    return /^\d{6}$/.test(text)?text.slice(0,2)+':'+text.slice(2,4):String(v)
  }
  if(!hasNumber(v))return missing
  const n=+v
  if(format==='money'){
    const abs=Math.abs(n)
    if(abs>=1e8)return (n/1e8).toFixed(2)+'亿'
    if(abs>=1e4)return (n/1e4).toFixed(1)+'万'
    return n.toLocaleString('zh-CN',{maximumFractionDigits:2})+'元'
  }
  if(format==='pct')return (n>0?'+':'')+n.toFixed(2)+'%'
  if(format==='ratio')return n.toFixed(2)+'%'
  if(format==='multiple')return n.toFixed(2)+'×'
  return n.toLocaleString('zh-CN',{maximumFractionDigits:2})
}
export function timestamp(iso) {
  return sourceStamp(iso)?.full || '时间待核'
}

export function sectorFacts(kind,row,day,at,feed) {
  if (!row?.name) return null
  const metric=(label,field,format,unit='',tone='')=>({
    label, value:hasNumber(row[field]) ? display(row[field],format)+unit : '—',
    tone:hasNumber(row[field]) ? tone : '',
  })
  const breadth=()=>[
    metric('上涨家数','up','num',' 家','wb-up'),
    metric('下跌家数','down','num',' 家','wb-down'),
  ]
  let context,metrics,archiveAt
  let timeLabel='数据时间'
  switch (kind) {
    case 'auction':
      context=row.late?'开盘后补录':'集合竞价'
      timeLabel=row.late?'首次收到':'竞价采集时间'
      if(row.late)at=row.received_at
      metrics=[metric('竞价涨幅','auction_change','pct','',signed(row.auction_change)),
        ...breadth(),metric('成分总数','members','num',' 家')]
      break
    case 'quote':
      context='盘中行业 · 等权样本'
      metrics=[metric('样本均涨幅','change','pct','',signed(row.change)),
        ...breadth(),metric('有效样本','count','num',' 家')]
      break
    case 'flow': {
      const days=Number(row.window_days)
      const window=days===1 ? '当日' : Number.isInteger(days)&&days>1 ? '近'+days+'日' : '统计区间待核'
      const group={industry:'行业资金',concept:'概念资金'}[row.kind] || '板块资金'
      const api={industry:'flow_csrc_industry',concept:'flow_sector_map'}[row.kind]
      const source=feed?.source_availability?.[api]
      timeLabel='来源行情时间'
      at=row.source_at || source?.source_at_by_code?.[row.code] || source?.source_at || null
      if(feed?.source_window?.kind==='eod') archiveAt=feed.updated_at || feed.source_window.at
      context=group+' · '+window
      metrics=[metric('净流入','net_inflow','money','',signed(row.net_inflow)),
        metric('区间涨跌幅','change_pct','pct','',signed(row.change_pct))]
      break
    }
    case 'mood':
      context='涨停股池 · 行业统计'
      metrics=[metric('涨停家数','count','num',' 家')]
      break
    default:
      return null
  }
  let memberKind
  if(kind==='auction' && /^\d{6,8}$/.test(row.code))memberKind='auction'
  if(kind==='flow' && ['industry','concept'].includes(row.kind) && /^BK\d+$/.test(row.code))memberKind=row.kind
  const memberQuery=memberKind && /^\d{4}-\d\d-\d\d$/.test(day) ? {day,kind:memberKind,code:row.code} : null
  return {title:row.name,code:row.code || '',context,day,at,timeLabel,archiveAt,metrics,memberQuery}
}

export function checkedSectorMembers(query, result) {
  if (!query || result?.day!==query.day || result?.kind!==query.kind || result?.code!==query.code) {
    return {status:'error',reason:'成分记录的日期或板块不匹配',items:[]}
  }
  if (result.status==='missing') return {status:'missing',reason:'该日未留存同口径成分',items:[]}
  if (!['ready','partial'].includes(result.status) || !Array.isArray(result.items)) {
    return {status:'error',reason:'成分记录无法核验',items:[]}
  }
  const seen=new Set()
  const items=result.items.filter(row=>{
    if (typeof row?.code!=='string' || !/^\d{6}$/.test(row.code) || seen.has(row.code)) return false
    seen.add(row.code)
    return true
  })
  const partial=result.status==='partial' || items.length!==result.items.length
  return {status:partial?'partial':'ready',items,source_at:result.source_at,received_at:result.received_at,label:result.label || '当日成分',
    reason:partial?(result.reason || '仅展示已核验的成分'):null}
}

export function sectorTimeText(at) {
  const stamp=sourceStamp(at)
  if(!stamp) return '时间待核'
  // Keep minute-only evidence at the precision supplied by the source.
  return /^\d{4}-\d\d-\d\d[T ]\d\d:\d\d(?:Z|[+-]\d\d:\d\d)?$/.test(at)
    ? stamp.full.slice(0,16) : stamp.full
}
const col=(key,label,format='text',tint=false)=>({key,label,format,tint})
const symbol=col('stock','股票'), block=col('name','板块')
const pct=col('change_pct','涨跌幅','pct',true), turnover=col('turnover','成交额','money')
const net=col('net_inflow','净流入','money',true)
const auctionPct=col('auction_change','竞价涨幅','pct',true)
const grabColumns=[symbol,auctionPct,col('order_amount','抢筹委托额','money'),turnover,col('open_amount','开盘金额','money')]
const tailColumns=[symbol,auctionPct,col('order_amount','尾盘委托额','money'),turnover,col('open_amount','开盘金额','money')]
const stockStatColumns=[symbol,col('count','上榜次数','num'),col('buy_amount','上榜买入','money'),
  col('sell_amount','上榜卖出','money'),col('net_amount','净额','money',true)]
const institutionColumns=[symbol,col('buy_count','机构买席','num'),col('buy_amount','机构买入','money'),
  col('sell_count','机构卖席','num'),col('sell_amount','机构卖出','money'),col('net_amount','机构净额','money',true)]
const sectorColumns=[block,auctionPct,col('up','上涨家数','num'),col('down','下跌家数','num'),col('members','成分总数','num')]
const flowColumns=days=>[block,col('net_inflow','近'+days+'日净流入','money',true),col('change_pct','近'+days+'日涨跌幅','pct',true)]
const stageColumns=[symbol,pct,col('turnover_rate','换手率','ratio'),col('net_rate_3','近3日净占比','pct',true),
  col('net_rate_5','近5日净占比','pct',true),col('net_rate_10','近10日净占比','pct',true),
  col('net_rate_20','近20日净占比','pct',true),col('net_rate_60','近60日净占比','pct',true)]
const consecutiveColumns=[symbol,col('days','连续流入天数','num'),col('net_inflow','区间净流入','money',true),
  col('main_net_inflow','主力净流入','money',true),col('period_change','区间涨跌幅','pct',true),col('period_turnover','区间换手','ratio')]
const rankInflowColumns=[symbol,pct,col('turnover','成交额','money'),net,col('net_rate','净流入率','pct',true),
  col('inflow','流入额','money'),col('outflow','流出额','money')]
const radarDirection={high:'新高',low:'新低',rise:'连涨',fall:'连跌'}
const directionalRows=rows=>rows?.map(r=>({...r,direction:radarDirection[r.extreme || r.streak]}))
const extremeColumns=[symbol,col('direction','方向'),pct,col('high','最高价','num'),col('low','最低价','num'),
  col('change5','5日涨幅','pct',true),col('change10','10日涨幅','pct',true),col('change20','20日涨幅','pct',true)]
const surgeColumns=[symbol,pct,col('volume_ratio','较前日倍数','multiple'),col('volume_change_pct','成交量变化','pct',true),
  col('volume','成交量（股）','num'),col('prior_volume','前日成交量（股）','num')]
const surgeDaysColumns=[symbol,col('surge_days','放量天数','num'),col('period_change','区间涨幅','pct',true),col('period_turnover','区间换手','ratio')]
const streakColumns=[symbol,col('direction','方向'),col('streak_days','连续天数','num'),col('streak_change','区间涨跌幅','pct',true),col('turnover_rate','换手率','ratio')]
const poolColumns=[symbol,pct,col('sector','行业'),turnover,col('first_limit','首封时间','clock')]
const section=(id,label,rows,columns,options={})=>({id,label,rows:rows||[],columns,...options})
// 整列全空（如 12-11 竞价板块样本的成分总数 members 未采集）时隐藏该列，
// 绝不用涨/跌家数相加冒充成分数；缺失原因回填到 options.missingColumns 供可展开说明。
const COLUMN_MISSING_NOTE={members:'成分总数未采集，已隐藏该列（涨/跌家数为竞价时点快照，不等于成分数）'}
function dropAllMissing(rows,columns,keys){
  const rs=rows||[]
  if(!rs.length)return {columns,missing:[]}
  const missing=keys.filter(k=>rs.every(r=>r[k]==null || r[k]===''))
  if(!missing.length)return {columns,missing:[]}
  return {columns:columns.filter(c=>!missing.includes(c.key)),missing}
}
const gapFor=(panel,api)=>(panel?.gaps||[]).some(g=>g.startsWith(api+'：'))

export function radarReceipt(feed) {
  const radar=feed?.radar
  if(!radar || radar.business_day!==feed.day || radar.kind!=='liangmai_native')return null
  const received=timestamp(radar.last_received_at)
  const entries=Object.entries(radar.receipts||{})
  return {late:radar.late, date:radar.business_day, received, count:entries.length,
    details:entries.map(([api,row])=>({api,at:timestamp(row.received_at),rows:row.rows}))}
}

export function tables(page,feeds,flowDays=3) {
  const dragon=feeds['lhb-daily'],flow=feeds['capital-flow'],auction=feeds['auction-review'],mood=feeds['mood-snapshot'],monitor=feeds['intraday-monitor']
  const sectors=auction?.sectors||[]
  function flowSection(kind,label,api) {
    const rows=(flow?.sectors||[]).filter(row=>row.kind===kind).map(row=>sectorFlowRow(row,flowDays))
    return section(kind,label,rows,flowColumns(flowDays),{
      unavailable:gapFor(flow,api),hasWindowData:rows.some(row=>row.net_inflow!==null || row.change_pct!==null),
    })
  }
  const industry=flowSection('industry','行业','flow_csrc_industry')
  const concepts=flowSection('concept','概念','flow_sector_map')
  const sectorDrop=dropAllMissing(sectors,sectorColumns,['members'])
  const later=(auction?.late_sectors||[]).filter(r=>r.late && r.day===auction.day && r.received_at?.slice(0,10)===auction.day)
  const supplemental=later.length?[section('lateBoards','开盘补录',later,sectorDrop.columns)]:[]
  const sectorAuction=section('auctions','竞价板块',sectors,sectorDrop.columns,{unavailable:gapFor(auction,'auction_morning_sector_pro') && !sectors.length,missingColumns:sectorDrop.missing.map(k=>COLUMN_MISSING_NOTE[k]).filter(Boolean)})
  if(page==='dragon')return [
    section('listings','个股披露',dragon?.items,[symbol,col('reason','上榜原因'),col('window','统计区间'),col('buy_amount','买入额','money'),
      col('sell_amount','卖出额','money'),col('net_amount','净额','money',true),col('seats','席位与原因')],{unavailable:gapFor(dragon,'lhb_daily')}),
    section('branches','营业部 · 近5日',dragon?.branches,[col('name','营业部'),col('count','上榜次数','num'),
      col('buy_amount','累计买入','money'),col('sell_amount','累计卖出','money')],{unavailable:gapFor(dragon,'lhb_branch_stat')}),
    section('stats','个股上榜统计 · 近5日',dragon?.stock_stats,stockStatColumns,{unavailable:gapFor(dragon,'lhb_stock_stat')}),
    section('institutions','机构席位追踪 · 近5日',dragon?.institutions,institutionColumns,{unavailable:gapFor(dragon,'lhb_institution_track')}),
    section('institutionDetail','机构席位明细 · 当日',dragon?.institution_detail,[symbol,col('side','方向'),col('buy_amount','买入','money'),
      col('sell_amount','卖出','money')],{unavailable:gapFor(dragon,'lhb_institution_detail')})]
  if(page==='capital')return [industry,concepts,section('stocks','个股 · 当日',flow?.stocks,[symbol,net,...(flow?.stock_ranking?.origin_order_by==='main_net_rate'?[col('main_net_rate','主力净流入率','ratio')]:[]),pct],
    {unavailable:gapFor(flow,flow?.stock_ranking?.source_api || 'flow_main_inflow_rank') && !flow?.stocks?.length}),
    section('consecutive','连续主力净流入',flow?.consecutive_inflow,consecutiveColumns,{unavailable:gapFor(flow,'flow_main_consecutive')}),
    section('stage','多周期净流入占比',flow?.stage_overview,stageColumns,{unavailable:gapFor(flow,'flow_stock_stage_overview')}),
    section('netInflowRank','净流入额排行',flow?.net_inflow_rank,rankInflowColumns,{unavailable:gapFor(flow,'flow_net_inflow_rank')})]
  if(page==='sector')return [sectorAuction,industry,concepts,...supplemental]
  if(page==='auction'){
    const ranked=key=>[...(auction?.grabs||[])].filter(r=>r[key]!=null).sort((a,b)=>a[key]-b[key])
    const tailRanked=key=>[...(auction?.tail_grabs||[])].filter(r=>r[key]!=null).sort((a,b)=>a[key]-b[key])
    return [section('amount','抢筹委托榜',ranked('rank_amount'),grabColumns,{group:'早盘竞价',unavailable:gapFor(auction,'auction_morning_grab_amount')}),
      section('turnover','抢筹成交额榜',ranked('rank_turnover'),grabColumns,{group:'早盘竞价',unavailable:gapFor(auction,'auction_morning_grab_turnover')}),
      section('open','开盘金额榜',ranked('rank_open'),grabColumns,{group:'早盘竞价',unavailable:gapFor(auction,'auction_morning_grab_open')}),
      section('change','抢筹涨幅榜',ranked('rank_change'),grabColumns,{group:'早盘竞价',unavailable:gapFor(auction,'auction_morning_grab_change')}),
      section('one','竞价一字板',auction?.one_word_limit,[symbol],{group:'早盘竞价',unavailable:gapFor(auction,'auction_one_word_limit'),
        empty:auction?.one_word_counts?.zt1Count===0 && auction?.one_word_counts?.zt2Count===0?'当日竞价一字涨停 0 只':null}),{...sectorAuction,group:'早盘竞价'},...supplemental,
      section('tailAmount','尾盘抢筹榜 · 15:10后',tailRanked('tail_amount'),tailColumns,{group:'尾盘',unavailable:gapFor(auction,'auction_tail_grab_amount')}),
      section('tailTurnover','尾盘成交额榜',tailRanked('tail_turnover'),tailColumns,{group:'尾盘',unavailable:gapFor(auction,'auction_tail_grab_turnover')}),
      section('tailClose','尾盘收盘榜',auction?.tail_close,tailColumns,{group:'尾盘',unavailable:gapFor(auction,'auction_tail_grab_close')}),
      section('tailChange','尾盘涨幅榜',tailRanked('tail_change'),tailColumns,{group:'尾盘',unavailable:gapFor(auction,'auction_tail_grab_change')})]
  }
  if(page==='monitor')return [
    section('extremes','创新高 / 创新低',directionalRows(monitor?.new_extremes),extremeColumns,
      {unavailable:gapFor(monitor,'monitor_new_high') && gapFor(monitor,'monitor_new_low')}),
    section('surge','成交量异动',monitor?.turnover_surge,surgeColumns,{unavailable:gapFor(monitor,'monitor_turnover_surge')}),
    section('volumeDays','连续放量',monitor?.volume_surge_days,surgeDaysColumns,{unavailable:gapFor(monitor,'monitor_volume_surge_days')}),
    section('streaks','连涨 / 连跌',directionalRows(monitor?.day_streaks),streakColumns,
      {unavailable:gapFor(monitor,'monitor_rise_days') && gapFor(monitor,'monitor_fall_days')})]
  if(page==='mood')return [
    section('up','涨停股池',mood?.limit_up,[symbol,col('limit_height','连板数','num'),...poolColumns.slice(1)],{unavailable:gapFor(mood,'stockpool_limit_up')}),
    section('broken','炸板股池',mood?.broken,poolColumns,{unavailable:gapFor(mood,'stockpool_broken_board')}),
    section('strong','强势股池',mood?.strong,[symbol,pct,col('price','现价','num'),col('sector','行业'),turnover],{unavailable:gapFor(mood,'stockpool_strong')})]
  return []
}

const metricTones={
  '披露股票':'violet','披露条目':'violet','上榜营业部 · 近5日':'violet',
  '上榜个股统计':'violet','机构追踪个股':'teal','机构席位明细':'info',
  '行业板块':'teal','概念板块':'teal','个股资金记录':'teal','竞价板块':'info',
  '连续净流入个股':'teal','多周期净流入个股':'teal','净流入排行个股':'teal',
  '创新高/新低':'violet','成交量异动':'info','连续放量':'info','连涨/连跌':'info',
  '抢筹上榜股':'teal','一字首板':'up','一字二板及以上':'up','榜内上涨':'up',
  '榜内下跌':'down','上涨家数占比':'up','打板成功率':'teal','最高连板':'violet','连板家数':'info',
}
const metric=(label,value,format='num')=>({label,value,format,tone:metricTones[label]})
const actualCount=(panel,key,api)=>!panel || gapFor(panel,api) && !panel[key]?.length ? null : panel[key]?.length
export function metrics(page,feeds,ladder) {
  const dragon=feeds['lhb-daily'],flow=feeds['capital-flow'],auction=feeds['auction-review'],mood=feeds['mood-snapshot'],monitor=feeds['intraday-monitor']
  if(page==='dragon')return [metric('披露股票',actualCount(dragon,'items','lhb_daily')),metric('披露条目',dragon?.items?.length?dragon.items.reduce((n,r)=>n+r.listings.length,0):null),
    metric('上榜营业部 · 近5日',actualCount(dragon,'branches','lhb_branch_stat')),
    metric('上榜个股统计',actualCount(dragon,'stock_stats','lhb_stock_stat')),
    metric('机构追踪个股',actualCount(dragon,'institutions','lhb_institution_track')),
    metric('机构席位明细',actualCount(dragon,'institution_detail','lhb_institution_detail'))]
  if(page==='capital'){
    const count=kind=>flow && !gapFor(flow,kind==='industry'?'flow_csrc_industry':'flow_sector_map')?flow.sectors.filter(r=>r.kind===kind).length:null
    return [metric('行业板块',count('industry')),metric('概念板块',count('concept')),metric('个股资金记录',actualCount(flow,'stocks','flow_main_inflow_rank')),
      metric('连续净流入个股',actualCount(flow,'consecutive_inflow','flow_main_consecutive')),
      metric('多周期净流入个股',actualCount(flow,'stage_overview','flow_stock_stage_overview')),
      metric('净流入排行个股',actualCount(flow,'net_inflow_rank','flow_net_inflow_rank'))]
  }
  if(page==='monitor')return [
    metric('新高 / 新低记录',actualCount(monitor,'new_extremes','monitor_new_high')),
    metric('成交量异动',actualCount(monitor,'turnover_surge','monitor_turnover_surge')),
    metric('连续放量',actualCount(monitor,'volume_surge_days','monitor_volume_surge_days')),
    metric('连涨/连跌',actualCount(monitor,'day_streaks','monitor_rise_days'))]
  if(page==='auction')return [metric('竞价板块',auction?.sectors?.length||null),metric('抢筹上榜股',auction?.grabs?.length||null),
    metric('一字首板',auction?.one_word_counts?.zt1Count),metric('一字二板及以上',auction?.one_word_counts?.zt2Count),
    metric('尾盘抢筹股',actualCount(auction,'tail_grabs','auction_tail_grab_amount'))]
  if(page==='sector')return [metric('竞价板块',auction?.sectors?.length||null),metric('榜内上涨',auction?.sectors?.length?auction.sectors.filter(r=>r.auction_change>0).length:null),
    metric('榜内下跌',auction?.sectors?.length?auction.sectors.filter(r=>r.auction_change<0).length:null)]
  const scope=ladder?.missing>0 ? '已核验样本' : '涨停池'
  const vendor=mood?.source_availability?.anomaly_emotion_cycle?.present ? mood.emotion?.success_rate : null
  return [
    {label:scope+'最高连板',value:ladder?.height,format:'num',unit:'板',tone:'violet'},
    {label:scope+'连板家数',value:ladder?.consecutive,format:'num',unit:'家',tone:'info'},
    {label:'量脉情绪周期 · 打板成功率',value:vendor,format:'ratio',tone:'teal'}
  ]
}
function board(title,rows,field,format,{limit=3,negative=false,stocks=false,sectorKind=null}={}) {
  // Tradable boards lead the top-N: partition before slicing, keep rank inside each group.
  const list=preferTradable(rows.filter(r=>hasNumber(r[field]))).slice(0,limit)
  const max=Math.max(1,...list.map(r=>Math.abs(r[field])))
  return {title,rows:list.map(r=>({name:r.name,stockCode:stocks?r.code:null,value:negative?-r[field]:r[field],format,
    sector:sectorKind ? r : null,sectorKind,
    width:Math.max(1,Math.round(Math.abs(r[field])/max*100))}))}
}
export function highlights(page,feeds) {
  const a=feeds['auction-review'],f=feeds['capital-flow'],d=feeds['lhb-daily'],m=feeds['mood-snapshot'],mon=feeds['intraday-monitor']
  const auctionRank=()=>board('竞价领涨前三',(a?.sectors||[]).filter(r=>r.auction_change>0).sort((x,y)=>y.auction_change-x.auction_change),'auction_change','pct',{sectorKind:'auction'})
  // 领跌：升序取最负，保留负号让红涨绿跌着色，绝不把涨跌按板块同名拼接。
  const auctionLag=()=>{const rows=[...(a?.sectors||[])].filter(r=>hasNumber(r.auction_change)&&r.auction_change<0)
    .sort((x,y)=>x.auction_change-y.auction_change);return board('竞价领跌前三',rows,'auction_change','pct',{sectorKind:'auction'})}
  const sectors=f?.sectors||[]
  const industryLeaders=()=>sectors.filter(r=>r.kind==='industry' && Number(r.window_days)===3 && r.net_inflow>0)
    .sort((a,b)=>b.net_inflow-a.net_inflow)
  if(page==='dragon')return [board('单日净买入前五',d?.top_buy||[],'net_buy','money',{limit:5,stocks:true}),board('单日净卖出前五',d?.top_sell||[],'net_sell','money',{limit:5,negative:true,stocks:true})]
  if(page==='capital' && !f)return []
  if(page==='capital')return [
    board('行业净流入前三 · 截至 '+f.day+' 近3日',industryLeaders(),'net_inflow','money',{sectorKind:'flow'}),
    board((f.stock_ranking && !f.stock_ranking.batch_complete?'已核验样本内主力净流入前三':'当日个股主力净流入前三')+' · '+f.day,(f.stocks||[]).filter(r=>r.window_days===1 && r.net_inflow>0)
      .sort((a,b)=>b.net_inflow-a.net_inflow),'net_inflow','money',{stocks:true}),
  ]
  if(page==='monitor'){
    if(!mon)return []
    const streakRows=(mon.day_streaks||[]).filter(r=>r.streak==='rise').sort((x,y)=>y.streak_days-x.streak_days)
    return [board('成交量异动 · 倍数前三',[...(mon.turnover_surge||[])].sort((x,y)=>y.volume_ratio-x.volume_ratio),'volume_ratio','multiple',{stocks:true}),
      board('连涨天数前三',streakRows,'streak_days','num',{stocks:true}),
      board('创新高 · 当日涨幅前三',(mon.new_extremes||[]).filter(r=>r.extreme==='high').sort((x,y)=>y.change_pct-x.change_pct),'change_pct','pct',{stocks:true})]
  }
  if(page==='sector')return [auctionRank(),auctionLag(),board('行业净流入前三 · 近3日',industryLeaders(),'net_inflow','money',{sectorKind:'flow'})]
  if(page==='auction')return [auctionRank(),board('抢筹委托额前三',[...(a?.grabs||[])].filter(r=>r.rank_amount!=null).sort((x,y)=>x.rank_amount-y.rank_amount),'order_amount','money',{stocks:true})]
  const counts=new Map()
  for(const r of m?.limit_up||[])if(r.sector)counts.set(r.sector,(counts.get(r.sector)||0)+1)
  const ordered=[...counts].map(([name,count])=>({name,count})).sort((a,b)=>b.count-a.count)
  return [board('涨停最集中行业',ordered,'count','num',{sectorKind:'mood'}),
    board('连板高度前三',[...(m?.limit_up||[])].filter(r=>r.limit_height>1).sort((a,b)=>b.limit_height-a.limit_height),'limit_height','num',{stocks:true})]
}
