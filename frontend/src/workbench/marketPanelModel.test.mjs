import test from 'node:test'
import assert from 'node:assert/strict'
import {tables,highlights,display,radarReceipt,sectorFacts,sectorTimeText,checkedSectorMembers} from './marketPanelModel.js'
import { compareColumn } from './marketSort.js'

const dragonFeed={
  items:[],branches:[{name:'样本营业部',count:3,buy_amount:1,sell_amount:2}],
  stock_stats:[{code:'000001',count:2,buy_amount:1,sell_amount:2,net_amount:-1}],
  institutions:[{code:'000001',buy_amount:0,sell_amount:5,net_amount:0}],
  institution_detail:[{code:'000001',side:'卖出',buy_amount:1,sell_amount:5}],
  stat_window_days:5,branch_window_days:5,gaps:[],
}

test('dragon stat tables are labelled 近5日, matching the backend stat_window_days', () => {
  const sections=tables('dragon',{'lhb-daily':dragonFeed})
  const byId=Object.fromEntries(sections.map(s=>[s.id,s]))
  // stock_stats / institutions aggregate a five-day window upstream; calling
  // them 当日 made readers treat multi-day totals as one session (2026-12-11 audit).
  assert.equal(byId.stats.label,'个股上榜统计 · 近5日')
  assert.equal(byId.institutions.label,'机构席位追踪 · 近5日')
  assert.equal(byId.branches.label,'营业部 · 近5日')
  // The detail table is row-date scoped to the requested session, so 当日 stays.
  assert.equal(byId.institutionDetail.label,'机构席位明细 · 当日')
  assert.ok(byId.institutionDetail.columns.some(c=>c.key==='side'))
  assert.ok(byId.institutionDetail.columns.some(c=>c.key==='buy_amount'))
  assert.ok(byId.institutionDetail.columns.some(c=>c.key==='sell_amount'))
})

test('monitor radar exposes four boards and the capital page carries the three new flow ranks', () => {
  const mon={new_extremes:[{code:'600001',name:'样本',extreme:'high',change_pct:5.2,change5:9}],
    turnover_surge:[{code:'600002',name:'放量',volume_ratio:3.1}],
    volume_surge_days:[{code:'600003',name:'连放',surge_days:4}],
    day_streaks:[{code:'600004',name:'连涨',streak:'rise',streak_days:6}],gaps:[]}
  const byId=Object.fromEntries(tables('monitor',{'intraday-monitor':mon}).map(s=>[s.id,s]))
  assert.deepEqual(Object.keys(byId),['extremes','surge','volumeDays','streaks'])
  assert.equal(byId.extremes.rows.length,1)
  assert.ok(byId.surge.columns.some(c=>c.key==='volume_ratio'))
  // Share counts must never be presented as yuan amounts.
  assert.ok(!byId.surge.columns.some(c=>c.format==='money'))
  const flow={sectors:[],stocks:[],consecutive_inflow:[{code:'000001',days:5,net_inflow:1e8}],
    stage_overview:[{code:'000001',net_rate_3:2.5}],net_inflow_rank:[{code:'000001',net_inflow:2e8}],gaps:[]}
  const cap=Object.fromEntries(tables('capital',{'capital-flow':flow}).map(s=>[s.id,s]))
  for(const id of ['consecutive','stage','netInflowRank'])assert.equal(cap[id].rows.length,1)
  assert.ok(cap.netInflowRank.columns.some(c=>c.key==='net_inflow'&&c.format==='money'))
})

test('sector auction hides the all-empty members column and never fakes member counts', () => {
  const auction={sectors:[{code:'880424',name:'旅游',auction_change:1.01,up:12,down:14,members:null},
    {code:'880472',name:'银行',auction_change:-0.4,up:3,down:5,members:null}],gaps:[]}
  const byId=Object.fromEntries(tables('sector',{'auction-review':auction,'capital-flow':{sectors:[],stocks:[],gaps:[]}}).map(s=>[s.id,s]))
  // members 全空时整列隐藏，不能用涨/跌家数相加冒充成分数。
  assert.ok(!byId.auctions.columns.some(c=>c.key==='members'))
  assert.ok(byId.auctions.columns.some(c=>c.key==='up'))
  assert.ok(byId.auctions.columns.some(c=>c.key==='down'))
  assert.ok(byId.auctions.missingColumns.length>0)
})

test('sector overview splits 竞价 into 领涨 and 领跌 boards with signed fallers', () => {
  const auction={sectors:[{code:'880424',name:'旅游',auction_change:1.01},
    {code:'880472',name:'银行',auction_change:-0.4},{code:'880473',name:'地产',auction_change:-0.8}],gaps:[]}
  const f={sectors:[],stocks:[],gaps:[]}
  const hs=highlights('sector',{'auction-review':auction,'capital-flow':f})
  const byTitle=Object.fromEntries(hs.map(h=>[h.title,h]))
  assert.ok(byTitle['竞价领涨前三'])
  assert.ok(byTitle['竞价领跌前三'])
  assert.equal(byTitle['竞价领涨前三'].rows[0].name,'旅游')
  // 领跌升序取最负，且保留负号供红涨绿跌着色。
  assert.equal(byTitle['竞价领跌前三'].rows[0].name,'地产')
  assert.ok(byTitle['竞价领跌前三'].rows[0].value<0)
})

test('sector auction keeps members column when even one row reports it', () => {
  const auction={sectors:[{code:'880424',name:'旅游',auction_change:1.01,up:12,down:14,members:30},
    {code:'880472',name:'银行',auction_change:-0.4,up:3,down:5,members:null}],gaps:[]}
  const byId=Object.fromEntries(tables('sector',{'auction-review':auction,'capital-flow':{sectors:[],stocks:[],gaps:[]}}).map(s=>[s.id,s]))
  assert.ok(byId.auctions.columns.some(c=>c.key==='members'))
  assert.equal(byId.auctions.missingColumns.length,0)
})

test('unavailable monitor sources surface as section gaps instead of fake empty success', () => {
  const mon={new_extremes:[],turnover_surge:[],volume_surge_days:[],day_streaks:[],
    gaps:['monitor_new_high：缺少 2026-12-12 的可核验数据','monitor_new_low：缺少 2026-12-12 的可核验数据']}
  const byId=Object.fromEntries(tables('monitor',{'intraday-monitor':mon}).map(s=>[s.id,s]))
  assert.equal(byId.extremes.unavailable,true)
  assert.equal(byId.surge.unavailable,false)
})

const day='2026-12-11',at='2026-12-11 15:35:08'
const factsByLabel=facts=>Object.fromEntries(facts.metrics.map(m=>[m.label,m.value]))

test('member drilldown is keyed by snapshot date, provider board code and classification',()=>{
  const query={day,kind:'industry',code:'BK1326'}
  const row={...query,name:'半导体设备',window_days:10}
  assert.deepEqual(sectorFacts('flow',row,day,at).memberQuery,query)
  assert.equal(sectorFacts('auction',row,day,at).memberQuery,null)
  const auctionQuery={day,kind:'auction',code:'880424'}
  assert.deepEqual(sectorFacts('auction',{name:'旅游',code:'880424'},day,at).memberQuery,auctionQuery)
  assert.equal(sectorFacts('flow',{...row,code:'880424'},day,at).memberQuery,null)
  const packet={...query,status:'ready',items:[{code:'000001',name:'平安银行'}]}
  for(const mismatch of [{day:'2026-12-10'},{kind:'concept'},{code:'BK1137'}]){
    assert.equal(checkedSectorMembers(query,{...packet,...mismatch}).items.length,0)
    assert.equal(checkedSectorMembers(query,{...packet,...mismatch}).status,'error')
  }
  assert.deepEqual(checkedSectorMembers(query,packet).items,packet.items)
  const scope={...packet,status:'partial',label:'同名行业 · 当日股池',reason:'仅有股池样本'}
  assert.equal(checkedSectorMembers(query,scope).label,scope.label)
  assert.equal(checkedSectorMembers(query,scope).reason,scope.reason)
  const missing=checkedSectorMembers(query,{...packet,status:'missing'})
  assert.deepEqual(missing,{status:'missing',reason:'该日未留存同口径成分',items:[]})
  const malformed=checkedSectorMembers(query,{...packet,items:[...packet.items,...packet.items,{code:'BK0001'}]})
  assert.equal(malformed.status,'partial')
  assert.deepEqual(malformed.items,packet.items)
})

test('both sector pages sort and display the same selected-window values in lists and dialogs', () => {
  const sample=(kind,code,three,five)=>({name:code,code,kind,window_days:3,net_inflow:three,
    change_pct:1,flow_windows:{5:{net_inflow:five,change_pct:-0.5}}})
  const sectors=['industry','concept'].flatMap(k=>[sample(k,'A',30,0),sample(k,'B',20,50)])
  const feed={day,sectors,stocks:[]}, feeds={'capital-flow':feed}
  for(const page of ['sector','capital']){
    for(const kind of ['industry','concept']){
      const table=days=>tables(page,feeds,days).find(t=>t.id===kind)
      assert.equal(table(3).rows[0].net_inflow,30)
      const five=table(5)
      assert.ok(five.hasWindowData)
      assert.deepEqual(five.columns.map(c=>c.label),['板块','近5日净流入','近5日涨跌幅'])
      const ordered=[...five.rows].sort(compareColumn(five.columns[1],true))
      assert.deepEqual(ordered.map(r=>r.code),['B','A'])
      assert.deepEqual(factsByLabel(sectorFacts('flow',ordered[0],day,at,feed)),{'净流入':'50元','区间涨跌幅':'-0.50%'})
      assert.match(sectorFacts('flow',ordered[0],day,at,feed).context,/近5日$/)
      assert.equal(table(10).hasWindowData,false)
      assert.ok(table(10).rows.every(r=>r.net_inflow===null && r.change_pct===null))
    }
    const first=highlights(page,feeds).find(b=>b.title.includes('行业净流入')).rows[0]
    assert.deepEqual([first.name,first.value],['A',30])
  }
})

test('fund rankings open the original three-day flow data and keep currency separate from percent', () => {
  const source={code:'BK1326',name:'半导体设备',kind:'industry',window_days:3,net_inflow:3711315504,change_pct:-2.26}
  const observed='2026-12-11T10:17:21+08:00'
  const flow={day,sectors:[source],stocks:[],updated_at:at,source_window:{kind:'eod',at},
    source_availability:{flow_csrc_industry:{source_at:observed}}}
  for (const page of ['capital','sector']) {
    const board=highlights(page,{'capital-flow':flow}).find(b=>b.title.includes('行业净流入'))
    const [r]=board.rows
    assert.equal(r.sector,source)
    const facts=sectorFacts(r.sectorKind,r.sector,day,at,flow)
    assert.equal(facts.context,'行业资金 · 近3日')
    assert.deepEqual(factsByLabel(facts),{'净流入':'37.11亿','区间涨跌幅':'-2.26%'})
    assert.deepEqual([facts.day,facts.at,facts.archiveAt],[day,observed,at])
  }
  const unknown=sectorFacts('flow',{name:'行业',net_inflow:0},day,null)
  assert.match(unknown.context,/统计区间待核/)
  assert.deepEqual(factsByLabel(unknown),{'净流入':'0元','区间涨跌幅':'—'})
})

test('sector timestamps keep distinct sources, archived clocks and provider precision', () => {
  const row={kind:'concept',name:'概念',code:'BK1137'}
  const feed={source_window:{kind:'eod',at},source_availability:{flow_csrc_industry:{source_at:at}}}
  assert.equal(sectorFacts('flow',row,day,at,feed).at,null)
  const minute=day+'T10:18+08:00'
  feed.source_availability.flow_sector_map={source_at_by_code:{BK1137:minute}}
  const facts=sectorFacts('flow',row,day,at,feed)
  assert.equal(sectorTimeText(facts.at),day+' 10:18')
  assert.equal(facts.archiveAt,at)
  assert.equal(sectorFacts('flow',{...row,code:'BK9999'},day,at,feed).at,null)
})

test('a mood-sector ranking retains its verified limit-up count and never emits a change percentage', () => {
  const up=Array.from({length:4},(_,i)=>({sector:'电力',name:'样本'+i}))
  const [r]=highlights('mood',{'mood-snapshot':{limit_up:up}})[0].rows
  assert.equal(r.sectorKind,'mood')
  assert.deepEqual(factsByLabel(sectorFacts(r.sectorKind,r.sector,day,at)),{'涨停家数':'4 家'})
})

test('auction winners exclude flat and falling boards and distinguish missing from zero', () => {
  const sectors=[{name:'平盘',auction_change:0},{name:'下跌',auction_change:-1},
    {name:'未采',auction_change:null},{code:'880424',name:'旅游',auction_change:1.014,up:12,down:0,members:null}]
  const [rises,falls]=highlights('sector',{'auction-review':{sectors}})
  assert.deepEqual(rises.rows.map(r=>r.name),['旅游'])
  assert.deepEqual(falls.rows.map(r=>r.name),['下跌'])
  const [r]=rises.rows
  assert.equal(r.sectorKind,'auction')
  assert.deepEqual(factsByLabel(sectorFacts(r.sectorKind,r.sector,day,at)),
    {'竞价涨幅':'+1.01%','上涨家数':'12 家','下跌家数':'0 家','成分总数':'—'})
  assert.ok(!highlights('auction',{'auction-review':{sectors:sectors.slice(0,3)}})[0].rows.length)
})

test('live quote details use the equal-weight change and coverage of that industry', () => {
  const row={name:'食品',change:-0.25,count:4,up:1,down:2}
  assert.deepEqual(factsByLabel(sectorFacts('quote',row,day,at)),
    {'样本均涨幅':'-0.25%','上涨家数':'1 家','下跌家数':'2 家','有效样本':'4 家'})
})

test('after-open boards stay out of the 09:26 set and retain 7/8 digit board codes',()=>{
  const day='2026-12-10',early=day+'T09:26:00+08:00',received_at=day+'T09:30:25+08:00'
  const late_sectors=['4670889','89343809'].map(code=>({day,code,late:true,name:'示例',received_at}))
  const parts=tables('sector',{'auction-review':{day,sectors:[{code:'880424'}],late_sectors}})
  assert.equal(parts.find(r=>r.id==='auctions').rows.length,1)
  const more=parts.find(r=>r.id==='lateBoards')
  assert.equal(more.rows.length,2)
  for(const row of more.rows) {
    const detail=sectorFacts('auction',row,day,early)
    assert.equal(detail.at,received_at)
    assert.equal(detail.memberQuery.code,row.code)
  }
})

test('radar presents the real later receipt without implying historical availability',()=>{
  const day='2026-12-11',stamp='2026-12-13T08:36:42.000+00:00'
  const data={day,radar:{kind:'liangmai_native',late:true,business_day:day,last_received_at:stamp,
    receipts:{monitor_new_high:{rows:269,received_at:stamp}}}}
  assert.deepEqual(radarReceipt(data),{date:day,late:true,received:'2026-12-13 16:36:42',
    count:1,details:[{api:'monitor_new_high',at:'2026-12-13 16:36:42',rows:269}]})
  assert.equal(radarReceipt({...data,day:'2026-12-14'}),null)
  assert.equal(radarReceipt({...data,radar:{...data.radar,kind:'derived'}}),null)
})

test('radar keeps both directions for dual-listed extremes and separates volume change from volume multiples',()=>{
  const feeds={'intraday-monitor':{new_extremes:[{code:'920113',extreme:'high'},{code:'920113',extreme:'low'}],
    day_streaks:[{streak:'rise'},{streak:'fall'}],turnover_surge:[{code:'603778',volume_ratio:24.126,volume_change_pct:2312.64}]}}
  const [extremes,surge,,streaks]=tables('monitor',feeds)
  assert.deepEqual(extremes.rows.map(r=>r.direction),['新高','新低'])
  assert.deepEqual(streaks.rows.map(r=>r.direction),['连涨','连跌'])
  assert.equal(surge.label,'成交量异动')
  const formats=Object.fromEntries(surge.columns.map(c=>[c.key,c.format]))
  assert.equal(display(surge.rows[0].volume_ratio,formats.volume_ratio),'24.13×')
  assert.equal(display(surge.rows[0].volume_change_pct,formats.volume_change_pct),'+2312.64%')
  assert.equal(highlights('monitor',feeds)[0].rows[0].format,'multiple')
})
