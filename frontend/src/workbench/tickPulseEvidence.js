import axios from 'axios'

// One local read per decision round, shared by every visible candidate.
const rounds = new Map()

export function loadTickPulse(asof) {
  if (rounds.has(asof)) return rounds.get(asof)
  const request = axios.get('/api/workbench/tick-pulse', {params:{day:asof.slice(0,10),asof}, timeout:4000})
    .then(({data}) => new Map((data.items || []).map(item => [item.code,item])))
    .catch(error => { rounds.delete(asof); throw error })
  rounds.set(asof,request)
  if (rounds.size > 20) rounds.delete(rounds.keys().next().value)
  return request
}

export function formatTickPulse(row) {
  if (!row) return {degraded:true,label:'大单未采', detail:'本轮读取前没有该股的逐笔大单证据'}
  const timestamp = value => value ? new Intl.DateTimeFormat('zh-CN', {
    timeZone:'Asia/Shanghai',hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false,
  }).format(new Date(value)) : ''
  const clock = [row.source_at && '逐笔 '+timestamp(row.source_at),'收件 '+timestamp(row.observed_at)].filter(Boolean).join(' · ')
  if (row.status !== 'verified' || row.net == null) {
    return {degraded:true,label:row.status === 'stale' ? '大单滞后' : '大单未核实', detail:[row.reason,clock].filter(Boolean).join(' · ')}
  }
  const amount = x => (Number(x)/10000).toLocaleString('zh-CN',{maximumFractionDigits:1})+'万'
  return {label:'大单净额 '+(row.net>0?'+':'')+amount(row.net),detail:'近3分钟 · 单笔≥100万元 · 买 '+amount(row.big_buy)+' / 卖 '+amount(row.big_sell)+' · '+clock}
}
