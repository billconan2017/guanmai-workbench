import test from 'node:test'
import assert from 'node:assert/strict'
import {executionStatus,decisionLabel} from './executionStatus.js'
test('only a recorded disclosure veto gets the warning label',()=>{
 const blocked={state:'risk',decision_outcome:{kind:'blocked'}}
 assert.equal(decisionLabel(blocked),'条件拦截')
 assert.equal(decisionLabel({...blocked,signal_issue:'disclosure_risk'}),'公告拦截')
 assert.equal(decisionLabel({...blocked,signal_issue:'disclosure_risk',decision_outcome:{kind:'bought'}}),'已模拟买入')
})
const s={id:123,code:'600715',strategy:'main',state:'confirmed'},day='2026-11-16'
const account={ready:true,started_at:day+'T09:00:00',orders:[],days:[{day,decisions:[{code:'600715',state:'waiting',reason:'等待09:40'}]}]}
test('opening wait is not a terminal expiry; preserve explicit closures and later records',()=>{
  const d={code:s.code,state:'expired',reason:'等待首根完整5分钟线',decision_outcome:{kind:'other',closed:true,as_of:day+'T09:30:15+08:00'}}
  const r=executionStatus(s,'main',{...account,days:[{day,decisions:[d]}]},day)
  assert.deepEqual([r.state,r.label,r.windowClosed],['waiting','等待首根5分钟线',false])
  assert.equal(decisionLabel(d),r.label)
  for(const patch of [{terminal_at:day+'T09:32:00'}, {window_closed:true},
    {reason:'早盘入场窗口结束'}, {decision_outcome:{as_of:day+'T09:35:00+08:00'}}, {decision_outcome:null}])
    assert.equal(decisionLabel({...d,...patch}),'窗口已结束')
})
test('a confirmed comparison never presents itself as a cash-account buy',()=>{const r=executionStatus({...s,strategy:'comparison'},'main',account,day);assert.equal(r.label,'仅研究对照')})
test('research confirmation is not an account purchase',()=>{assert.equal(executionStatus(s,'main',account,day).label,'等待条件');assert.equal(executionStatus(s,'main',null,day).label,'账户待核验')})
test('only a persisted matching buy order presents an account purchase',()=>{const r=executionStatus(s,'main',{...account,orders:[{side:'buy',signal_id:123,at:day+'T09:40:20',price:10,shares:100}]},day);assert.equal(r.label,'已模拟买入');assert.match(r.reason,/100股/)})
test('retain a failed gate instead of a later generic waiting label',()=>{const r=executionStatus(s,'main',{...account,gates:{123:{state:'rejected',reason:'收盘低于开盘',bar:{o:3.65,c:3.55}}}},day);assert.equal(r.state,'rejected');assert.equal(r.bar.c,3.55)})
test('history before account inception cannot claim an account trade',()=>{assert.equal(executionStatus(s,'main',account,'2026-11-13').label,'启用前信号')})
test('a dynamic candidate is not permanently rejected by the earlier opening bar',()=>{const strategy='morning_dynamic_v2';const a={...account,gates:{123:{state:'rejected',reason:'旧开盘失败'}},days:[{day,decisions:[{signal_id:123,state:'waiting',reason:'等待回踩转强'}]}]};const r=executionStatus({...s,strategy},strategy,a,day);assert.equal(r.state,'waiting');assert.equal(r.reason,'等待回踩转强')})

test('closed audit decisions keep their time and do not claim a fill',()=>{
  for(const [kind,label] of [['setup','形态未达'],['data_gap','数据不足'],['blocked','条件拦截']]){
    const decision_outcome={kind,reason:'原始证据',closed:true,as_of:day+'T11:29:02'}
    const r=executionStatus({...s,decision_outcome},'main',account,day)
    assert.equal(r.label,label);assert.equal(r.asOf,decision_outcome.as_of)
    assert.equal(r.reason,'原始证据')
  }
  const signal={...s,decision_outcome:{kind:'bought'}}
  assert.equal(executionStatus(signal,'main',account,day).label,'成交待核')
})

test('every persisted decision state renders a Chinese label',()=>{
  const expected={waiting:'等待条件',confirmed:'承接通过（研究）',simulated:'历史参考价已核验',rejected:'承接未通过',missed:'错过确认',not_entered:'未入场',processed:'已有执行记录',filtered:'未触发'}
  for(const [state,label] of Object.entries(expected)){
    const a={ready:true,started_at:day+'T09:00:00',orders:[],days:[{day,decisions:[{code:'600715',state,reason:'r'}]}]}
    const r=executionStatus(s,'main',a,day)
    assert.equal(r.label,label,state)
    assert.ok(!/^[a-z_]+$/.test(r.label),'raw english state leaked: '+r.label)
  }
})
