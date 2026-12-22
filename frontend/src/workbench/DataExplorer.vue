<template>
<section class="wb-panel data-explorer">
 <div class="wb-panel-title"><div><h3>{{ stockCode ? '个股行情与研究' : '量脉数据中心' }} <small>{{ stockCode || `${catalog?.total ?? '—'} 个可查询接口` }}</small></h3><p>{{ stockCode ? '价格、逐笔、资金与因子 · 按需查询' : '可查询接口与停用记录' }}</p></div><button class="wb-button small" :disabled="catalogLoading" @click="loadCatalog">{{ catalogLoading ? '读取目录中…' : stockCode && !catalog ? '查看研究数据' : '刷新目录' }}</button></div>
 <p v-if="error" class="wb-notice error">{{ error }}</p>
 <p v-if="!stockCode && catalog?.audit_as_of" class="wb-footnote">全目录核验 {{catalog.audit_completed}} / {{catalog.audit_total}} 项 · {{catalog.audit_as_of.slice(0,16).replace('T',' ')}}</p>
 <details v-if="!stockCode && catalog?.active_run?.running" class="audit-disabled"><summary>本轮实测 {{catalog.active_run.completed}} / {{catalog.active_run.total}} 项 · {{catalog.active_run.as_of?.slice(11,19)||'等待首项回执'}}</summary>
  <ul aria-label="本轮最近核验"><li v-for="r in catalog.active_run.latest" :key="r.api"><b>{{r.name || r.api}}</b><span>{{label(r.status)}} · {{r.rows_or_keys}} · {{r.tested_at?.slice(11,19)}}</span></li></ul>
 </details>
 <details v-if="!stockCode && catalog?.without_sample?.length" class="audit-disabled"><summary>暂无样本 · {{catalog.without_sample.length}} 项</summary>
  <ul><li v-for="r in catalog.without_sample" :key="r.api"><b>{{r.name}} · {{r.api}}</b><span>{{r.reason}} · {{r.tested_at?.slice(0,19).replace('T',' ') || '未采集'}}</span></li></ul>
 </details>
 <details v-if="!stockCode && (catalog?.disabled?.length || catalog?.disabled_variants?.length)" class="audit-disabled">
  <summary>停用与受限 · {{catalog.disabled?.length||0}} 个接口 / {{catalog.disabled_variants?.length||0}} 种调用</summary>
  <ul><li v-for="r in [...(catalog.disabled||[]),...(catalog.disabled_variants||[])]" :key="r.api+(r.variant||'')"><b>{{r.api}}{{r.variant?' · '+r.variant:''}}</b><span>已停用 · {{r.reason}}</span><small v-if="r.tested_at">核验 {{r.tested_at.slice(0,19).replace('T',' ')}}{{r.code?' · 返回码 '+r.code:''}}</small></li></ul>
 </details>
 <div v-if="stockCode" class="wb-mode"><button v-for="tab in stockTabs" :key="tab" :class="{active:catalog && stockTab===tab}" @click="openStockTab(tab)">{{tab}}</button></div>
 <div v-if="!stockCode" class="wb-tags"><span v-for="(n,s) in catalog?.counts || {}" :key="s">{{ label(s) }} {{ n }}</span></div>
 <details v-if="!stockCode && catalog?.local_datasets?.length" class="local-datasets"><summary>本地数据仓库 · {{inventorySummary}}</summary>
  <ul aria-label="本地数据集"><li v-for="d in catalog.local_datasets" :key="d.dataset"><b>{{datasetName(d.dataset)}}</b><span>{{d.snapshot_status==='missing' || d.snapshot_status==='unreadable' ? d.reason : label(d.status)}} · {{d.local_rows==null?'—':d.local_rows.toLocaleString('zh-CN')}} 行 · 最新 {{d.last_local_at?.slice(0,16).replace('T',' ') || '—'}}{{d.window?.length?` · 覆盖 ${d.window[0]} → ${d.window[1]}`:''}}{{d.codes?` · ${d.codes} 只`:''}}</span></li></ul>
 </details>
 <nav v-if="!stockCode" class="wb-mode workflow-tabs" aria-label="按用途选择数据"><button v-for="w in workflowNames" :key="w" :aria-pressed="workflow===w" :class="{active:workflow===w}" @click="workflow=w">{{w}}</button></nav>
 <div v-if="!stockCode || catalog" class="data-picker">
  <input v-if="!stockCode" v-model="search" aria-label="搜索接口" placeholder="搜索：因子、龙虎榜、资金…"/>
  <select v-if="!stockCode" v-model="tier" aria-label="数据用途层级"><option v-for="t in tiers" :key="t">{{t}}</option></select>
  <select v-if="!stockCode" v-model="category" aria-label="接口分类"><option value="">全部分类</option><option v-for="c in categories" :key="c">{{ c }}</option></select>
  <select v-model="api" aria-label="选择数据接口"><option v-for="item in filtered" :key="item.api" :value="item.api">{{ item.name }} · {{ item.audit.verified_zero ? '已发布0只' : label(item.audit.status) }}</option></select>
 </div>
 <EmptyState v-if="catalog&&!filtered.length" compact title="当前筛选没有匹配接口"/>
 <template v-if="selected">
  <div class="wb-panel-title"><span><b>{{ selected.tier }}</b> · {{ selected.purpose }}</span><a v-if="selected.doc" :href="selected.doc" target="_blank" rel="noopener noreferrer">接口说明 ↗</a><small v-else-if="selected.compatibility">本机实测兼容接口</small></div>
  <p class="wb-footnote">{{ selected.policy }} · {{ selected.availability }}</p>
  <p v-if="day" class="wb-footnote">{{dayContext}}</p>
  <p class="wb-footnote">{{ selected.timing }} · {{selected.audit.status==='historical' ? '既往样本' : '最近样本'}}：{{ selected.audit.verified_zero ? '已发布0只' : label(selected.audit.status) }} {{ selected.audit.tested_at || '' }} · {{ samplePeriod(selected.audit) }} <span v-if="selected.audit.code"> · HTTP {{ selected.audit.http_status || '—' }} / 返回码 {{ selected.audit.code }}</span></p>
  <p v-if="selected.probe?.date_basis==='live_sample' && selected.probe?.date_check==='other_dates'" class="wb-notice">本轮实测返回旧行情 · 源日期 {{selected.probe.last_date}} · 检查日期 {{selected.probe.comparison_date}}</p>
  <p v-if="selected.other_sample_attempt" class="wb-footnote">另一次实测 · {{samplePeriod(selected.other_sample_attempt)}} · {{label(selected.other_sample_attempt.status)}}<span v-if="selected.other_sample_attempt.code"> · {{selected.other_sample_attempt.http_status ? 'HTTP '+selected.other_sample_attempt.http_status+' / ' : ''}}{{selected.other_sample_attempt.code}}</span></p>
  <p v-if="selected.recent_collection" class="wb-footnote">最近一次请求 {{label(selected.recent_collection.status)}} · {{selected.recent_collection.tested_at?.slice(0,16).replace('T',' ')}}<span v-if="selected.recent_collection.code"> · {{selected.recent_collection.http_status ? 'HTTP '+selected.recent_collection.http_status+' / ' : ''}}{{selected.recent_collection.code}}</span></p>
  <p v-if="selected.audit.status==='historical' && selected.verified_history" class="wb-footnote">核验参数 {{JSON.stringify(selected.verified_history.params)}}<span v-if="selected.verified_history.origin==='audit_measurement'"> · 旧测量 {{selected.verified_history.rows_or_keys}} {{selected.verified_history.count_kind==='legacy_measurement'?'项':'条'}}，原始明细留存须另行核对</span></p>
  <ApiProbeSample v-if="!stockCode && !selected.compatibility" :api="selected.api" :name="selected.name" :fields="selected.fields"/>
  <div class="data-params"><label v-for="p in selected.params" :key="p.name">{{ p.name }}{{ p.required?' *':'' }}
   <select v-if="p.enum?.length" @change="parametersChanged" :disabled="lockedParam(p.name)" v-model="params[p.name]" :aria-label="p.name"><option v-if="!p.required" value="">不传</option><option v-for="e in p.enum" :key="e" :value="e">{{ e }}</option></select>
   <input v-else @input="parametersChanged" :disabled="lockedParam(p.name)" v-model="params[p.name]" :aria-label="p.name" :placeholder="p.required?'必填':'可选'" :title="p.description"/>
  </label></div>
  <div class="wb-inline"><button data-action="write" class="wb-button primary" :disabled="readOnly || busy" :title="readOnly ? '历史记录只读' : undefined" @click="query(true)">{{ busy?'查询中…':'采集查询' }}</button><button class="wb-button" :disabled="busy || !canRead" @click="query(false)">读取本地明细</button><span v-if="result" :class="['wb-status','status-'+result.status]">{{ result.receipt_origin==='research_observation' ? '当日留存' : result.receipt_origin && result.status==='local' ? '本地已核验' : result.status==='untested'?'尚无收件':label(result.status) }} · {{ result.total_rows }} 条</span></div>
  <p v-if="result" class="wb-footnote"><span v-if="result.fetched_live">实时拉取 · {{result.received_at?.slice(11,19)}} · </span>{{ result.message || result.reason }} · 来源 {{ result.source_api || result.api }} · {{result.source_date_basis || '源日期'}} {{ result.first_date || (result.receipt_origin && result.requested_date) || '未识别' }}{{ result.last_date && result.last_date!==result.first_date?' — '+result.last_date:'' }} · 采集 {{ result.fetched_at || '—' }}{{ result.cache_hit?' · 命中缓存':'' }}</p>
  <p v-if="result?.last_attempt && !['ready','local'].includes(result.last_attempt.state)" class="wb-notice">最近尝试 {{result.last_attempt.at?.slice(11,19)}} · {{attemptName(result.last_attempt.state)}}{{result.last_attempt.code?' · '+result.last_attempt.code:''}}{{result.last_attempt.remote_calls===0?' · 未向上游发出请求':''}}</p>
  <p v-for="w in result?.warnings || []" :key="w" class="wb-notice">{{ w }}</p>
  <p v-if="result?.truncated" class="wb-notice">响应超过展示上限，仅展示部分数据；请缩小参数范围。</p>
  <section v-if="highlights" class="stock-highlights" aria-label="个股关键数据">
    <header>{{highlights.kind}} {{highlights.at}}<span v-if="highlights.period"> · 报告期 {{highlights.period}}</span></header>
    <dl><div v-for="m in highlights.fields" :key="m.key"><dt>{{m.label}}</dt><dd>{{display(m.value)}}</dd></div></dl>
  </section>
  <div v-if="book" class="data-depth">
    <header><b>五档盘口</b><time>{{single.t||'报价时间未返回'}}</time></header>
    <table><thead><tr><th>档位</th><th>买价</th><th>委买量</th><th>卖价</th><th>委卖量</th></tr></thead>
     <tbody><tr v-for="(level,i) in book" :key="i"><td>{{i+1}}</td><td class="wb-up">{{level.bid}}</td><td>{{level.bidSize}}</td><td class="wb-down">{{level.ask}}</td><td>{{level.askSize}}</td></tr></tbody>
    </table>
  </div>
  <PagedList v-else-if="single" :items="Object.entries(single)" :size="6" :reset-key="api" v-slot="{rows}"><div class="data-values"><article v-for="[k,v] in rows" :key="k"><span :title="selected.fields[k] || k">{{ selected.fields[k] || k }}</span><strong :title="display(v)">{{ display(v) }}</strong><small>{{ k }}</small></article></div></PagedList>
  <div v-else-if="result?.rows?.length" class="wb-table-scroll"><table class="wb-table"><thead><tr><th v-for="k in columns" :key="k" :title="selected.fields[k]">{{ selected.fields[k] || k }}<small v-if="selected.fields[k]">{{ k }}</small></th></tr></thead><tbody><tr v-for="(row,i) in pager.rows" :key="pager.offset+i"><td v-for="k in columns" :key="k" :title="display(row[k])">{{ display(row[k]) }}</td></tr></tbody></table></div>
  <PagerBar :pager="pager"/>
  <details v-if="result?.rows?.length"><summary>展开嵌套数据 / 原始字段</summary><pre class="data-json">{{ JSON.stringify(result.raw_factors || pager.rows,null,2) }}</pre></details>
  <p class="wb-footnote">数据以接口返回日期为准，不回填历史信号；缺失值显示“缺失”，不当作0。各分类可按需查询，港股、基金及可转债不会混入A股选股。</p>
 </template>
</section>
</template>
<script setup>
import ApiProbeSample from './ApiProbeSample.vue'
import PagedList from './PagedList.vue'
import EmptyState from './EmptyState.vue'
import {usePager} from './pager.js'
import PagerBar from './PagerBar.vue'
import {useWorkbenchContext} from './workbenchContext.js'
import {ref,computed,watch,onMounted,onUnmounted} from 'vue'
import axios from 'axios'
import {stockEndpoints,stockTabs,defaultQuery,bookLevels,workflowNames,inWorkflow,researchHighlights} from './stockDataDirectory.js'
const {readOnly}=useWorkbenchContext()
const props=defineProps({stockCode:String,day:String,initialApi:String})
const stockTab=ref('盘口与分时')
const tiers=['短线核心','复盘补充','个股研究','备用重复','非A股常用','全部可用'];const tier=ref('全部可用')
const workflow=ref(props.initialApi?'全部接口':'盘前竞价')
const attemptName=s=>({local_limited:'本地额度已满',rate_limited:'上游限流',limited:'限流（来源待核）',rejected:'参数或权限被拒绝',error:'请求失败',empty:'返回为空'})[s]||s
const catalog=ref(null),category=ref(''),search=ref(''),api=ref(props.initialApi || (props.stockCode ? 'market_quote':'auction_morning_grab_amount')),params=ref({}),result=ref(null),busy=ref(false),error=ref('');let seq=0
const label=s=>({ready:'返回数据',empty:'返回为空',partial:'部分可用',error:'调用失败',local:'备用源返回',historical:'历史样本有数据',missing:'尚无数据',measuring:'统计中',unreadable:'不可读',stale:'待刷新',untested:'未实测'}[s]||'未实测')
const inventorySummary=computed(()=>{
 const rows=catalog.value?.local_datasets || []
 const snapshot=rows[0]
 if(!snapshot?.checked_at)return snapshot?.reason || '等待夜间盘点'
 const count=rows.filter(row=>['ready','partial'].includes(row.measured_status||row.status)).length
 const time=snapshot.checked_at.slice(0,16).replace('T',' ')
 return `${count} / ${rows.length} 项有统计 · ${time} 盘点${snapshot.snapshot_status==='stale'?' · 待更新':''}`
})
const datasetName=n=>({daily_unified:'日线统一仓（前复权）',history_index:'历史源索引',wb_market_minute:'市场分钟证据（PG）',minutes_market:'市场分钟归档',tick_minutes:'逐笔合成分钟',chart_1m:'个股1分钟仓',chart_5m:'个股5分钟仓',chart_60m:'个股60分钟仓',warehouse_import:'网盘→仓库导入',candidate_1m_revisions:'1分钟校准候选',archived_1m_revisions:'1分钟校准归档',tick_pulses:'逐笔脉冲'}[n]||n)
function samplePeriod(row) {
 const p=row.params||{}
 if (p.year && p.quarter) return `报告期 ${p.year} 年第 ${p.quarter} 季度`
 const date=p.date || p.tradeDate || p.trade_date || p.endDate || row.last_date || row.sample_date
 return date ? `业务日期 ${date}` : '业务日期待核'
}
const categories=computed(()=>[...new Set((catalog.value?.items||[]).map(x=>x.category))])
const filtered=computed(()=>{
 const items=catalog.value?.items||[]
 if(props.stockCode)return stockEndpoints(items,props.stockCode,stockTab.value)
 return items.filter(x=>inWorkflow(x.api,workflow.value)&&(tier.value==='全部可用'||x.tier===tier.value)&&(!category.value||x.category===category.value)&&`${x.api} ${x.name}`.toLowerCase().includes(search.value.trim().toLowerCase()))
})
const selected=computed(()=>filtered.value.find(x=>x.api===api.value))
const endFields=['trade_date','tradeDate','date','endDate','et']
const dateFields=[...endFields,'startDate','st']
const lockedParam=name=>(readOnly.value && dateFields.includes(name)) || (!!props.stockCode && ['code','ts_code','stock_code','full_code'].includes(name))
function parametersChanged(){seq++;busy.value=false;result.value=null;error.value='';pager.reset()}
const bounded=computed(()=>selected.value?.params.some(p=>endFields.includes(p.name)))
const canRead=computed(()=>!!selected.value)
const dayContext=computed(()=>bounded.value ? '查询截止日 '+props.day : readOnly.value ? '仅查询 '+props.day+' 当日留存的本地收件' : '此接口按供应商最新时点查询')
const highlights=computed(()=>props.stockCode && researchHighlights(api.value,result.value?.rows,props.day))
const columns=computed(()=>[...new Set((result.value?.rows||[]).flatMap(r=>Object.keys(r)))].slice(0,24))
const pager=usePager(()=>result.value?.rows,10,{resetOn:[api,()=>props.day]})
const single=computed(()=>result.value?.rows?.length===1?result.value.rows[0]:null)
const book=computed(()=>['market_five','market_bj_five','market_kc_five','market_hk_five'].includes(selected.value?.api)?bookLevels(single.value):null)
const display=v=>v==null||v===''?'缺失':typeof v==='number'?(v!==0&&Math.abs(v)<0.0001?v.toPrecision(4):v.toLocaleString('zh-CN',{maximumFractionDigits:4})):typeof v==='object'?JSON.stringify(v):String(v)
const catalogLoading=ref(false)
let catalogRequest
function openStockTab(tab){
 stockTab.value=tab
 if(!catalog.value)loadCatalog()
}
async function loadCatalog(){
 if(catalogRequest)return
 const controller=new AbortController()
 catalogRequest=controller
 catalogLoading.value=true
 try{
  const response=await axios.get('/api/workbench/data-catalog',{signal:controller.signal,timeout:15000})
  if(controller.signal.aborted)return
  catalog.value=response.data
  error.value=''
  if(props.initialApi && !catalog.value.items.some(x=>x.api===props.initialApi)) error.value='此收件的原始接口未开放独立查询'
 }catch{if(!controller.signal.aborted)error.value='接口目录读取失败'}
 finally{catalogRequest=null;catalogLoading.value=false}
}
watch(workflow,()=>{tier.value='全部可用';category.value='';search.value=''})
watch(filtered,items=>{
 if(items.some(x=>x.api===api.value))return
 if(props.initialApi && api.value===props.initialApi && !catalog.value?.items.some(x=>x.api===props.initialApi)){
  api.value=''
  return
 }
 api.value=items[0]?.api||''
})
watch([selected,()=>props.stockCode,()=>props.day],()=>{
 seq++;result.value=null;busy.value=false
 params.value=selected.value?defaultQuery(selected.value,props.stockCode,props.day):{}
 if(selected.value && canRead.value)query(false)
})
async function query(refresh){if(!canRead.value || (refresh && readOnly.value))return;const id=++seq;busy.value=true;error.value='';result.value=null;pager.reset();try{const r=await axios.post('/api/workbench/data-query',{api:api.value,symbol:props.stockCode && api.value==='lhb_daily'?props.stockCode:undefined,context_day:props.day,params:Object.fromEntries(Object.entries(params.value).filter(([,v])=>v!==''&&v!=null)),refresh});if(id===seq)result.value=r.data}catch(e){if(id===seq)error.value=typeof e.response?.data?.detail==='string'?e.response.data.detail:'查询失败，请核对参数或稍后重试'}finally{if(id===seq)busy.value=false}}
let auditTimer
onMounted(()=>{
 if(props.stockCode)return
 loadCatalog()
 auditTimer=setInterval(async()=>{
   if(document.hidden || !catalog.value?.active_run?.running)return
   try{
    const {data}=await axios.get('/api/workbench/interface-audit',{params:{progress_only:true}})
    if(!data.active_run && catalog.value?.active_run?.running)await loadCatalog()
    else if(catalog.value)catalog.value.active_run=data.active_run
   }catch{}
 },30000)
})
onUnmounted(()=>{clearInterval(auditTimer);catalogRequest?.abort();seq++})
</script>
<style scoped>
.data-picker,.data-params{display:flex;flex-wrap:wrap;gap:8px;margin:12px 0}.data-picker select{max-width:100%;flex:1;min-width:180px}.data-params label{display:grid;gap:4px;font-size:12px;max-width:220px}.data-params input{width:100%;box-sizing:border-box}.data-values{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:1px;background:var(--line);border:1px solid var(--line);margin-top:12px}.data-values article{display:grid;gap:5px;padding:10px;background:var(--surface-2);min-width:0}.data-values span,.data-values small{font-size:12px;color:var(--text-2);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.data-values strong{font-size:16px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.data-json{max-height:360px;overflow:auto;font-size:12px;white-space:pre-wrap;word-break:break-all}.wb-table td{max-width:240px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.data-depth{max-width:650px;margin-top:12px;font-size:13px;font-variant-numeric:tabular-nums}.data-depth header{display:flex;justify-content:space-between;gap:8px;padding:4px}.data-depth time{color:var(--text-2)}.data-depth table{width:100%;border-collapse:collapse}.data-depth td,.data-depth th{text-align:right;border-bottom:1px solid var(--line);padding:4px 8px}.data-depth th{color:var(--text-2);font-weight:500;background:var(--surface-2)}.data-depth td:first-child,.data-depth th:first-child{text-align:left}
</style>

<style scoped>
.stock-highlights{background:var(--surface-2);border:1px solid var(--line);border-radius:10px;padding:12px;margin:8px 0}.stock-highlights header,.stock-highlights dt{font-size:13px;color:var(--text-2)}.stock-highlights dl{display:flex;flex-wrap:wrap;gap:12px 24px;margin:8px 0 0}.stock-highlights dd{margin:2px 0 0;color:var(--text);font-size:17px;font-variant-numeric:tabular-nums}.audit-disabled summary{color:var(--warn);cursor:pointer}.audit-disabled ul{list-style:none;padding:0}.audit-disabled li{display:grid;gap:4px;padding:8px 0;border-bottom:1px solid var(--line-soft);overflow-wrap:anywhere}.audit-disabled small{color:var(--text-2)}
</style>
