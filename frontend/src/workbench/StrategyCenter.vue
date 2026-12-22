<template>
 <div class="strategy-workflow">
  <div class="research-heading"><h2>早盘动态 <small>v2 · 前瞻验证中</small></h2><nav class="wb-tabs summary-sections" aria-label="策略视图">
   <button v-for="v in strategyViews" :key="v.id" :aria-pressed="strategyView===v.id" :class="{active:strategyView===v.id}" @click="strategyView=v.id">{{v.name}}</button></nav><button class="wb-button" @click="$emit('open','execution')">持仓与执行 ↗</button></div>
  <ExperimentLab v-if="strategyView==='lab'" :day="day"/>
  <DailyReview v-else-if="strategyView==='basis'" :day="day" single="next" @stock="$emit('stock',$event)"/>
  <template v-else>
  <p v-if="error" class="wb-notice error" role="alert">{{error}}</p>
  <section class="strategy-flow" aria-label="选股执行流程">
   <article v-for="(step,i) in steps" :key="step.name" class="strategy-step"><span class="step-top"><b>0{{i+1}} · {{step.name}}</b><small>{{step.time}}</small></span><span class="step-count">{{step.count??'—'}}<small>{{step.unit}}</small></span><span class="step-caption">{{period.previous && i<2?day+' 历史观察':step.caption}}</span>
      <template v-if="strategyView==='execution'"><div v-for="r in ruleGroups[i]" :key="r[0]" class="strategy-rule"><span>{{r[0]}}</span><strong>{{r[1]}}</strong></div><HelpTip>{{notes[i]}}</HelpTip></template>
    </article>
  </section>
  <div v-if="strategyView==='execution'" class="strategy-execution">
   <section class="wb-panel strategy-today"><div class="wb-panel-title"><h3>{{period.day}} · {{readOnly?'历史账户':'账户执行'}}</h3><span>{{period.previous?'等待首个交易日':accountDay?.status||'尚无账户记录'}}</span></div><div class="strategy-status-grid"><div><span>模拟买入</span><b>{{accountDay?.buys??'—'}}</b></div><div><span>模拟卖出</span><b>{{accountDay?.sells??'—'}}</b></div><div><span>持仓数量</span><b>{{accountDay?.positions??'—'}}</b></div><div><span>待查看决策</span><b>{{accountDay?.decisions?.length??'—'}}</b></div></div><p class="strategy-status-note">{{shortReason(accountDay?.error||accountDay?.decisions?.[0]?.reason||accountDay?.note||'等待执行记录')}}</p><div class="strategy-result"><span v-if="allocation.label">账户方案 <b>{{allocation.label}}</b></span><template v-if="!readOnly"><span>累计平仓 <b>{{account?.closed??'—'}}笔</b></span><span>盈利占比 <b>{{pctPoint(account?.win_rate)}}</b></span></template><span>累计净变化 <b>{{pct(readOnly?accountDay?.return_pct:account?.return_pct)}}</b></span></div><HelpTip>新账户启动后累计模拟结果，扣除费用；无平仓样本时胜率显示空白。历史回溯不计入账户。</HelpTip><button class="wb-text-button" @click="$emit('open','execution')">查看持仓与执行明细 ↗</button></section>
  </div>

  <section v-if="strategyView==='morning' && morning?.ready" class="wb-panel"><div class="wb-panel-title"><h3>早盘形态回放</h3><span>{{morning.samples.length}}个交易日 <HelpTip v-if="morning.scope">{{morning.scope}}</HelpTip></span></div><div class="coverage-result"><span>观察样本 <b>{{morningTotal('observations')}}</b></span><span>早盘完整 <b>{{morningTotal('complete')}}</b></span><span>动态形态触发 <b>{{morningTotal('dynamic_shapes')}}</b></span><span>首次触发在10点后 <b>{{morningTotal('first_after_ten')}}</b></span></div><p class="wb-muted">形态触发不等于买入；尚未形成新版平仓胜率。</p><PagedList :items="morning.samples" :reset-key="[day,active].join('|')" v-slot="{rows: pageRows}"><div class="wb-table-scroll"><table class="wb-table"><thead><tr><th>日期</th><th>观察股</th><th>旧版开盘通过</th><th>动态形态</th><th>首次10点后</th></tr></thead><tbody><tr v-for="r in pageRows" :key="r.day"><td>{{r.day}}</td><td>{{r.observations}}</td><td>{{r.old_opening}}</td><td>{{r.dynamic_shapes}}</td><td>{{r.first_after_ten}}</td></tr></tbody></table></div></PagedList></section>
  <section v-if="strategyView==='coverage' && coverage?.ready" class="wb-panel"><div class="wb-panel-title"><h3>近期验证 · 竞价覆盖</h3><span>{{coverage.days}}个交易日 <HelpTip v-if="coverage.conclusion">{{coverage.conclusion}}</HelpTip></span></div><div class="coverage-result"><span>观察样本 <b>{{coverageTotal('observation')}}</b></span><span>有竞价证据 <b>{{coverageTotal('single_covered')}} → {{coverageTotal('merged_covered')}}</b></span><span>规则入选 <b>{{coverageTotal('single_selected')}} → {{coverageTotal('merged_selected')}}</b></span><small>四榜合并 · 下一轮竞价生效</small></div><PagedList :items="coverage.samples" :reset-key="[day,active].join('|')" v-slot="{rows: pageRows}"><div class="wb-table-scroll"><table class="wb-table"><thead><tr><th>日期</th><th>观察股</th><th>单榜覆盖</th><th>合并覆盖</th><th>入选变化</th></tr></thead><tbody><tr v-for="r in pageRows" :key="r.day"><td>{{r.day}}</td><td>{{r.observation}}</td><td>{{r.single_covered}}</td><td>{{r.merged_covered}}</td><td>{{r.single_selected}} → {{r.merged_selected}}</td></tr></tbody></table></div></PagedList></section>
  <EmptyState v-if="strategyView==='morning' && !morning?.ready || strategyView==='coverage' && !coverage?.ready" title="所选研究暂无报告"/>
  <div class="strategy-checks">
  <details v-if="strategyView==='execution' && decisionPreview.length" class="wb-panel strategy-audit-strip" :open="expandedAudit" @toggle="expandedAudit=$event.target.open">
    <summary>当日候选核验 <small>{{accountDay.decisions.length}} 条 · 显示前 {{decisionPreview.length}} 条</small></summary>
    <ul><li v-for="row in decisionPreview" :key="row.id || row.signal_id || row.code"><strong>{{row.name}} <small>{{row.code}}</small></strong><span :title="row.reason">{{shortReason(row.reason) || '原因待核对'}}</span></li></ul>
  </details>
  <div class="strategy-maintenance"><span>数据统一读取 · 日线与分时缺口由脚本核对、补采</span><button class="wb-text-button" @click="$emit('open','data')">数据管理 ↗</button></div>
  </div>
  </template>
 </div>
</template>
<script setup>
import {pctPoint} from './displayText.js'
import {accountPeriod,allocationCopy} from './accountPeriod.js'
import DailyReview from './DailyReview.vue'
import ExperimentLab from './ExperimentLab.vue'
import {usePanel} from './studyViews.js'
import EmptyState from './EmptyState.vue'
import PagedList from './PagedList.vue'
import {useWorkbenchContext, useLiveInterval} from './workbenchContext.js'
import {ref,computed,watch,onMounted,onUnmounted} from 'vue'
import axios from 'axios'
import {shortReason} from './displayText.js'
import HelpTip from './HelpTip.vue'
const props=defineProps({day:String});defineEmits(['open','stock'])
const strategyViews=[{id:'basis',name:'次日入选'},{id:'lab',name:'策略实验室'},{id:'execution',name:'执行与规则'},{id:'morning',name:'早盘形态回放'},{id:'coverage',name:'竞价覆盖验证'}]
const strategyView=usePanel('execution')
const tallWindow=window.matchMedia('(min-height:1000px) and (min-width:1100px)')
const expandedAudit=ref(tallWindow.matches)
function syncAuditHeight(event){expandedAudit.value=event.matches}
onMounted(()=>tallWindow.addEventListener('change',syncAuditHeight))
onUnmounted(()=>tallWindow.removeEventListener('change',syncAuditHeight))
const morning=ref(null),morningTotal=key=>(morning.value?.samples||[]).reduce((n,r)=>n+(r[key]||0),0)
const coverage=ref(null),coverageTotal=key=>(coverage.value?.samples||[]).reduce((n,r)=>n+(r[key]||0),0)
const {account,readOnly}=useWorkbenchContext()
const period=computed(()=>accountPeriod(account.value,props.day,readOnly.value))
const allocation=computed(()=>allocationCopy(account.value?.rules,readOnly.value))
const accountDay=computed(()=>account.value?.days?.find(d=>d.day===period.value.day))
const decisionPreview=computed(()=>(accountDay.value?.decisions||[]).slice(0,3))
const desk=ref(null),error=ref(''),loading=ref(false),active=ref(0);let seq=0,alive=true
const steps=computed(()=>[
 {name:'前晚观察',time:'盘后冻结',count:desk.value?.funnel?.observation,unit:'只观察',caption:'热点交集 ≥2类 · 最多30只'},
 {name:'早盘跟踪',time:'09:26—11:30',count:desk.value?.funnel?.auction,unit:'只跟踪',caption:'观察池持续跟踪 · 竞价仅作开盘条件'},
 {name:'末轮确认',time:'09:35—11:30',count:accountDay.value?.confirmed,unit:'只确认',caption:'开盘延续 / 回踩转强 / 平台突破'},
 {name:'持仓退出',time:'买入后 T+1 起',count:accountDay.value?.positions,unit:'只持仓',caption:'T+1 · 资金约束 · 2—5日跟踪'}])
const ruleGroups=computed(()=>[
 [['标的范围','沪深主板 · 排除ST、退市'],['热点交集','涨停 / 强势 / 龙虎榜 ≥2类'],['流动性','成交额 ≥1亿元 · 参考价格有效'],['排序优先级','交集数量 → 行业聚集 → 成交额'],['观察容量','≤30只 · 每行业≤5只']],
 [['名单范围','前晚≤30只＋盘中新增≤6只'],['开盘延续','需竞价评分≥60、涨幅1%—8%'],['竞价未通过','保留早盘回踩 / 突破机会'],['盘中新增','强势池＋行业涨停，涨2%—8%（不含8%），成交额≥1亿；入池后再等新K线'],['优先顺序','前晚优先；新增按行业涨停家数、成交额排序']],
 [['入场形态','开盘延续 / 回踩转强 / 平台突破'],['确认方式','完整5分钟线 · 每轮重新判断'],['买入时段','09:35—11:30 · 偏离确认收盘≤1%'],['实时价格','涨幅0%至8% · 非涨跌停'],['市场板块','上涨占比≥35% · 行业有涨停 · 封板≥50%']],
 [['买卖制度','T+1'],['组合资金',allocation.value.budget],['退出规则','T+1起止损4% / 止盈8% · 2日检查强势、5日到期'],['持仓管理',allocation.value.single?'清仓前不加仓':'同股当日不重复买入'],['资金约束',allocation.value.capacity]]])
const notes=['观察容量不等于买入数量；盘后证据完整后冻结名单。','竞价缺失不等于弱势。仅开盘延续要求竞价通过；回踩和突破使用当下完整K线与板块证据。','回踩：前根收盘回落，最新阳线收复前根高点、站上三根均价，量不低于前三根均量。突破：连续四根线，收盘突破前三根高点且不超过1.5%，量达到前三根均量1.3倍。完整K线有效6分钟；单根拉升≤3%。这些是待验证的规则，不是胜率承诺。','账户报价模拟包含费用与滑点；缺证据不入场，退出受阻保留仓位。']
const formulas=[{label:'竞价成交额',weight:40,formula:'40 × min(成交额 / 5000万元, 1)'},{label:'竞价涨幅',weight:30,formula:'30 × min(涨幅 / 5%, 1)'},{label:'竞价委托额',weight:30,formula:'30 × min(委托额 / 1亿元, 1)'}]
const phaseLabel=computed(()=>({closed:'非交易时段',prepare:'盘前准备',auction:'竞价筛选',wait_bar:'等待首根K线',confirm:'开盘确认',wait_entry:'等待入场核验',tracking:'入场核验',manage:'持仓跟踪',review:'盘后准备',history:'所选日期状态'}[desk.value?.phase]||'按交易时段执行'))
const statusNote=computed(()=>!desk.value?'正在读取执行状态':desk.value.funnel?.missing?`${desk.value.funnel.missing}只观察股缺少当时有效竞价证据，不能认定已通过或弱势。`:desk.value.funnel?.qualified?'已有核验入场，继续按T+1跟踪。':'等待满足完整条件，不强行给出买入标的。')
const pct=v=>v==null?'—':Number(v).toFixed(2)+'%'
async function load(){const id=++seq;loading.value=true;try{const r=await axios.get('/api/workbench/execution-desk',{params:{day:props.day},timeout:15000});if(alive&&id===seq){desk.value=r.data;error.value=''}}catch{if(alive&&id===seq)error.value='执行状态暂不可读，请刷新重试。'}finally{if(alive&&id===seq)loading.value=false}}
watch([()=>props.day,strategyView],()=>{desk.value=null;if(!['lab','basis'].includes(strategyView.value))load()},{immediate:true})
onMounted(()=>{axios.get('/api/workbench/morning-setup-audit',{timeout:15000}).then(r=>{if(alive)morning.value=r.data}).catch(()=>{});axios.get('/api/workbench/auction-coverage-audit',{timeout:15000}).then(r=>{if(alive)coverage.value=r.data}).catch(()=>{})})
useLiveInterval(()=>{if(!loading.value && !['lab','basis'].includes(strategyView.value))load()},30000)
onUnmounted(()=>{alive=false;seq++})
</script>
<style scoped>
.strategy-workflow{display:grid;gap:12px;color:#263b50}.strategy-heading{display:flex;align-items:center;justify-content:space-between;gap:16px;padding:4px 0}.strategy-kicker{font-size:12px;color:#60758a;letter-spacing:1px}.strategy-heading h2{font-size:23px;margin:5px 0}.strategy-heading p{margin:0;color:#60758a;font-size:13px}.strategy-actions{display:flex;align-items:center;gap:8px}.strategy-mode{background:#e0ebe5;color:#35624c;border:1px solid #b9d0c1;border-radius:4px;padding:6px 9px;font-size:12px}.strategy-flow{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:8px}.strategy-step{display:grid;gap:10px;text-align:left;padding:14px;background:#f3f6f8;border:1px solid #ccd6df;border-radius:7px;color:inherit;cursor:pointer}.strategy-step.active{background:#e8eff6;border-color:#527ba2;box-shadow:inset 0 3px #527ba2}.step-top{display:flex;justify-content:space-between;gap:8px;align-items:center;font-size:13px}.step-top small{font-size:12px;color:#5e7184}.step-count{font-size:32px;font-weight:650;line-height:1.1;font-variant-numeric:tabular-nums}.step-count small{font-size:12px;font-weight:400;color:#60758a;margin-left:8px}.step-caption{font-size:12px;color:#52687e}.strategy-columns{display:grid;grid-template-columns:1.2fr 1fr;gap:12px}.strategy-workflow .wb-panel{margin:0;padding:14px}.strategy-rule{display:grid;grid-template-columns:105px 1fr;gap:12px;align-items:center;padding:11px 0;border-bottom:1px solid #dce3e9;font-size:12px}.strategy-rule>span{color:#62768a}.strategy-rule strong{font-weight:500}.strategy-rule-note,.strategy-status-note{font-size:12px;color:#64778a;margin:12px 0}.strategy-status-grid{display:grid;grid-template-columns:repeat(2,1fr);gap:8px}.strategy-status-grid>div{display:flex;align-items:center;justify-content:space-between;background:#edf2f6;padding:10px;font-size:12px;color:#536a80}.strategy-status-grid b{font-size:23px;color:#304b65;font-variant-numeric:tabular-nums}.strategy-result{display:flex;flex-wrap:wrap;gap:12px;border-top:1px solid #dce3e9;padding:14px 0;font-size:12px}.strategy-result span{display:grid;gap:7px}.strategy-result b{font-size:18px}.strategy-today>.wb-footnote{display:block;line-height:1.6;margin-bottom:8px}.context-grid{display:grid;grid-template-columns:repeat(3,1fr);gap:16px}.context-grid article{display:grid;gap:8px;font-size:12px;border-left:2px solid #b9c9d9;padding-left:12px}.context-grid span{color:#62768a}.context-grid button{justify-self:start}.strategy-maintenance{display:flex;align-items:center;justify-content:space-between;font-size:12px;color:#697c8d}.strategy-formula{display:grid;grid-template-columns:1fr auto;gap:6px;padding:8px 0;font-size:12px}.strategy-formula small{grid-column:1/-1;color:#64778a}.strategy-rules summary{font-size:12px;cursor:pointer;color:#3b6488}@media(max-width:1000px){.step-top{display:grid}.strategy-heading{align-items:flex-start}.strategy-actions{flex-wrap:wrap;justify-content:flex-end}}@media(max-width:720px){.strategy-flow,.strategy-status-grid{grid-template-columns:repeat(2,1fr)}.strategy-columns,.context-grid{grid-template-columns:1fr}.strategy-heading{display:block}.strategy-actions{justify-content:flex-start;margin-top:10px}.strategy-maintenance{align-items:flex-start;gap:8px}.strategy-rule{grid-template-columns:84px 1fr}}
</style>
