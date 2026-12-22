<template>
  <div class="system-monitor">
    <section class="monitor-status" aria-label="所选交易日状态">
      <div class="status-part"><i :class="collectionTone"></i><div><span>{{model.historical?'历史复盘':'采集进程'}}</span>
        <strong>{{collectionLabel}}</strong></div><time>{{model.historical?(model.freezeTime||clock(model.asof)):clock(feed?.last_tick)}}</time></div>
      <div class="status-part" :title="rateTip"><i :class="rateTone"></i><div><span>账户行情检查通过率</span><strong>{{rateText}}</strong></div><time>{{clock(model.market.through)}}</time></div>
      <div class="status-part"><i></i><div><span>最近成交</span><strong>{{latestOrder?.name||'无记录'}}</strong></div><time>{{clock(latestOrder?.at)}}</time></div>
      <div class="status-part" :title="staleTip"><i :class="staleTone"></i><div><span>{{model.historical?'收盘估值待核':'数据陈旧'}}</span><strong>{{staleText}}</strong></div><time>{{clock(model.historical?model.asof:feed?.last_tick)}}</time></div>
    </section>

    <div v-if="!readOnly" class="session-receipt" role="status" :class="{attention:receiptPending || receipt?.issues?.length}">
      <b>交易日检查</b>
      <template v-if="receiptPending">{{receiptError || '本日尚无检查回执'}}</template>
      <template v-else>
        <span>{{receipt.day}} {{clock(receipt.at)}}</span>
        <strong>{{receipt.status==='closed'?'休市':receipt.status==='ready'?'本轮通过':'待核对'}}</strong>
        <span v-if="receipt.next && receipt.calendar==='closed'">下个交易日 {{receipt.next}}</span>
        <span v-if="receipt.previous_candidates != null">前日观察 {{receipt.previous_candidates}} 只</span>
        <span v-if="receipt.auction">竞价有效 {{receipt.auction.effective_rounds}} / {{receipt.auction.rounds}} 轮</span>
        <span v-if="receipt.fresh_codes != null">有效报价 {{num(receipt.fresh_codes)}} 只</span>
        <span v-if="receipt.research?.count" :title="'生成于 '+receipt.research.available_at">Kronos {{receipt.research.day.slice(5)}} · {{receipt.research.count}} 只<span v-if="receipt.research.missing">，缺 {{receipt.research.missing}}</span></span>
        <details v-if="receipt.coverage?.minutes">
          <summary>全市场达标 {{receipt.coverage.minutes_5000}} / {{receipt.coverage.minutes}} 分 · {{receipt.coverage.pct}}%</summary>
          <div>截至源分钟 {{receipt.coverage.through}} · 名册 {{num(receipt.coverage.roster)}} 只 · 当分钟结束前已达标 {{receipt.coverage.by_minute_end}} 分 · 源龄不超过 120 秒达标 {{receipt.coverage.source_120s}} 分</div>
          <div v-if="receipt.coverage.under_5000.length">不足 5,000 只 · {{receipt.coverage.under_5000.join(' · ')}}</div>
        </details>
        <details v-if="receipt.issues?.length">
          <summary>{{receipt.issues.length}} 项异常</summary>
          <div v-for="issue in receipt.issues" :key="issue">{{issue}}</div>
        </details>
      </template>
    </div>
    <div class="monitor-intro">
      <h2 class="monitor-summary">{{loading&&!account?'正在读取所选交易日…':!account&&accountError?'账户读取失败，执行结果待核对。':!readOnly && account?.rules?.allocation==='single-cash-v1' && !account.last_tick?'单仓账户已启用 · 等待首轮交易日检查':model.summary}}</h2>
      <button class="action-secondary refresh-button" :disabled="loading" @click="load()">
        <span aria-hidden="true">↻</span> {{loading?'正在读取':'重新读取'}}<small> · 数据截至 {{clock(model.asof)}}</small>
      </button>
    </div>
    <div v-if="accountError||feedError" class="monitor-errors" role="status">
      <span>{{accountError||feedError}} · 上次成功读取 {{lastSuccessLabel}}</span>
      <button class="action-secondary" @click="load()">重新读取</button>
    </div>

    <DataGateAudit :day="day"/>
    <nav class="wb-tabs summary-sections" aria-label="系统检查视图">
      <button type="button" v-for="v in systemViews" :key="v.id" :aria-pressed="systemView===v.id" :class="{active:systemView===v.id}" @click="systemView=v.id">{{v.name}}</button>
    </nav>
    <div class="monitor-grid" :data-system-view="systemView">
      <section v-if="systemView==='executions'" class="monitor-card candidates-card" aria-labelledby="candidate-heading">
        <div class="monitor-title"><h2 id="candidate-heading">候选拦截原因</h2>
          <small title="按最后一轮含候选决策的记录计数；同股去重，持仓退出另计。">末轮快照 · {{clock(model.blockedAt)}}</small></div>
        <div class="big-readout" :title="candidateTip"><b>{{num(model.blockedCount)}}</b><span>{{model.candidates?'/ '+num(model.candidates)+' 只受阻':'只受阻'}}</span></div>
        <template v-if="model.blocked.length">
          <div class="reason-stack" role="img" :aria-label="candidateTip">
            <span v-for="(r,i) in model.blocked" :key="r.reason" :class="reasonTone(r.reason,i)" :style="{flexGrow:r.count}" :title="reasonTip(r)"></span>
            <span v-if="model.candidates>model.blockedCount" class="rest" :style="{flexGrow:model.candidates-model.blockedCount}" title="其余已处理或成交的候选"></span>
          </div>
          <PagedList :items="(expanded?model.blocked:model.blocked.slice(0,3))" :reset-key="[day,expanded,allFeed].join('|')" v-slot="{rows: pageRows,offset}"><ul class="reason-list">
            <li v-for="(r,i) in pageRows" :key="r.reason" :title="reasonTip(r)">
              <i :class="reasonTone(r.reason,offset+i)"></i><span>{{r.reason}}</span><b>{{r.count}} <small>只</small></b>
            </li>
          </ul></PagedList>
          <button v-if="model.blocked.length>3" class="text-action" :aria-expanded="expanded" @click="expanded=!expanded">{{expanded?'收起':'全部 '+model.blocked.length+' 类原因'}} {{expanded?'↑':'↓'}}</button>
        </template>
        <EmptyState v-else compact :title="model.candidates===null?'该交易日缺少候选审计，无法归因。':model.candidates===0?'本轮没有候选进入核验。':'本轮未记录候选拦截。'"/>
      </section>

      <section class="monitor-card health-card" aria-labelledby="snapshot-heading">
        <div class="monitor-title"><h2 id="snapshot-heading">全市场快照</h2><small>{{day}} · 连续交易</small></div>
        <MarketMinuteCoverage :day="day" local-read @coverage="coverage=$event"/>
        <div class="health-value"><div class="big-readout" :title="rateTip"><b>{{rateText}}</b><span>账户行情检查通过</span></div>
          <small :title="rateTip">{{model.market.total?num(model.market.fresh)+' / '+num(model.market.total)+' 轮（已记录检查，剔除停机）':'无有效检查'}}</small></div>
        <SnapshotStrip v-if="account" :day="day" :minutes="model.minutes"/>
        <EmptyState v-else compact :title="accountError?'市场检查记录读取失败':'正在读取市场检查轮次…'"/>
        <p v-if="model.missingDetails" class="monitor-caption attention"><i class="warn"></i>明细仅覆盖最近 {{model.market.detailCount}} 轮，刷新率按全天检查计算。</p>
      </section>

      <TradeTimeline v-if="systemView==='executions'" :day="day" :orders="model.orders" :known="ordersKnown" :empty-message="emptyOrdersMessage" @stock="$emit('stock',$event)"/>

      <details v-if="model.historical && systemView==='collection'" class="monitor-card historical-collection">
        <summary>该日采集已结束 · {{archiveSource?'最后源时间 '+clock(archiveSource[0]):'未留存该日源时间'}}</summary>
        <p>{{day}} · {{archiveSource?archiveSource[1]:'当前档案缺少可核验来源'}}</p>
      </details>
      <section v-if="!model.historical && systemView==='collection'" class="monitor-card collection-card" aria-labelledby="collector-heading">
        <div class="monitor-title"><h2 id="collector-heading">分钟行情</h2><small>最近 16 条内的当日标的 · {{clock(feed?.last_tick)}}</small></div>
        <div class="monitor-tags">
          <span title="下表中与当前持仓相符的标的">持仓 {{categoryCounts.held}}</span>
          <span title="下表中与当日决策候选相符且未持仓的标的">重点 {{categoryCounts.focus}}</span>
          <span title="网关仅提供有效网页订阅总数，不提供订阅代码明细">登记 {{num(model.feedSummary.watched)}} 个有效订阅</span>
          <span v-if="categoryCounts.other">来源未标 {{categoryCounts.other}} 只</span>
          <span>近端去重 {{model.feedRows.length}} 只</span>
          <span>周期缓存命中率 {{cacheRate}}</span>
          <span v-if="feed?.gateway?.retryAfterSeconds>0"><i class="warn"></i>网关冷却 {{feed.gateway.retryAfterSeconds}} 秒</span>
          <span v-if="feed" title="本日最近归档的去重标的中，最后一笔明确报告采集错误或连续失败的只数；接口未提供按错误码的全量分布。">最近采集错误 <b>{{model.feedSummary.tracked?recentErrors+' / '+model.feedSummary.tracked+' 只':'尚无检查'}}</b></span>
          <span v-if="feed?.limits?.realtime_peak_per_minute" :title="'全市场主快照每分钟 1 次，普通后台每分钟最多 '+feed.limits.safe_requests_per_minute+' 次，均计入整机总额'">{{feed.limits.minute}} 已用 / 峰值 <b>{{feed.limits.current_minute_requests ?? '未取得'}} / {{feed.limits.realtime_peak_per_minute}} 次/分</b></span>
          <span v-else-if="feed?.limits?.safe_requests_per_minute">后台限速 <b>{{feed.limits.safe_requests_per_minute}} 次/分</b></span>
        </div>
        <div v-if="model.feedRows.length" class="feed-table-wrap"><PagedList :items="(allFeed?model.feedRows:model.feedRows.slice(0,6))" :reset-key="[day,expanded,allFeed].join('|')" v-slot="{rows: pageRows}"><table class="monitor-table"><thead><tr>
          <th>股票 / 来源</th><th>状态</th><th>源分钟</th><th>采集检查</th><th>实际 / 应有</th></tr></thead>
          <tbody><tr v-for="row in pageRows" :key="row.code+row.day">
            <td>{{row.code}} · {{feedCategory(row.code)}}</td><td><span class="row-state" :title="row.reason||row.statusLabel"><i :class="row.tone"></i>{{row.statusLabel}}<template v-if="row.status==='stale' && row.source_time">（数据时间 {{clock(row.source_time)}}）</template></span></td>
            <td>{{clock(row.source_time)}}</td><td>{{clock(row.checked_at)}}</td>
            <td :title="'按 '+(row.frequency||'未知')+' 原生频率，以本次检查时已到的交易分钟计算，午休停计。'">{{num(row.rows)}} / {{num(row.expected)}}（应有）</td>
          </tr></tbody></table></PagedList><button v-if="model.feedRows.length>6" class="text-action" :aria-expanded="allFeed" @click="allFeed=!allFeed">{{allFeed?'收起':'查看全部 '+model.feedRows.length+' 只'}} {{allFeed?'↑':'↓'}}</button></div>
        <EmptyState v-else compact :title="feedError?'采集状态读取失败，此次检查待补。':'当前没有本交易日的采集行。'"/>
      </section>

      <MinuteAnomalies ref="anomalies" :day="day" :active="systemView==='collection'"/>

      <section class="monitor-card check-card" aria-labelledby="check-heading">
        <div class="monitor-title"><h2 id="check-heading">复核清单</h2><small title="逐项对照所选日的成交、快照、结算和估值证据">{{completed}} / {{checks.length}} 项已核对</small></div>
        <div class="check-grid"><div class="check-item" v-for="item in checks" :key="item.id">
          <label><input type="checkbox" :disabled="readOnly || evidence[item.id].verified" :title="readOnly ? '历史记录只读' : evidence[item.id].evidence" :checked="evidence[item.id].verified || Boolean(checked[item.id])" @change="toggle(item.id,$event.target.checked)">{{item.name}}</label>
          <small>{{evidence[item.id].verified ? '自动核对 '+localTime(receipts[item.id]?.verifiedAt).slice(5,19)+' · 依据 '+clock(evidence[item.id].at) : checked[item.id] ? '人工核对 '+(checked[item.id]==='1'?'（旧记录未记时）':localTime(checked[item.id]).slice(5,19)) : '待核对'}} · {{evidence[item.id].evidence}}</small>
          <button class="text-action" @click="$emit('open',item.page)" :aria-label="'核对'+item.name+'，去看数据'">去看数据 ↗</button>
        </div></div>
      </section>
    </div>
    <footer class="monitor-footer"><button class="text-action" @click="$emit('open','data')">数据与证据 →</button></footer>
  </div>
</template>
<script>
// Changing the workbench date remounts this page. Keep its selected tab for the
// current browsing session so date changes stay on the same diagnostic.
let lastSystemView='executions'
</script>
<script setup>
import EmptyState from './EmptyState.vue'
import DataGateAudit from './system/DataGateAudit.vue'
import PagedList from './PagedList.vue'
import {useWorkbenchContext, useLiveInterval} from './workbenchContext.js'
import {computed,onBeforeUnmount,onMounted,ref,shallowRef,watch} from 'vue'
import axios from 'axios'
import {lastSource,reviewEvidence} from './system/reviewEvidence.js'
import {pctPoint} from './displayText.js'
import {inspectionModel,localTime} from './system/inspectionModel.js'
import SnapshotStrip from './system/SnapshotStrip.vue'
import MarketMinuteCoverage from './MarketMinuteCoverage.vue'
import TradeTimeline from './system/TradeTimeline.vue'
import MinuteAnomalies from './system/MinuteAnomalies.vue'
import './system/inspection.css'
const systemViews=[{id:'executions',name:'执行与复核'},{id:'collection',name:'行情采集'}]
const systemView=ref(lastSystemView),anomalies=ref(null)
watch(systemView,value=>{lastSystemView=value})
const props=defineProps({day:{type:String,required:true}})
defineEmits(['stock','open'])
const {readOnly,autoRefresh,account,refreshAccount,session}=useWorkbenchContext()
const receipt=shallowRef(null),receiptError=ref('')
const receiptPending=computed(()=>!!receiptError.value || !receipt.value?.checked_today || receipt.value.day!==session?.value?.today)
let receiptRequest
async function readReceipt(){
 if(readOnly.value || document.hidden || receiptRequest)return
 const controller=receiptRequest=new AbortController()
 try{
   const {data}=await axios.get('/api/workbench/session-watch',{signal:controller.signal,timeout:4000})
   if(!controller.signal.aborted){receipt.value=data;receiptError.value=''}
 }catch{
   if(!controller.signal.aborted)receiptError.value='检查回执读取失败'
 }finally{if(receiptRequest===controller)receiptRequest=null}
}
function resetReceipt(){
 receiptRequest?.abort();receiptRequest=null;receipt.value=null;receiptError.value=''
 if(!readOnly.value)readReceipt()
}
watch([readOnly,()=>session?.value?.today],resetReceipt,{immediate:true})
useLiveInterval(readReceipt,60000)
onBeforeUnmount(()=>receiptRequest?.abort())
const feed=shallowRef(null),loading=ref(false),accountError=ref(''),feedError=ref('')
const now=ref(new Date()),accountSuccess=ref(null),feedSuccess=ref(null),expanded=ref(false),allFeed=ref(false),checked=ref({})
let feedRequest
const checks=[
 {id:'fills',name:'核对成交与买卖点',page:'execution'},{id:'quotes',name:'核对快照缺口',page:'data'},
 {id:'outcomes',name:'核对平仓样本',page:'replay'},{id:'risk',name:'核对持仓估值与暂停',page:'execution'}
]
const num=v=>v==null?'—':Number(v).toLocaleString('zh-CN')
const clock=s=>localTime(s).slice(11,19)||'—'
const timeFormatter=new Intl.DateTimeFormat('en-GB',{timeZone:'Asia/Shanghai',hour:'2-digit',minute:'2-digit',second:'2-digit',hourCycle:'h23'})
// Heartbeat and fresh collection follow real wall-clock time, not the displayed day.
// In live mode `props.day` is already the latest trading day (display_date on weekends/
// holidays), so it may legitimately precede today; keep the live feed alive regardless.
const isToday=()=>!readOnly.value
const coverage=shallowRef(null)
const model=computed(()=>inspectionModel({day:props.day,account:account.value,feed:feed.value,now:now.value,historicalView:readOnly.value}))
const ordersKnown=computed(()=>Boolean(account.value&&(model.value.daily||model.value.market.total||model.value.orders.length)))
const emptyOrdersMessage=computed(()=>{
 if(!ordersKnown.value)return loading.value?'正在读取成交记录。':(accountError.value?'账户读取失败，成交数量待核实。':'该日没有账户执行记录，成交数量无法核验。')
 const reason=model.value.blocked[0]?.reason
 return reason?'当日未成交 · 末轮主要原因：'+reason:'当日未成交 · '+(model.value.market.unavailable?'有 '+model.value.market.unavailable+' 轮快照不足。':'未归档未成交原因。')
})
const latestOrder=computed(()=>model.value.orders.reduce((last,o)=>!last||o.at>last.at?o:last,null))
const recentErrors=computed(()=>model.value.feedRows.filter(row=>row.sourceStatus==='error'||row.status==='error'||row.failures>0).length)
const evidence=computed(()=>reviewEvidence(props.day,account.value,model.value))
const completed=computed(()=>checks.filter(c=>evidence.value[c.id].verified||checked.value[c.id]).length)
const archiveSource=computed(()=>lastSource(props.day,coverage.value,model.value.daily))
const held=computed(()=>new Set((account.value?.positions||[]).filter(x=>x.shares>0).map(x=>x.code)))
const focus=computed(()=>new Set((model.value.daily?.decisions||[]).filter(x=>x.signal_id!=null).map(x=>x.code)))
function feedCategory(code){return held.value.has(code)?'持仓':focus.value.has(code)?'重点':'来源未标'}
const categoryCounts=computed(()=>{
 const counts={held:0,focus:0,other:0}
 for(const row of model.value.feedRows)counts[held.value.has(row.code)?'held':focus.value.has(row.code)?'focus':'other']++
 return counts
})
const cacheRate=computed(()=>{
 const c=feed.value?.period_cache
 return c&&Number.isFinite(c.hits)&&Number.isFinite(c.misses)&&c.hits+c.misses>0?pctPoint(100*c.hits/(c.hits+c.misses)):'—'
})
const lastSuccessLabel=computed(()=>{
 const t=accountError.value?accountSuccess.value:feedSuccess.value
 return t?timeFormatter.format(t):'尚无成功记录'
})
const rateText=computed(()=>model.value.market.rate==null?'—':Number(model.value.market.rate.toFixed(1))+'%')
const rateTip=computed(()=>num(model.value.market.fresh)+' 轮账户检查的有效报价达到 1,000 只 / '+num(model.value.market.total)+' 轮已记录有效检查；早盘 09:35 起、午后 13:00 起。停机缺档不计。')
const rateTone=computed(()=>!model.value.market.total?'unseen':model.value.market.fresh===model.value.market.total?'pass':!model.value.market.fresh?'block':'warn')
const candidateTip=computed(()=>num(model.value.blockedCount)+' 只受阻 / '+num(model.value.candidates)+' 只末轮去重候选；已成交或已处理的候选保留在分母。')
const reasonTip=r=>r.reason+' · '+r.count+' / '+num(model.value.candidates)+' 只末轮候选'
function reasonTone(reason,i){return /失败|错|不足|涨跌停|暂停|缺少|缺失|受阻/.test(reason)?'block':'warn shade-'+(i%3)}
const collectionLabel=computed(()=>{
 if(model.value.historical)return model.value.freezeTime?'数据冻结于':(accountError.value?'读取失败':'末次审计')
 if(feedError.value)return '刷新失败'
 if(model.value.feedSummary.heartbeatLate)return '心跳延迟'
 if(feed.value&&model.value.feedSummary.heartbeatUnknown)return '心跳待核'
 return !feed.value?'读取中':(feed.value.running&&feed.value.leader?'正常':feed.value.running?'待调度':'已停止')
})
const collectionTone=computed(()=>model.value.historical?'unseen':feedError.value||feed.value?.running===false?'block':model.value.feedSummary.heartbeatUnknown||model.value.feedSummary.heartbeatLate||!feed.value?.leader?'warn':'pass')
const staleText=computed(()=>{
 if(model.value.historical){const d=model.value.daily
  return !d||!Array.isArray(d.stale_codes)?'未归档':d.positions===0?'空仓':d.stale_codes.length+' / '+(d.positions??'—')+' 只'}
 return !feed.value||!model.value.feedSummary.tracked?'未核验':model.value.feedSummary.stale+' / '+model.value.feedSummary.tracked+' 只'
})
const staleTone=computed(()=>{if(model.value.historical)return model.value.daily?.stale_codes?.length?'warn':'unseen'
 return model.value.feedSummary.stale?'warn':'unseen'})
const staleTip=computed(()=>model.value.historical?'选定日最后一次账户记录中的待核估值股票数 / 已持仓只数。':'本交易日最近采集记录中被标记陈旧的标的数 / 这些记录的去重股票数。')
function key(id){return 'guanmai:check:'+props.day+':'+id}
function readChecks(){
 const saved={}
 for(const c of checks){try{saved[c.id]=localStorage.getItem(key(c.id))}catch{saved[c.id]=false}}
 checked.value=saved
}
function toggle(id,value){
 if(readOnly.value)return
 const stamp=value?new Date().toISOString():null
 checked.value={...checked.value,[id]:stamp}
 try{if(stamp)localStorage.setItem(key(id),stamp);else localStorage.removeItem(key(id))}catch{}
}
const receipts=ref({})
watch([()=>props.day,evidence],([day,state])=>{
 const current={}
 for(const c of checks){
  const v=state[c.id]
  if(!v.verified)continue
  const fingerprint=JSON.stringify([v.at,v.evidence]), storageKey=key('auto:'+c.id)
  let saved=receipts.value[c.id]
  try{saved=JSON.parse(localStorage.getItem(storageKey))||saved}catch{}
  if(saved?.day!==day || saved.fingerprint!==fingerprint){
   saved={day,fingerprint,verifiedAt:new Date().toISOString()}
   try{localStorage.setItem(storageKey,JSON.stringify(saved))}catch{}
  }
  current[c.id]=saved
 }
 receipts.value=current
},{immediate:true})
async function loadFeed(){
 if(readOnly.value||!isToday()||document.hidden)return
 feedRequest?.abort();const req=new AbortController();feedRequest=req
 try{const {data}=await axios.get('/api/workbench/chart-feed-status',{signal:req.signal,timeout:8000})
   if(!req.signal.aborted){feed.value=data;feedError.value='';feedSuccess.value=new Date()}
 }catch{if(!req.signal.aborted)feedError.value='采集状态暂时无法读取'}finally{if(feedRequest===req)feedRequest=null}
}
async function load(){
 loading.value=true
 try{await Promise.all([refreshAccount(),loadFeed(),readReceipt(),anomalies.value?.load()])}finally{loading.value=false}
}
watch(account,value=>{accountError.value=value&&!value.ready?'模拟账户暂时无法读取':'';if(value?.ready)accountSuccess.value=new Date()},{immediate:true})
watch(()=>props.day,()=>{feedRequest?.abort();coverage.value=null;feed.value=null;feedError.value='';feedSuccess.value=null;expanded.value=false;allFeed.value=false;readChecks();loadFeed()},{immediate:true})
function tick(){
 if(readOnly.value||!autoRefresh.value||document.hidden||!isToday())return
 now.value=new Date()
 if(!feedRequest)loadFeed()
}
useLiveInterval(tick,15000)
onMounted(()=>document.addEventListener('visibilitychange',tick))
onBeforeUnmount(()=>{feedRequest?.abort();document.removeEventListener('visibilitychange',tick)})
</script>

<style scoped>
.session-receipt{display:flex;flex-wrap:wrap;align-items:baseline;gap:8px 16px;background:var(--surface-2);color:var(--text-2);border:1px solid var(--line);border-radius:10px;padding:10px 14px;font-variant-numeric:tabular-nums}
.session-receipt strong,.session-receipt b{color:var(--info)}
.session-receipt.attention strong,.session-receipt summary{color:var(--warn)}
.session-receipt summary{cursor:pointer;font-weight:600}
.session-receipt details[open]{flex:1 0 100%;line-height:1.8}
</style>
