<template>
 <div class="wb-panel-title"><div class="wb-mode"><button :class="{active:tab==='prepare'}" @click="tab='prepare'">次日备选</button><button :class="{active:tab==='recent'}" @click="tab='recent'">近五日回溯</button><button :class="{active:tab==='study'}" @click="tab='study'">持有期研究</button><button :class="{active:tab==='legacy'}" @click="tab='legacy'">策略与博主资料</button><button :class="{active:tab==='audit'}" @click="tab='audit'">完整接口审计</button></div><button class="wb-button" @click="load">刷新研究结果</button></div>
 <p v-if="error" class="wb-notice error" role="alert">{{ error }}</p><p v-if="message" class="wb-notice" role="status">{{ message }}</p>
 <div v-if="loading" class="wb-skeleton" role="status">正在读取所选资料…</div>
 <template v-if="tab==='prepare' && !loading">
 <section class="wb-metrics"><article><label>盘后信号日</label><strong>{{ day }}</strong><small>{{ preparation?.provisional?'盘后尚未完成，临时结果':'盘后筛选' }}</small></article><article><label>计划买入日</label><strong>{{ preparation?.window.buy_date || '待日历' }}</strong><small>次一交易日开盘后确认</small></article><article><label>最早卖出日</label><strong>{{ preparation?.window.earliest_sell_date || '待日历' }}</strong><small>T+1 · 自动跳过休市</small></article><article><label>合并去重候选</label><strong>{{ preparation?.rows.length ?? '—' }}</strong><small>涨停池 ∪ 强势池 ∪ 龙虎榜</small></article></section>

 <section class="wb-panel"><div class="wb-panel-title"><div><h3>资金关注与热点交集 <HelpTip v-if="preparation?.note">{{preparation?.note}}</HelpTip></h3></div><button data-action="write" class="wb-button primary" :disabled="readOnly || busy" :title="readOnly ? '历史记录只读' : undefined" @click="!readOnly && $emit('collect','review')">补齐当日盘后证据</button></div>
 <div class="wb-tags"><span v-for="s in preparation?.sources || []" :key="s.api" :class="['wb-status','status-'+s.status]">{{ s.name }} · {{ status(s.status) }} · {{ s.rows }}条</span></div>

  <KronosStatus :factor="factor" scope="candidates"/>
 <div class="wb-mode"><button :class="{active:!showAll}" @click="showAll=false">策略观察池 {{ focused.length }} / 30</button><button :class="{active:showAll}" @click="showAll=true">全部候选 {{ preparation?.rows.length || 0 }}</button></div><div class="screen-priority-note">至少两类热点交集 · 明早再次确认 <HelpTip>主板观察池最多30只，同一行业最多5只；成交额≥1亿且参考价有效。当前榜单不能回填历史，竞价后仍需核验开盘承接。</HelpTip></div><input v-model="search" placeholder="搜索代码、名称或行业" aria-label="搜索次日备选"/>
 <PagedList :items="candidates" :reset-key="[day,mode,tab,search,showAll,auditFilter,auditCategory].join('|')" v-slot="{rows: pageRows}"><div class="wb-table-scroll page-scroll"><table class="wb-table"><thead><tr><th>标的</th><th>证据交集</th><th>热点方向</th><th>成交额 / 参考价</th><th title="Kronos 离线切点预测的五日涨跌幅">实验因子</th><th>执行前检查</th><th>计划</th></tr></thead><tbody><tr v-for="r in pageRows" :key="r.code"><td><button class="wb-text-button" @click="$emit('stock',r.code)"><strong>{{ r.name }} ↗</strong></button><small>{{ r.code }}</small></td><td><div class="wb-tags"><span v-for="reason in r.reasons" :key="reason">{{ reason }}</span></div></td><td><span :class="sectorTone(r.industry_code || r.industry)">{{ r.industry }}</span><small>同方向候选 {{ r.industry_count }}只</small></td><td><span class="amount-value">{{ money(r.amount) }}</span><small>参考价 {{ r.price ?? '缺失' }}</small></td><td :title="factor.title(r.code)">{{factor(r.code)}}</td><td>{{r.price==null?'价格待补':'明早确认'}} <HelpTip v-if="r.risks.length">{{r.risks.join('；')}}</HelpTip></td><td><button data-action="write" class="wb-button small primary" :disabled="readOnly || !preparation?.ready_for_decision" :title="readOnly ? '历史记录只读' : undefined" @click="freeze(r)">冻结备选</button></td></tr></tbody></table></div></PagedList>
 <EmptyState v-if="!candidates.length" compact title="当前没有符合重点条件的备选，可查看全部候选或补齐证据；不会凑数。"/>
 <HelpTip>历史日期冻结会标记为事后重建；只用于研究，不计入账户。</HelpTip></section><ContextStrategy :value="preparation?.context_strategy" @stock="$emit('stock',$event)"/>
 </template>
 <LegacyResearch v-if="tab==='legacy'" :day="day"/>
 <RecentReplay v-if="tab==='recent'"/>
 <template v-if="tab==='study' && !loading"><section class="wb-panel"><h3>持有 1 / 2 / 3 / 5 / 10 个交易日</h3><p class="wb-notice">当前日线研究不能验证“10点前买入更好”，也不能验证竞价策略。需要历史分钟线、带时间戳的信号与可成交证据。</p><p>{{ study?.note }}</p><p v-if="study?.complete" class="wb-notice">源响应内带日期的历史池样本：{{ study.historical_date_verified_samples }} / {{ study.trades?.length }}。未带日期的样本仅依赖请求参数，以下为有条件的探索性结果。</p><p class="wb-rules">持有1日 = 买入后的下一交易日退出。盘后信号 D → D+1 开盘买入 → 最早 D+2 卖出。不同持有期需要同一批成熟样本比较；不能把重叠交易的平均涨幅当作账户收益。</p>

 <div v-if="study?.comparisons?.length" class="wb-table-scroll page-scroll"><table class="wb-table"><thead><tr><th>持有期</th><th>可评估 / 候选</th><th>平均价格变化</th><th>价格上涨比例</th></tr></thead><tbody><tr v-for="r in study.comparisons" :key="r.hold"><td>{{ r.hold }}交易日</td><td>{{ r.count }} / {{ r.total }}</td><td>{{ r.mean_pct==null?'证据不足':r.mean_pct+'%' }}</td><td>{{ pctPoint(r.win_rate) }}</td></tr></tbody></table></div>
 <details><summary>展开历史接口覆盖明细</summary> <PagedList :items="study?.coverage || []" :reset-key="[day,mode,tab,search,showAll,auditFilter,auditCategory].join('|')" v-slot="{rows: pageRows,offset}"><div class="wb-table-scroll page-scroll"><table class="wb-table"><thead><tr><th>信号日期</th><th>接口</th><th>结果</th><th>记录数</th><th>源日期检查</th></tr></thead><tbody><tr v-for="(r,i) in pageRows" :key="offset+i"><td>{{ r.day }}</td><td>{{ r.api }}</td><td>{{ status(r.status) }}</td><td>{{ r.rows }}</td><td>{{ r.date_check }}</td></tr></tbody></table></div></PagedList></details>
 <details><summary>展开逐笔价格路径与剔除原因</summary><PagedList :items="study?.trades || []" :reset-key="[day,mode,tab,search,showAll,auditFilter,auditCategory].join('|')" v-slot="{rows: pageRows,offset}"><div class="wb-table-scroll page-scroll"><table class="wb-table"><thead><tr><th>信号 / 标的</th><th>核验状态</th><th>持有期：参考买入 → 参考退出 / 变化</th></tr></thead><tbody><tr v-for="(t,i) in pageRows" :key="offset+i"><td>{{ t.signal_date }}<small>{{ t.name }} {{ t.code }}</small></td><td>{{ t.status==='evaluated'?'路径完整，成交未核验':t.reason }}</td><td><small v-for="p in t.paths || []" :key="p.hold">{{ p.hold }}日：{{ p.entry_date }} {{ p.entry_price }} → {{ p.exit_date }} {{ p.exit_price }} / {{ p.price_change_pct }}%</small></td></tr></tbody></table></div></PagedList></details>
 <p class="wb-footnote">若缺少历史竞价、完整交易日、涨跌停价、停牌或复权证据，不能认定策略可成交。研究收益不等于实盘收益，持续盈利无法保证。</p></section></template>
 <template v-if="tab==='audit' && !loading"><CapabilityAudit :audit="audit?.focused"/><section class="wb-panel"><div class="wb-panel-title"><div><h3>量脉目录审计 {{ audit?.completed || 0 }} / {{ audit?.total || 255 }}</h3><p>{{ audit?.scope }}</p></div><select v-model="auditCategory" aria-label="筛选接口类别"><option value="">全部类别</option><option v-for="(v,k) in audit?.categories || {}" :key="k" :value="k">{{ k }} · {{ v.total }}</option></select><select v-model="auditFilter" aria-label="筛选接口状态"><option value="all">全部状态</option><option value="error">请求失败</option><option value="empty">返回为空</option><option value="ready">返回数据</option><option value="untested">未实测</option></select></div><div class="wb-tags"><span v-for="(v,k) in audit?.counts || {}" :key="k">{{ status(k) }} {{ v }}</span></div><p class="wb-footnote">实测更新 {{ audit?.as_of }} · 样本日期 {{ audit?.sample_date }}；目录样本用于检测连通与响应结构，不代表全部股票或历史字段均可用。历史参数只表示文档可传参，不证明服务端执行了日期过滤。</p>
 <PagedList :items="audited" :reset-key="[day,mode,tab,search,showAll,auditFilter,auditCategory].join('|')" v-slot="{rows: pageRows}"><div class="wb-table-scroll page-scroll"><table class="wb-table"><thead><tr><th>接口</th><th>样本结果</th><th>记录 / 键数</th><th>历史参数</th><th>返回日期范围</th></tr></thead><tbody><tr v-for="r in pageRows" :key="r.api"><td><strong>{{ r.name }}</strong><small>{{ r.api }} · {{ r.category }}</small></td><td><span :class="['wb-status','status-'+r.status]">{{ status(r.status) }}</span><small v-if="r.status==='error'||r.status==='untested'">{{ r.reason }}</small><small v-if="r.http_status">HTTP {{r.http_status}} · 业务码 {{r.code}}</small><small v-if="r.failure_class">分类：{{r.failure_class}}</small><details><summary>请求参数 / 复测记录</summary><small>{{JSON.stringify(r.params)}}</small><small v-for="(a,i) in r.attempts || []" :key="i">前次：{{status(a.status)}} · HTTP {{a.http_status}} · {{JSON.stringify(a.params)}}</small></details></td><td>{{ r.rows_or_keys ?? '—' }}</td><td>{{ r.history_parameters.join(', ') || '无日期参数' }}</td><td>{{ r.first_date || '未识别' }}<small>{{ r.last_date || '' }}</small></td></tr></tbody></table></div></PagedList></section></template>
</template>
<script setup>
import {useArchiveRefresh} from './liveArchiveRefresh.js'
import {pctPoint} from './displayText.js'
import KronosStatus from './KronosStatus.vue'
import {useExperimentalFactor} from "./experimentalFactor.js"
import {sectorTone} from './semanticColors.js'
import EmptyState from './EmptyState.vue'
import PagedList from './PagedList.vue'
import {useWorkbenchContext} from './workbenchContext.js'
import HelpTip from './HelpTip.vue'
import {ref,computed,watch,onScopeDispose} from 'vue'
import axios from 'axios'
import RecentReplay from './RecentReplay.vue'
import CapabilityAudit from './CapabilityAudit.vue'
import LegacyResearch from './LegacyResearch.vue'
import ContextStrategy from './ContextStrategy.vue'
const {readOnly,calendarReady}=useWorkbenchContext()
const props=defineProps({day:String,mode:String,busy:Boolean});defineEmits(['collect','stock'])
const factor=useExperimentalFactor(()=>props.day)
const tab=ref('prepare'),preparation=ref(null),audit=ref(null),study=ref(null),error=ref(''),loading=ref(false),message=ref(''),search=ref(''),auditFilter=ref('all'),auditCategory=ref('');let active
useArchiveRefresh('preparation',()=>({day:props.day}),
  {report:preparation,busy:loading,error},{enabled:()=>tab.value==='prepare' && !props.busy})
const status=s=>({ready:'返回数据',empty:'返回为空',error:'请求失败',untested:'未实测',local:'本地降级'})[s]||s
const money=n=>n==null?'缺失':(n/1e8).toFixed(2)+'亿'
const showAll=ref(false)
const focused=computed(()=>preparation.value?.observation?.rows||[])
const candidates=computed(()=>(showAll.value?preparation.value?.rows||[]:focused.value).filter(r=>`${r.code} ${r.name} ${r.industry}`.includes(search.value.trim())))
const audited=computed(()=>(audit.value?.items||[]).filter(r=>(auditFilter.value==='all'||r.status===auditFilter.value)&&(!auditCategory.value||r.category===auditCategory.value)))
// The full audit and historical study can be large. They are independent
// of the next-session shortlist and only load on their own tabs.
async function load(){
  active?.abort()
  active=null
  loading.value=false
  error.value=''
  if(calendarReady && !calendarReady.value)return
  const source={
    prepare:['preparation',preparation,{day:props.day}],
    audit:['interface-audit',audit],study:['history-study',study],
  }[tab.value]
  if(!source)return
  const [path,destination,params]=source
  const request=active=new AbortController()
  loading.value=true
  try{
    const {data}=await axios.get('/api/workbench/'+path,{params,signal:request.signal,timeout:15000})
    if(!request.signal.aborted)destination.value=data
  }catch{
    if(!request.signal.aborted)error.value='研究数据暂不可用，请刷新重试'
  }finally{
    if(request===active)loading.value=false
  }
}
onScopeDispose(()=>active?.abort())
watch(tab,load)
async function freeze(r){if(readOnly.value)return;try{const res=await axios.post('/api/workbench/preparation/plans',{day:props.day,code:r.code,mode:props.mode,phase:'review',note:'盘后候选；次日竞价及开盘成交条件待确认'});message.value=res.data.message}catch(e){message.value=e.response?.data?.detail || '冻结失败，请重新核对数据'}}
watch(()=>props.day,()=>{preparation.value=null;load()},{immediate:true})
watch(()=>props.busy,(v,old)=>{if(old&&!v)load()})
watch(()=>calendarReady?.value,ready=>{if(ready)load()})
</script>
