import {sourceStamp} from './marketFreshness.js'

// Research triage only. These are the existing screen rules, not order gates.
export function triage(row, phase, mode) {
  const pre=phase==='pre', pct=pre?row.auction_pct:row.pct_chg, amount=pre?row.auction_amount:row.amount
  const missing=[], failed=[]
  if (/ST|退/i.test(row.name||'')) return {tier:'excluded',reason:'风险名称标记'}
  if (pct!=null && (pct<0 || pct>7)) return {tier:'excluded',reason:pct<0?'当下弱于昨收':'涨幅偏高，暂不追涨'}
  if (!pre && row.in_pool) return {tier:'excluded',reason:'涨停状态，先核验能否成交'}
  const scoreFloor=mode==='trend'?75:65
  if (!Number.isFinite(row.score)) missing.push('缺规则分')
  else if (row.score<scoreFloor) failed.push('规则分不足 '+scoreFloor)
  if (!pre && !['fresh','history'].includes(row.freshness?.state)) missing.push('报价时效待核')
  if (!Number.isFinite(pct)) missing.push('缺涨幅')
  if (!Number.isFinite(amount)) missing.push('缺成交额')
  else if (amount<(pre?1e7:1e8)) failed.push(pre?'抢筹额不足 1000 万':'成交额不足 1 亿')
  if (mode==='short' && !pre) {
    if (!Number.isFinite(row.volume_ratio)) missing.push('缺量比')
    else if (row.volume_ratio<1.2) failed.push('量比不足 1.2')
  }
  if (pre && !(row.in_pool||row.strong||row.tags?.includes('前日龙虎榜'))) failed.push('缺前日热点依据')
  const reasons=[...missing,...failed]
  return {tier:reasons.length?'pending':'focus',missing,failed,reason:reasons.join('；')||'筛选条件已达标'}
}

function trackingSource(row,ctx) {
  if (ctx.pre && row.in_pool) return '前日涨停'
  if (row.strong) return ctx.pre?'前日强势':'强势池'
  if (row.tags?.includes('前日龙虎榜')) return '前日龙虎榜'
  if (ctx.saved?.has(row.code)) return '我的观察'
  if (!ctx.pre && ctx.tracked?.has(row.code)) return '策略跟踪'
  return ''
}

// Keep all rows accessible. Only a verified closing quote can be used for
// after-hours ranking. Its original freshness is retained on the returned row.
export function screenGroups(rows,{phase,day,closed=false,decisions=[],saved,signalCodes=[]}) {
  const pre=phase==='pre', terminal=new Set(), tracked=new Set()
  if(!pre) {
    for (const d of decisions || []) {
      if (d.window_closed || d.terminal_at || ['expired','rejected','processed','missed','not_entered','filled','blocked'].includes(d.state)) terminal.add(d.code)
      else if (['waiting','confirmed','watching'].includes(d.state)) tracked.add(d.code)
    }
    for (const code of signalCodes) tracked.add(code)
  }
  const ctx={saved,tracked,pre}
  const groups={all:[],focus:[],qualified:[],pending:[],incomplete:[],excluded:[]}
  for (const row of rows) {
    const at=pre?null:sourceStamp(row.source_at)
    const sameDay=Boolean(at && at.date===day)
    const settled=closed && sameDay && at.clock>='15:00:00' && row.freshness?.state==='off_session'
    const decision=triage(settled?{...row,freshness:{state:'history'}}:row,phase,'short')
    const evidence=trackingSource(row,ctx)
    const resolved=!pre && terminal.has(row.code)
    let tier=decision.tier
    if (resolved) {
      tier='excluded'
      decision.reason='当日策略跟踪已结束'
    } else if (tier!=='excluded') {
      if (!pre && (!sameDay || !(row.price>0))) {
        decision.missing.unshift(!sameDay?'非当日有效报价':'无有效价格')
        decision.reason=decision.missing.join('；')
      }
      if (decision.missing.length) tier='incomplete'
      else if (tier==='pending' && !(evidence && decision.failed.length===1)) {
        tier='excluded'
        if(decision.failed.length===1) decision.reason+=' · 无跟踪依据'
      }
    }
    const item={...row,decision:{...decision,tier,evidence,settled}}
    groups.all.push(item)
    groups[tier].push(item)
  }
  // The top five are a display shortlist. Keep every other pass visible.
  const leaders=diversify(groups.focus,5,2)
  const chosen=new Set(leaders)
  for(const item of groups.focus) if(!chosen.has(item)) {
    item.decision.tier='qualified'
    groups.qualified.push(item)
  }
  groups.focus=leaders
  return groups
}

export function diversify(rows, limit=5, perIndustry=2) {
  const counts=new Map(),out=[]
  for(const r of rows){
    // Unknown industry cannot be treated as independent verified sectors.
    const industry=r.industry||'未归类'
    if((counts.get(industry)||0)>=perIndustry)continue
    out.push(r);counts.set(industry,(counts.get(industry)||0)+1)
    if(out.length>=limit)break
  }
  return out
}

export function preparationFocus(rows) {
  return diversify(rows.filter(r=>r.overlap>=2 && r.amount>=1e8 && r.price>0 && !/ST|退/i.test(r.name||'')),8,2)
}
