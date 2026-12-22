import {sourceStamp} from './marketFreshness.js'

export const outcomeLabels = {
  bought: '已买入', pending: '观察中', blocked: '受阻', data_gap: '数据不足',
  setup: '形态未达', other: '未入场', unknown: '待核验',
}

const decisionLabels = {
  waiting: '等待条件', rejected: '承接未通过', expired: '窗口已结束', processed: '已有执行记录',
  blocked: '退出受阻', risk: '风控暂停', filtered: '未触发', bought: '已买入', sold: '已卖出',
  confirmed: '承接通过（研究）', simulated: '历史参考价已核验', missed: '错过确认', not_entered: '未入场',
}

// 旧审计在首根五分钟线形成之前也记 expired。只纠正展示，保留原始记录和真正的终态。
function beforeFirstBar(d) {
  if (d?.state !== 'expired' || d.terminal_at || d.window_closed ||
      d.reason !== '等待首根完整5分钟线') return false
  const at = sourceStamp(d.decision_outcome?.as_of || d.asof)?.clock
  return at >= '09:30:00' && at < '09:35:00'
}

export function decisionLabel(decision) {
  const outcome = decision.decision_outcome
  if (outcome?.kind === 'bought') return '已模拟买入'
  if (decision.state === 'risk' && decision.signal_issue === 'disclosure_risk') return '公告拦截'
  if (beforeFirstBar(decision)) return '等待首根5分钟线'
  if (outcome?.kind === 'unknown') return '待核验'
  if (outcome?.kind === 'blocked') return '条件拦截'
  if (outcome?.closed && ['data_gap','setup'].includes(outcome.kind)) return outcomeLabels[outcome.kind]
  if (decision.state === 'waiting' && (decision.window_closed || outcome?.closed)) {
    return outcome?.kind && outcome.kind !== 'pending' ? outcomeLabels[outcome.kind] : '窗口已结束'
  }
  return decisionLabels[decision.state] || decision.state || '待核验'
}

// Execution labels come from the cash account. Research events cannot imply a purchase.
export function executionStatus(signal, primary, account, day) {
  if (signal.strategy !== primary) return {state:'comparison',label:'仅研究对照',reason:'这条为研究对照信号，不参与模拟账户资金分配',scope:'对照研究'}
  if (!account?.ready) return {state:'unknown',label:'账户待核验',reason:'账户记录暂不可读，不能确定是否买入',scope:'账户执行'}
  const order=(account.orders||[]).find(o=>o.side==='buy'&&String(o.signal_id)===String(signal.id)&&o.at.slice(0,10)===day)
  if(order)return {state:'bought',label:'已模拟买入',reason:`${order.at.slice(11,19)} · ${order.price.toFixed(2)}元 × ${order.shares}股`,scope:'账户执行'}
  if (day < account.started_at.slice(0,10)) return {state:'archive',label:'启用前信号',reason:'发生于模拟账户启用前，保留研究记录，不补记成交',scope:'历史研究'}
  const record=(account.days||[]).find(d=>d.day===day)
  const savedGate=account.gates?.[String(signal.id)]
  const gate=!savedGate?.at || savedGate.at.slice(0,10)===day ? savedGate : null
  if(gate?.state==='rejected'&&signal.strategy!=='morning_dynamic_v2')return {state:'rejected',label:'承接未通过',reason:gate.reason,scope:'账户执行',bar:gate.bar}
  const d=record?.decisions?.find(d=>d.signal_id!=null?String(d.signal_id)===String(signal.id):d.code===signal.code)
  const outcome=d?.decision_outcome || signal.decision_outcome
  if (outcome || d) {
    const state=d?.state || outcome.recorded_state || 'unknown'
    if (state==='bought' || outcome?.kind==='bought') return {state:'unknown',label:'成交待核',reason:'未核对到同日模拟买单',scope:'账户执行'}
    const raw={...d,state,decision_outcome:outcome,asof:record?.asof}
    if (beforeFirstBar(raw)) return {state:'waiting',label:decisionLabel(raw),reason:d.reason,
      scope:'账户执行',windowClosed:false,asOf:outcome?.as_of || record?.asof}
    const closed=outcome?.closed || d?.window_closed
    const label=decisionLabel({...raw, window_closed:closed})
    return {
      state: closed && state==='waiting' ? 'expired' : state,
      label, reason:outcome?.reason || d?.reason, scope:'账户执行',
      bar:gate?.bar, setup:gate?.setup_name, windowClosed:closed, asOf:outcome?.as_of,
    }
  }
  return {state:'waiting',label:'等待账户核验',reason:record?.error||record?.note||'已入选，等待账户记录承接与入场条件',scope:'账户执行'}
}
