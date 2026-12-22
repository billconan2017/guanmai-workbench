<template>
 <div class="account-space simulation-page page-frame">
  <div class="page-fixed">
   <template v-if="tab!=='shadow'">
   <div class="account-heading">
    <div><h2>{{readOnly?'模拟账户复盘':'模拟账户'}} <span v-if="allocation.label" class="quiet-tag">{{allocation.label}}</span>
     <span v-if="period.start" class="quiet-tag" :title="'本账户自 '+period.start+' 起，之前的账户期不并入当前权益'">自 {{period.start}} 起</span>
     <HelpTip>每次扣除费用后按整手模拟买入，单仓清空后才会再次入场。当天买入的股份当日不能卖出。</HelpTip></h2></div>
    <div class="account-controls">
     <span v-if="readOnly" class="quiet-tag">历史记录只读</span>
     <span v-else :class="['account-health',{late:isLate}]">{{period.previous?'等待首个交易日':todayRow?.status==='非交易日'?'休市':isLate?'执行更新待检查':executionWindow?'自动执行已连接':'非执行时段'}}</span>
     <button class="wb-button" :disabled="loading" @click="refreshAccount">刷新</button>
    </div>
   </div>
   <div v-if="!readOnly && data?.ready" class="account-stats primary-account-kpis">
    <article><label>总资产 · 元</label><strong>{{money(data.equity)}}</strong><small :class="tone(data.return_pct)">{{pct(data.return_pct)}} · 累计收益</small></article>
    <article><label>可用现金 · 元</label><strong>{{money(data.cash)}}</strong><small>持仓市值 {{money(data.market_value)}}</small></article>
    <article><label>已实现盈亏 · 元</label><strong :class="tone(data.realized_pnl)">{{signed(data.realized_pnl)}}</strong><small>{{data.closed?data.closed+' 笔平仓 · 胜率 '+pctPoint(data.win_rate):'暂无已平仓交易'}}</small></article>
    <article><label>持仓占用</label><strong>{{data.positions.length}} <small>/ {{data.rules.max_positions}} 只</small></strong><small>今日买入 {{todayRow?.buys||0}} · 卖出 {{todayRow?.sells||0}}</small></article>
   </div>
   <div v-else-if="readOnly" class="account-stats">
    <article><label>日末权益</label><strong>{{money(todayRow?.equity)}}</strong></article>
    <article><label>可用现金</label><strong>{{money(todayRow?.cash)}}</strong></article>
    <article><label>当日盈亏</label><strong :class="tone(todayRow?.daily_pnl)">{{signed(todayRow?.daily_pnl)}}</strong></article>
    <article><label>持仓数</label><strong>{{todayRow?.positions??'—'}}</strong></article>
   </div>
   </template>
   <nav class="wb-tabs research-tabs account-tabs" aria-label="模拟账户视图">
    <button v-for="pane in panes" :key="pane.key" :class="{active:tab===pane.key}" :aria-pressed="tab===pane.key" @click="tab=pane.key">{{pane.name}}</button>
   </nav>
  </div>
  <div class="page-scroll account-tab-body">
   <ShadowPanel v-if="tab==='shadow'" :day="day" :read-only="readOnly" @stock="emit('stock',$event)"/>
   <EmptyState v-else-if="!data?.ready" title="账户数据待读取"/>
   <EmptyState v-else-if="readOnly && period.start && day < period.start" title="该日尚未启用本期模拟账户" :detail="period.start+' 起记录'"/>
   <EmptyState v-else-if="period.previous && ['attribution','process','trades','decisions'].includes(tab)"
      title="本期账户等待首个交易日" :detail="period.start+' 启用 · 按实际交易日记录'"/>
   <TradeAttribution v-else-if="tab==='attribution'" :day="today" :snapshot="todayRow?.asof" @stock="inspectFill" @date="emit('date',$event)"/>
   <template v-else>
    <template v-if="tab==='holdings'">
     <ArchiveAccount v-if="readOnly" :account="data" :day="day" marks-only @stock="emit('stock',$event)"/>
     <section v-else-if="!data.positions.length" class="flat-state">
      <div class="flat-icon" aria-hidden="true"><svg viewBox="0 0 36 36" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="6" y="7" width="24" height="22" rx="4"/><path d="M11 22l5-6 4 3 5-7m-4 0h4v4"/></svg></div>
      <div><b>当前空仓</b><small>{{period.start}} 启用 · 每日最多开仓一次</small></div>
      <button class="wb-button" @click="tab='shadow'">查看多策略择一 ↗</button>
     </section>
     <section v-else class="wb-panel"><div class="wb-panel-title"><h3>当前持仓</h3><span>{{data.positions.length}}只</span></div><div class="wb-table-scroll"><table class="wb-table"><thead><tr><th>标的 / 买入日</th><th>数量</th><th>成本 / 现价</th><th>浮动盈亏</th><th>可卖状态</th><th>报价时间 / 核对状态</th></tr></thead><tbody><tr v-for="p in positionPager.rows" :key="p.id"><td><button class="wb-text-button" @click="stock(p)">{{p.name}} {{p.code}} ↗</button><small>{{p.buy_day}}</small></td><td>{{p.shares}}</td><td>{{money(p.cost/p.shares)}} / {{money(p.mark)}}</td><td :class="tone(p.mark*p.shares-p.cost)">{{signed(p.mark*p.shares-p.cost)}}<HelpTip>已扣买入费用，尚未扣除未来卖出费用。实际平仓后计入已实现盈亏。</HelpTip></td><td>{{p.sellable_shares!=null ? '可卖 '+p.sellable_shares+' 股' : p.buy_day===today?'T+1锁定':'可进入退出判断'}}<small v-if="p.sellable_shares!=null && p.shares>p.sellable_shares">当日锁定 {{p.shares-p.sellable_shares}} 股</small></td><td><time>{{marketFeed?.stampQuote(p.mark_at) || p.mark_at?.replace('T',' ').slice(0,19)||'暂无报价'}}</time><small v-if="p.session_mark">{{p.session_mark.day}} {{p.session_mark.session==='11:30'?'午间':'收盘'}} · {{p.session_mark.reason||'末根K线已核对'}}</small></td></tr></tbody></table></div><PagerBar :pager="positionPager"/></section>
     <SessionHistory v-if="!period.previous && todayRow" kind="account" :day="today"/>
    </template>
    <SessionTrades v-else-if="tab==='trades'" :orders="data.orders" :day="today" @stock="emit('stock',$event)"/>
    <DailyReview v-else-if="tab==='process'" process :day="today" @stock="emit('stock',$event)"/>
    <template v-else-if="tab==='decisions'">
     <section class="wb-panel account-live-decisions">
      <DecisionRounds :stats="todayHealth"/><div class="wb-panel-title"><h3>{{readOnly?'当日决策':'今日决策'}}</h3><span>{{today}} · {{todayRow?.decisions?.length||0}}条</span></div>
      <DisclosureNotice v-if="today===day" annotate :rows="todayRow?.decisions" @stock="$emit('stock',{code:$event,day:today})"/>
      <DecisionFilters v-model="outcome" :rows="todayRow?.decisions || []"/>
      <div class="decision-compact-row" v-for="d in todayDecisionPager.rows" :key="d.signal_id||d.code"><button class="wb-text-button" @click="$emit('stock',{code:d.code,day:today})">{{d.name}} <small>{{d.code}}</small><small v-if="today===day && disclosure?.byCode.has(d.code)" class="wb-amber" :title="disclosure.byCode.get(d.code).title">公告风险</small></button><b :data-result="d.decision_outcome?.kind">{{decisionLabel(d)}}<small v-if="d.decision_outcome?.as_of"> {{ d.decision_outcome.as_of.slice(11,19) }}</small></b><div><span class="account-ellipsis" :title="d.decision_outcome?.reason || d.reason">{{shortReason(d.decision_outcome?.reason || d.reason)}}</span><DecisionMinuteEvidence :decision="d"/></div><HelpTip v-if="d.reason">{{d.decision_outcome?.reason || d.reason}}</HelpTip></div><PagerBar :pager="todayDecisionPager"/><EmptyState v-if="!todayDecisionPager.total" compact :title="outcome?'该组已无记录':'当日暂无决策'" :detail="todayRow?.error||todayRow?.note"/></section>
     <MarketQuality v-if="data.market_quality" :day="data.quality_day" :rows="data.market_quality"/>
     <div v-if="todayRow?.market?.data_issue" class="account-data-note">{{shortReason(todayRow.market.reason)}}<HelpTip v-if="todayRow.market.reason">{{todayRow.market.reason}}</HelpTip></div>
    </template>
    <template v-else>
     <nav class="wb-tabs research-tabs" aria-label="流水与结算视图"><button v-for="t in tabs" :key="t.key" :class="{active:ledgerTab===t.key}" @click="ledgerTab=t.key">{{t.name}}</button></nav>
     <section v-if="ledgerTab==='orders'" class="wb-panel">
      <div class="wb-panel-title"><h3>按标的汇总</h3><span>账户启用至 {{today}} · 已实现盈亏含费用</span></div>
      <div class="wb-table-scroll"><table class="wb-table"><thead><tr><th>标的</th><th>累计买入 / 股</th><th>累计卖出 / 股</th><th>累计已实现 / 元</th><th>剩余 / 股</th><th>最后成交</th></tr></thead><tbody>
       <template v-for="r in orderPager.rows" :key="r.code"><tr :data-trade-symbol="r.code"><td><button class="wb-text-button" :aria-expanded="expandedCode===r.code" @click="expandedCode=expandedCode===r.code?'':r.code">{{r.name}} {{r.code}} {{expandedCode===r.code?'▾':'▸'}}</button></td><td>{{r.bought??'—'}}</td><td>{{r.sold??'—'}}</td><td :class="tone(r.realized)">{{signed(r.realized)}}</td><td>{{r.remaining??'—'}}</td><td>{{r.lastAt}}</td></tr>
        <tr v-if="expandedCode===r.code"><td colspan="6"><PagedList :items="r.fills" v-slot="{rows}"><div v-for="(o,i) in rows" :key="i" class="fill-detail">
         <button class="wb-text-button" @click="$emit('stock',{code:o.code,day:o.at.slice(0,10),order:o})">{{stamp(o.at)}} · {{tradeLabel(o)}} ↗</button>
         <span>{{money(o.price)}} 元 × {{o.shares}} 股 · 费用 {{money(o.fees)}} · 成交后现金 {{money(o.cash_after)}}</span>
         <TradeEvidence v-if="o.side==='buy'" :order="o"/><span v-else>{{o.reason}} · 已实现 {{signed(o.pnl)}} 元</span>
        </div></PagedList></td></tr>
       </template></tbody></table></div>
       <PagerBar :pager="orderPager"/><EmptyState v-if="!orderPager.total" compact title="尚无成交"/>
     </section>
     <section v-else-if="ledgerTab==='daily'" class="wb-panel"><div class="wb-table-scroll"><table class="wb-table"><thead><tr><th>交易日</th><th>资产</th><th>当日盈亏</th><th>累计收益</th><th>买 / 卖 / 持仓</th><th>状态</th></tr></thead><tbody><tr v-for="d in dailyPager.rows" :key="d.day"><td>{{d.day}}</td><td>{{money(d.equity)}}</td><td :class="tone(d.daily_pnl)">{{signed(d.daily_pnl)}}</td><td :class="tone(d.return_pct)">{{pct(d.return_pct)}}</td><td>{{d.buys??'—'}} / {{d.sells??'—'}} / {{d.positions??'—'}}</td><td>{{d.status}}<HelpTip v-if="d.note||d.error">{{d.error||d.note}}</HelpTip></td></tr></tbody></table></div><PagerBar :pager="dailyPager"/><EmptyState v-if="!dailyPager.total" compact title="暂无每日结算"/></section>
     <section v-else-if="ledgerTab==='decisions'" class="wb-panel"><div class="wb-panel-title"><h3>逐股决策</h3><select v-model="decisionDay" aria-label="决策日期"><option value="">当日</option><option v-for="d in settlementDays" :key="d.day">{{d.day}}</option></select></div><p class="wb-footnote">{{decisionRow?.market?.reason||decisionRow?.status}}<span v-if="decisionRow?.market?.breadth_pct!=null"> · 上涨占比 {{decisionRow.market.breadth_pct}}%</span><span v-if="decisionRow?.market?.sample"> · 样本 {{decisionRow.market.sample}} 只<template v-if="decisionRow.market.youzi_sample">（量脉 {{decisionRow.market.liangmai_sample??'—'}} / 柚子补 {{decisionRow.market.youzi_sample}}）</template></span></p><div class="wb-table-scroll"><table class="wb-table"><thead><tr><th>标的</th><th>状态</th><th>执行依据</th></tr></thead><tbody><tr v-for="(d,i) in historyPager.rows" :key="i"><td>{{d.name}} {{d.code}}</td><td>{{decisionLabel(d)}}</td><td><span class="account-ellipsis" :title="d.reason">{{d.reason}}</span><DecisionMinuteEvidence :decision="d"/></td></tr></tbody></table></div><PagerBar :pager="historyPager"/><EmptyState v-if="!historyPager.total" compact title="当日暂无决策记录" :detail="decisionRow?.error||decisionRow?.note"/><details><summary>查看执行时序（{{auditPager.total}}次）</summary><div v-for="a in auditPager.rows" :key="a.asof" class="audit-tick"><b>{{stamp(a.asof)}} · {{a.status}}</b><span>{{a.buys}}买 / {{a.sells}}卖 · 资产 {{money(a.equity)}}</span><PagedList :items="a.decisions||[]" v-slot="{rows}"><p v-for="(x,i) in rows" :key="i">{{x.code}} {{x.name}} · {{x.reason}}</p></PagedList></div><PagerBar :pager="auditPager"/></details></section>
     <template v-if="ledgerTab==='daily'"><section v-if="!readOnly" class="account-overview wb-panel"><div class="account-equity"><div class="wb-panel-title"><h3>账户净值</h3><span>{{data.started_at.slice(0,10)}} 起</span></div><svg v-if="equityRows.length>1" viewBox="0 0 600 100" preserveAspectRatio="none" role="img" aria-label="模拟账户总资产曲线"><line x1="0" y1="90" x2="600" y2="90" stroke="var(--line-soft)"/><polyline :points="points" fill="none" stroke="var(--teal)" stroke-width="2.5" vector-effect="non-scaling-stroke"/></svg><div v-else class="account-chart-empty"><b>¥{{money(data.equity)}}</b><span>当前账户资产 · 日度曲线待积累</span></div><div class="chart-dates"><span>{{equityRows[0]?.day||'起始'}}</span><span>{{equityRows.at(-1)?.day||'今日'}}</span></div></div><div class="account-pulse"><span class="section-kicker">执行状态</span><h3>{{todayRow?.status||'等待调度'}}</h3><p>{{executionReason}}</p><small>最后执行 {{stamp(data.last_tick)}}</small><small v-if="todayRow?.stale_codes?.length" class="wb-amber">{{todayRow.stale_codes.length}}只持仓估值待更新</small><div class="account-rule-strip"><span>{{allocation.budget}}</span><span>{{allocation.capacity}}</span><span v-if="allocation.single">清仓前不加仓</span><span v-else-if="data.rules.management">盘中新标的首仓≤{{Math.round(data.rules.management.tranche_weight*100)}}%</span><span>{{data.rules?.version==='cash-morning-v2'?'09:35—11:30动态入场':'09:40—10:00入场'}}</span></div><HelpTip><template v-if="data.rules.management"><template v-if="data.rules.allocation!=='single-cash-v1'">次日再次入池并通过全部买点条件，盈利持仓可补一次。</template><template v-else>单仓期间不补仓。</template>达到8%止盈且当日上涨至少2%、可卖至少200股时，先卖约一半；到期或触发回撤优先退出。</template><template v-else>达到8%止盈。</template>T+1可卖，止损4%，盈利6%后回撤4%退出。持有2—5日；日亏3%或回撤10%暂停新增。100股整手；佣金万三（最低5元）、过户费十万一、卖出印花税万五，单边滑点0.1%。报价模拟，停牌或跌停等无法退出时保留持仓。</HelpTip></div></section></template>
     <template v-if="ledgerTab==='decisions'"><p v-if="error" class="wb-notice">{{error}}</p><section v-if="healthPager.total" class="wb-panel"><div class="wb-panel-title"><h3>{{data.orders.length?'成交与阻碍统计':'为什么没有成交'}} <HelpTip>按早盘实际执行记录统计。形态触发按股票去重；数据和环境列统计检查轮次，不是错失交易数，也不代表修复后一定能买入或盈利。</HelpTip></h3><span>最近14个记录日</span></div><div class="wb-table-scroll"><table class="wb-table"><thead><tr><th>日期</th><th>检查</th><th>形态触发</th><th>行情不足</th><th>市场偏弱</th><th>买入</th><th>触发后的阻碍</th></tr></thead><tbody><tr v-for="h in healthPager.rows" :key="h.day"><td>{{h.day}}</td><td>{{h.rounds}}轮</td><td>{{h.triggered}} / {{h.candidates}}只</td><td :class="h.market_data_rounds?'wb-amber':''">{{h.market_data_rounds}}轮</td><td>{{h.market_weak_rounds}}轮</td><td>{{h.buys}}笔</td><td>{{h.blockers?.[0]?shortReason(h.blockers[0].reason):'尚无触发后拦截'}}<HelpTip v-if="h.blockers?.length"><p v-for="b in h.blockers" :key="b.reason">{{b.reason}} · {{b.checks}}次检查；最近 {{b.example.name}} {{b.example.at.slice(11,19)}}</p></HelpTip></td></tr></tbody></table></div><PagerBar :pager="healthPager"/></section></template>
    </template>
    <ExecutionLedger :visible="tab==='ledger' && ledgerTab==='signals'" :through="readOnly?day:undefined" @stock="emit('stock',$event)"/>
   </template>
  </div>
 </div>
</template>
<script setup>
import {pctPoint} from './displayText.js'
import ShadowPanel from './ShadowPanel.vue'
import {accountPeriod,allocationCopy} from './accountPeriod.js'
import DisclosureNotice from './DisclosureNotice.vue'
import {useWorkbenchContext, useLiveInterval} from './workbenchContext.js'
import EmptyState from './EmptyState.vue'
import {decisionLabel} from './executionStatus.js'
import DailyReview from './DailyReview.vue'
import TradeAttribution from './TradeAttribution.vue'
import {usePanel} from './studyViews.js'
import DecisionFilters from './DecisionFilters.vue'
import DecisionRounds from './DecisionRounds.vue'
import DecisionMinuteEvidence from './DecisionMinuteEvidence.vue'
import PagerBar from './PagerBar.vue'
import PagedList from './PagedList.vue'
import {usePager} from './pager.js'
import SessionHistory from './SessionHistory.vue'
import ArchiveAccount from './ArchiveAccount.vue'
import {ref,computed,onUnmounted,watch} from 'vue'
import axios from 'axios'
import HelpTip from './HelpTip.vue'
import {tradesBySymbol} from './tradeSummary.js'
import {tradeLabel} from './tradeMarkers.js'
import {shortReason} from './displayText.js'
import TradeEvidence from './TradeEvidence.vue'
import MarketQuality from './MarketQuality.vue'
import SessionTrades from './SessionTrades.vue'
import ExecutionLedger from './ExecutionLedger.vue'
const {readOnly,day,account,refreshAccount,marketFeed,session,disclosure}=useWorkbenchContext()
const emit=defineEmits(['stock','inspect','date'])
const panes=[{key:'holdings',name:'持仓'},{key:'shadow',name:'多策略择一'},{key:'trades',name:'当日成交'},{key:'decisions',name:'今日决策'},{key:'process',name:'执行追踪'},{key:'ledger',name:'流水·结算'},{key:'attribution',name:'交易归因'}]
const tab=usePanel('holdings'),ledgerTab=ref('orders')
const historicAudit=ref(null),error=ref(''),loading=ref(false),decisionDay=ref('');let requestId=0
const data=account
function inspectFill(stock,fill){
 const original=fill && data.value?.orders?.find(o=>o.code===stock.code && o.at===fill.at && o.side===fill.side)
 emit('inspect',stock,original || (fill?{...fill,...stock}:null))
}
const auditData=computed(()=>decisionDay.value && decisionDay.value!==today.value ? historicAudit.value : data.value)
const currentClock=ref(Date.now())
const period=computed(()=>accountPeriod(data.value,day.value,readOnly.value))
const today=computed(()=>period.value.day)
const allocation=computed(()=>allocationCopy(data.value?.rules,readOnly.value))
const tabs=[{key:'orders',name:'买卖流水'},{key:'daily',name:'每日结算'},{key:'decisions',name:'决策记录'},{key:'signals',name:'历史信号审计'}]
const money=v=>v==null?'—':Number(v).toLocaleString('zh-CN',{minimumFractionDigits:2,maximumFractionDigits:2}),pct=v=>v==null?'—':(v>0?'+':'')+Number(v).toFixed(2)+'%',signed=v=>v==null?'—':(v>0?'+':'')+money(v),tone=v=>v>0?'wb-up':v<0?'wb-down':'',stamp=v=>v?new Date(v).toLocaleString('zh-CN',{hour12:false,timeZone:'Asia/Shanghai'}):'等待首轮'
const todayRow=computed(()=>data.value?.days?.find(d=>d.day===today.value)),decisionRow=computed(()=>auditData.value?.days?.find(d=>d.day===(decisionDay.value||today.value))),equityRows=computed(()=>[...(data.value?.days||[])].reverse().filter(d=>d.equity!=null))
const settlementDays=computed(()=>(data.value?.days||[]).filter(d=>!readOnly.value||d.day<=day.value))
const resetOn=[day,readOnly]
const positionPager=usePager(()=>data.value?.positions,10,{resetOn})
const outcome=ref('')
const todayHealth=computed(()=>data.value?.execution_health?.find(row=>row.day===today.value))
const todayDecisionPager=usePager(()=>todayRow.value?.decisions,10,{
  resetOn,
  filter:()=>{
    const group=outcome.value
    return group ? row=>row.decision_outcome?.kind===group : null
  },
})
watch(resetOn,()=>{outcome.value=''})
const historyPager=usePager(()=>decisionRow.value?.decisions,10,{resetOn:[...resetOn,decisionDay]})
const auditPager=usePager(()=>auditData.value?.audit,10,{resetOn:[...resetOn,decisionDay]})
const expandedCode=ref('')
const orderPager=usePager(()=>tradesBySymbol(data.value?.orders,today.value),10,{resetOn})
const dailyPager=usePager(settlementDays,10,{resetOn})
const healthPager=usePager(()=>data.value?.execution_health?.filter(h=>!readOnly.value||h.day<=day.value),10,{resetOn})
const executionReason=computed(()=>todayRow.value?.error||(todayRow.value?.market?.active!==false&&todayRow.value?.market?.allowed===false?todayRow.value.market.reason:null)||(todayRow.value?.decisions?.some(d=>d.window_closed)?'今日入场窗口已结束':todayRow.value?.decisions?.[0]?.reason)||todayRow.value?.note||'等待账户决策')
const executionWindow=computed(()=>{const d=new Date(currentClock.value),hm=new Intl.DateTimeFormat('en-GB',{timeZone:'Asia/Shanghai',hour:'2-digit',minute:'2-digit',hourCycle:'h23'}).format(d);return session.value?.state==='open'&&(('09:00'<=hm&&hm<'11:30')||('13:00'<=hm&&hm<'15:00'))})
const isLate=computed(()=>todayRow.value?.status!=='非交易日'&&((executionWindow.value&&(!data.value?.last_tick||currentClock.value-Date.parse(data.value.last_tick)>180000))||Boolean(todayRow.value?.error)))
const points=computed(()=>{const a=equityRows.value,vals=a.map(d=>d.equity),lo=Math.min(...vals),span=Math.max(1,Math.max(...vals)-lo);return a.map((d,i)=>`${i/Math.max(1,a.length-1)*600},${85-(d.equity-lo)/span*70}`).join(' ')})
function stock(p){emit('stock',{code:p.code,day:today.value})}
async function load(){
 const id=++requestId
 loading.value=true;error.value=''
 try{
   if(!decisionDay.value || decisionDay.value===today.value)return
   const response=await axios.get('/api/workbench/simulation-account',{params:{day:decisionDay.value},timeout:15000})
   if(id===requestId)historicAudit.value=response.data
 }catch{if(id===requestId)error.value='账户读取失败，请刷新重试'}
 finally{if(id===requestId)loading.value=false}
}
watch([day,readOnly],()=>{decisionDay.value='';historicAudit.value=null})
watch(decisionDay,()=>{historicAudit.value=null;load()})
useLiveInterval(()=>{currentClock.value=Date.now()},15000)
onUnmounted(()=>{++requestId})
</script>

<style scoped>
.fill-detail{display:grid;gap:4px;padding:8px 12px;border-bottom:1px solid var(--line-soft);white-space:normal;text-align:left}.fill-detail button{justify-self:start}
.account-live-decisions [data-result="data_gap"]{color:var(--warn)}
.account-live-decisions [data-result] small{font-weight:400;color:var(--text-2);font-variant-numeric:tabular-nums;display:block}
.simulation-page.account-space{display:flex;min-height:0;flex-direction:column;gap:12px}
.simulation-page .page-fixed{min-width:0}
.simulation-page .account-heading{min-height:32px;margin:0 0 8px}
.simulation-page .account-heading h2{font-size:20px;line-height:1.25;margin:0}
.simulation-page .account-stats{margin:0 0 8px;display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:8px}
.simulation-page.account-space .page-fixed .account-stats>article{padding:6px 12px;line-height:1.2;gap:2px;min-height:0}
.simulation-page .account-stats strong{font-size:20px;line-height:1.15;margin:0}
.simulation-page .account-stats small{font-size:12px}
.simulation-page .account-tabs{margin:0;min-height:32px}
.simulation-page.account-space .account-tabs button{padding:4px 8px;min-height:32px;line-height:1.3}
.simulation-page .account-tab-body{min-height:0;min-width:0}
.simulation-page .account-tab-body>.wb-panel{margin:0 0 12px}
.account-ellipsis{max-width:36em;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.account-ellipsis.inline{display:inline-block;max-width:24em}
@media(max-width:600px){.simulation-page .account-stats{grid-template-columns:repeat(2,minmax(0,1fr))}}
.simulation-page .page-fixed .primary-account-kpis>article{padding:14px 16px;border-radius:12px;border:1px solid var(--line);background:var(--surface);box-shadow:var(--card-shadow);display:grid;gap:6px;line-height:1.35}
.simulation-page .page-fixed .primary-account-kpis>article:first-child{background:linear-gradient(120deg,var(--accent-soft),var(--surface));border-color:color-mix(in srgb,var(--accent) 48%,var(--line))}
.simulation-page .page-fixed .primary-account-kpis label,.simulation-page .page-fixed .primary-account-kpis small,.flat-state small{font-size:13px;line-height:1.45;color:var(--text-2)}
.simulation-page .page-fixed .primary-account-kpis strong{font-size:clamp(20px,1.75vw,28px);letter-spacing:-.02em;font-weight:650}
.simulation-page.account-space .page-fixed .account-tabs{gap:6px;flex-wrap:wrap}
.simulation-page.account-space .page-fixed .account-tabs button{min-height:38px;padding:6px 12px}
.flat-state{border-radius:12px;border:1px solid var(--line);background:var(--surface);display:flex;align-items:center;flex-wrap:wrap;gap:14px;padding:22px}
.flat-state b,.flat-state small{display:block}.flat-state b{font-size:16px;margin-bottom:4px}
.flat-state .wb-button{margin-left:auto}.flat-icon{width:44px;height:44px;background:var(--accent-soft);color:var(--accent);border-radius:14px;display:grid;place-items:center}.flat-icon svg{width:34px}
@media(max-width:650px){.simulation-page .page-fixed .primary-account-kpis>article{padding:10px}.flat-state .wb-button{margin-left:0}.simulation-page .account-heading{flex-wrap:wrap;gap:6px}.simulation-page .page-fixed .primary-account-kpis strong{font-size:19px}.simulation-page .page-fixed .primary-account-kpis small{font-size:12px}}
</style>
