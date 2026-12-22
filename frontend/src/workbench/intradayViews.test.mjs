import test from 'node:test'
import assert from 'node:assert/strict'
import {aggregateIndustries,completedDay,hasPanelData,isClosingPanel,olderPartitions,panelWindow} from './intradayViews.js'

const day='2026-12-10', previous='2026-12-09'
const session={today:day,state:'open',display_date:day}
const time=t=>Date.parse(day+'T'+t+':00+08:00')
test('live and closing references follow the exchange calendar and separate release times',()=>{
  assert.equal(panelWindow(day,'live',session,time('09:38')),'intraday')
  assert.equal(panelWindow(day,'review',session,time('09:38')),'archive')
  assert.equal(panelWindow(day,'live',{...session,state:'closed'},time('10:00')),'archive')
  assert.equal(panelWindow(day,'live',session,time('15:01')),'archive')
  // 集合竞价 09:15 起就是当日实盘窗口；开盘前 09:14 仍走归档，绝不显示昨日。
  assert.equal(panelWindow(day,'live',session,time('09:14')),'archive')
  assert.equal(panelWindow(day,'live',session,time('09:15')),'intraday')
  assert.equal(panelWindow(day,'live',session,time('09:29')),'intraday')
  assert.equal(panelWindow(day,'live',session,time('09:30')),'intraday')
  assert.equal(panelWindow(day,'live',session,time('14:59')),'intraday')
  assert.equal(panelWindow(day,'live',session,time('15:00')),'archive')
  // 交易日盘前 completedDay 仍指向前一交易日，开盘后不提前切换到当日。
  assert.equal(completedDay('capital',day,'live',session,previous,time('09:20')),previous)
  assert.equal(completedDay('capital',day,'live',session,previous,time('15:34')),previous)
  assert.equal(completedDay('capital',day,'live',session,previous,time('15:35')),day)
  assert.equal(completedDay('dragon',day,'live',session,previous,time('18:39')),previous)
  assert.equal(completedDay('dragon',day,'live',session,previous,time('18:40')),day)
  // 休市日（state=closed）completedDay 用日历 display_date，不是自然日昨天。
  const holiday={today:'2026-10-01',state:'closed',display_date:'2026-09-30'}
  assert.equal(completedDay('capital','2026-10-01','live',holiday,'2026-09-29',time('10:00')),'2026-09-30')
  assert.equal(panelWindow('2026-10-01','live',holiday,time('10:00')),'archive')
  // 日历未知（fail closed）同样不进入实时窗口。
  assert.equal(panelWindow(day,'live',{today:day,state:'unknown'},time('10:00')),'archive')
  assert.equal(completedDay('capital',day,'live',{today:day,state:'unknown'},previous,time('16:00')),null)
  // 已经解析成最近交易日（display_date 周末回退）的 day，不应再二次回退到更早日期。
  const rolled={today:'2026-12-13',state:'closed',display_date:'2026-12-11'}
  assert.equal(completedDay('dragon','2026-12-11','live',rolled,'2026-12-10',time('10:00')),'2026-12-11')
  assert.equal(completedDay('capital','2026-12-11','live',rolled,'2026-12-10',time('10:00')),'2026-12-11')
})
test('archive fallback validates date and disallows future records or morning data as closing flow',()=>{
  const index={panels:{'capital-flow':[previous,'2026-12-07','2026-12-11',day,'invalid']}}
  assert.deepEqual(olderPartitions(index,'capital-flow',day,previous),[previous,'2026-12-07'])
  const base={day,status:'partial',sectors:[{name:'机械'}],updated_at:day+'T10:05:00+08:00'}
  assert.equal(hasPanelData(base,previous,'capital-flow'),false)
  assert.equal(hasPanelData({...base,status:'missing'},day,'capital-flow'),false)
  assert.equal(isClosingPanel(base,day,'capital-flow'),false)
  assert.equal(isClosingPanel({...base,updated_at:day+'T15:36:00+08:00'},day,'capital-flow'),true)
  assert.equal(isClosingPanel({...base,source_window:{kind:'intraday'},updated_at:day+'T15:36:00+08:00'},day,'capital-flow'),false)
})
test('industry averages use unique snapshot quotes, same exchange day and only named constituents',()=>{
  const row=(code,industry,pct,source_at=day+' 09:35:00',quote_api='market_snapshot_all')=>({code,industry,pct_chg:pct,source_at,quote_api})
  const screen={date:day,phase:'live',rows:[
    row('000001','银行',99,previous+' 14:59:00'),row('000001','银行',2),
    row('600000','银行',-1),row('600000','银行',0,day+'T01:35:30+00:00'),
    row('000555','未归类',10),row('601000','网络',7,day+' 09:35:00','market_quote'),
    row('000002','建材',null),row('000003','设备',-2),
  ]}
  const result=aggregateIndustries(screen,day)
  assert.deepEqual([result.classified,result.total,result.at],[3,4,day+'T09:35:30+08:00'])
  assert.deepEqual(result.rows.map(x=>[x.name,x.change,x.up,x.down]),[['银行',1,1,0],['设备',-2,0,1]])
  assert.equal(aggregateIndustries(screen,previous).rows.length,0)
})

test('a known industry vintage is applied uniformly, with explicit coverage and no forward-looking mapping',()=>{
  const row={industry:'家用电器',pct_chg:3,quote_api:'market_snapshot_all',source_at:day+' 09:35:00'}
  const screen={date:day,phase:'live',rows:[{...row,code:'000001'},{...row,code:'000002'}]}
  const index={as_of:'2026-06-23',available:true,source:'量脉申万一级行业',codes:{'000001':'银行'}}
  const mapped=aggregateIndustries(screen,day,index)
  assert.deepEqual([mapped.rows.map(r=>r.name),mapped.classified,mapped.total,mapped.classificationDate],[['银行'],1,2,'2026-06-23'])
  const future=aggregateIndustries(screen,day,{...index,as_of:'2027-01-01'})
  assert.deepEqual([future.rows.map(r=>r.name),future.classified,future.classificationDate],[['家用电器'],2,null])
})

test('monitor panels validate their own boards, not the capital flow fields',()=>{
  const day='2026-12-08'
  const mon={day,status:'ready',new_extremes:[{code:'600001'}],updated_at:day+'T10:05:00+08:00'}
  assert.equal(hasPanelData(mon,day,'intraday-monitor'),true)
  assert.equal(hasPanelData({...mon,new_extremes:[],turnover_surge:[{code:'600002'}]},day,'intraday-monitor'),true)
  assert.equal(hasPanelData({...mon,new_extremes:[]},day,'intraday-monitor'),false)
  // A capital-shaped payload must not pass as monitor data.
  assert.equal(hasPanelData({day,status:'ready',sectors:[{name:'机械'}]},day,'intraday-monitor'),false)
})
