<template>
<section class="trend-workspace">
 <div class="trend-title"><div><small>独立日线研究 · {{data?.rules.version||'trend-structure-v1'}}</small><h2>趋势结构工作台</h2><p>观察日线结构与持续性，候选不依赖竞价排行。</p></div><button class="wb-button" :disabled="loading" @click="load(!readOnly)">重新核验</button></div>
 <p v-if="error" class="wb-notice error">{{error}}</p><p v-if="message" class="wb-notice">{{message}}</p>
 <div class="trend-metrics"><article><small>日线截止</small><b>{{data?.cutoff||'待核验'}}</b></article><article><small>结构候选</small><b>{{data?.counts.candidate||0}}</b></article><article><small>数据待补</small><b>{{(data?.counts.missing||0)+(data?.counts.invalid||0)}}</b></article><article><small>自动成交验证</small><b class="research-only">尚未完成</b></article></div>
 <details class="wb-panel trend-rules" :open="page==='strategy'"><summary>独立规则与使用边界</summary><dl v-if="data"><template v-for="(label,key) in ruleLabels" :key="key"><dt>{{label}}</dt><dd>{{data.rules[key]}}</dd></template></dl><p class="wb-footnote">{{data?.note}}</p></details>
 <section class="wb-panel"><div class="trend-toolbar"><div class="wb-mode"><button :class="{active:tab==='candidate'}" @click="tab='candidate'">结构候选</button><button :class="{active:tab==='missing'}" @click="tab='missing'">数据待补</button><button :class="{active:tab==='excluded'}" @click="tab='excluded'">未通过</button></div><input v-model="search" placeholder="代码 / 名称" aria-label="搜索趋势股票"/><button data-action="write" v-if="tab==='missing'" class="wb-button small primary" :disabled="readOnly || busy || !missingCodes.length" :title="readOnly ? '历史记录只读' : undefined" @click="!readOnly && emit('collect','history',missingCodes)">补采前20只日线</button></div>
 <p v-if="loading" class="wb-empty" role="status">正在逐只核验统一日线仓库…</p>
 <EmptyState v-else-if="!filtered.length" compact title="本分类暂无记录。结构未通过或日线未更新时，不生成趋势候选。"/>
 <div v-else class="wb-table-scroll page-scroll"><table class="wb-table"><thead><tr><th>股票</th><th>结构 / 分数</th><th>前复权收盘</th><th>MA20 / MA60</th><th>距MA20</th><th>20日均额</th><th>核验结果</th><th>观察</th></tr></thead><tbody><tr v-for="r in pager.rows" :key="r.code"><td><button class="wb-text-button" @click="emit('stock',r)">{{r.name}}</button><small>{{r.code}}</small></td><td>{{r.pattern||'—'}}<small>{{r.score??'—'}} 分</small></td><td>{{fmt(r.price)}}</td><td>{{fmt(r.ma20)}} / {{fmt(r.ma60)}}</td><td>{{r.bias_pct==null?'—':r.bias_pct+'%'}}</td><td>{{r.amount20==null?'—':(r.amount20/1e8).toFixed(2)+'亿'}}</td><td class="trend-reason" :title="r.reason"><span class="wb-row-ellipsis">{{r.reason}}</span><small v-if="r.latest">最近日线 {{r.latest}}</small></td><td><button data-action="write" v-if="r.state==='candidate'" class="wb-button small primary" :disabled="readOnly" :title="readOnly ? '历史记录只读' : undefined" @click="freeze(r)">冻结观察</button><button v-if="r.signal_date" class="wb-text-button" @click="paths(r)">后续路径</button></td></tr></tbody></table></div>
 <span class="wb-footnote">{{filtered.length}} 条 · 结构评分不是上涨概率</span><PagerBar :pager="pager"/>
 </section>
 <section v-if="pathData" class="wb-panel"><div class="wb-panel-title"><h3>{{pathName}} · 独立趋势价格路径</h3><button class="wb-button small" @click="pathData=null">关闭</button></div><div class="trend-metrics"><article v-for="r in pathData.items" :key="r.sessions"><small>后续 {{r.sessions}} 个交易日 · {{r.date||'日历不足'}}</small><b>{{r.change_pct==null?'未到期 / 缺数据':r.change_pct+'%'}}</b></article></div><p class="wb-footnote">{{pathData.basis}}</p></section>
 <p class="wb-footnote" v-if="page==='replay'">选择一个历史研究日，再点击股票的“后续路径”。这里保留独立趋势统计口径，不混入短线模拟成交。</p>
</section>
</template>
<script setup>
import EmptyState from './EmptyState.vue'
import {usePager} from './pager.js'
import PagerBar from './PagerBar.vue'
import {useWorkbenchContext} from './workbenchContext.js'
import {ref,computed,watch,onUnmounted} from 'vue'
import axios from 'axios'
const {readOnly}=useWorkbenchContext()
const props=defineProps({day:String,page:String,busy:Boolean}),emit=defineEmits(['stock','collect','saved'])
const data=ref(),error=ref(''),message=ref(''),loading=ref(false),tab=ref('candidate'),search=ref(''),pathData=ref(),pathName=ref('')
let seq=0,alive=true,pathSeq=0
const ruleLabels={universe:'候选范围',signal:'结构条件',confirmation:'入场核验',exit:'失效与退出',evaluation:'结果验证'}
const fmt=v=>v==null?'—':Number(v).toFixed(2)
const filtered=computed(()=>(data.value?.rows||[]).filter(r=>(tab.value==='missing'?['missing','invalid'].includes(r.state):r.state===tab.value)&&(!search.value||`${r.code} ${r.name}`.includes(search.value.trim()))))
const pager=usePager(filtered,10,{resetOn:[tab,search,()=>props.day]})
const missingCodes=computed(()=>filtered.value.filter(r=>['missing','invalid'].includes(r.state)).slice(0,20).map(r=>r.code))
async function load(refresh=false){const id=++seq;loading.value=true;error.value='';try{const r=await axios.get('/api/workbench/trend-workspace',{params:{day:props.day,refresh:Boolean(refresh && !readOnly.value)},timeout:90000});if(alive&&id===seq){data.value=r.data;pager.reset()}}catch(e){if(alive&&id===seq)error.value=e.response?.data?.detail||'趋势数据核验失败'}finally{if(alive&&id===seq)loading.value=false}}
async function freeze(r){if(readOnly.value)return;try{message.value=(await axios.post('/api/workbench/trend-plans',{day:props.day,code:r.code})).data.message;emit('saved')}catch(e){message.value=e.response?.data?.detail||'保存失败'}}
async function paths(r){const id=++pathSeq;pathData.value=null;pathName.value=r.name;const through=new Intl.DateTimeFormat('en-CA',{timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit'}).format(new Date());try{const result=await axios.get('/api/workbench/trend-paths/'+r.code,{params:{signal_day:r.signal_date,through}});if(alive&&id===pathSeq)pathData.value=result.data}catch{if(alive&&id===pathSeq)message.value='后续路径读取失败'}}
watch(()=>props.day,()=>{data.value=null;pathData.value=null;++pathSeq;load()},{immediate:true})
watch(()=>props.busy,(v,old)=>{if(old&&!v)load(true)})
onUnmounted(()=>{alive=false;++seq;++pathSeq})
</script>
<style scoped>
.trend-title{display:flex;justify-content:space-between;align-items:center;padding:12px 0}.trend-title small{color:#668194;font-size:12px}.trend-title h2{font-size:20px;margin:5px 0}.trend-title p{font-size:12px;color:#617789;margin:4px 0}.trend-metrics{display:grid;grid-template-columns:repeat(4,1fr);gap:8px;margin:0 0 12px}.trend-metrics article{background:#f1f5f7;border:1px solid #dce5eb;border-radius:8px;padding:12px}.trend-metrics small{display:block;font-size:12px;color:#647989}.trend-metrics b{display:block;font-size:20px;margin-top:7px;color:#305269}.trend-metrics .research-only{font-size:14px;color:#997040}.trend-toolbar{display:flex;gap:12px;align-items:center;flex-wrap:wrap}.trend-toolbar input{border:1px solid #d2dee6;border-radius:6px;padding:7px;background:white;color:#304e62}.trend-reason{max-width:280px;font-size:12px}.trend-rules summary{cursor:pointer;font-size:12px;font-weight:600}.trend-rules dl{display:grid;grid-template-columns:80px 1fr;gap:8px;font-size:12px;line-height:1.6}.trend-rules dt{color:#355c76}.trend-rules dd{margin:0;color:#607686}@media(max-width:800px){.trend-metrics{grid-template-columns:repeat(2,1fr)}}
</style>
