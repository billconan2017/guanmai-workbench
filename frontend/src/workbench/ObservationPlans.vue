<template>
 <section class="wb-panel observation-plans">
  <div class="plans-toolbar"><div><h3>观察清单 <span>{{pager.total}} 条</span></h3><small>{{uniqueStocks}}只股票 · 报价对照 {{day}}</small></div><div class="plans-filters"><input v-model="query" type="search" aria-label="搜索观察股票" placeholder="代码 / 名称 / 备注"/><select v-model="dateFilter" aria-label="观察日期"><option value="">全部日期</option><option v-for="d in dates" :key="d" :value="d">{{d}}</option></select><select v-model="phase" aria-label="观察阶段"><option value="">全部阶段</option><option value="pre">竞价</option><option value="live">盘中</option><option value="review">盘后</option></select><select v-model="order" aria-label="观察排序"><option value="recent">最近保存</option><option value="gain">涨幅优先</option><option value="loss">跌幅优先</option></select><button class="wb-button small" @click="$emit('refresh')">刷新</button></div></div>
  <KronosStatus :factor="factor" scope="plans"/>
  <div ref="tableWrap" class="plans-table-wrap page-scroll"><table class="plans-table"><thead><tr><th>股票</th><th>观察日期 / 阶段</th><th class="numeric">冻结价</th><th class="numeric">对照价</th><th class="numeric">价格变化</th><th class="numeric">评分</th><th title="报价对照日的离线五日预测">实验因子</th><th>操作</th></tr></thead><tbody><template v-for="p in pager.rows" :key="p.id"><tr :class="{expanded:expanded===p.id}"><td><button class="plan-stock" @click="$emit('stock',p.code)"><b>{{p.name}}</b><small>{{p.code}}</small></button></td><td><span>{{p.trade_date}}</span><small>{{phaseLabel(p.phase)}} · {{p.mode==='short'?'短线':'趋势'}}</small></td><td data-label="冻结价" class="numeric">{{price(p.reference_price)}}</td><td data-label="对照价" class="numeric">{{price(p.current_price)}}</td><td data-label="价格变化" :class="['numeric',tone(p.change_since_saved)]"><b>{{pct(p.change_since_saved)}}</b></td><td data-label="评分" class="numeric">{{p.evidence?.row?.score??'—'}}</td><td data-label="实验因子" :title="factor.title(p.code)">{{factor(p.code)}}</td><td><div class="plan-actions"><button @click="$emit('stock',p.code)">走势</button><button :aria-expanded="expanded===p.id" :aria-label="p.name+'计划详情'" @click="expanded=expanded===p.id?null:p.id">{{expanded===p.id?'收起':'详情'}}</button></div></td></tr><tr v-if="expanded===p.id" class="plan-detail"><td colspan="8"><div class="plan-detail-grid"><div><span>观察理由</span><p>{{p.note||'未填写观察理由'}}</p></div><div><span>计划时间</span><p v-if="p.evidence?.window">计划买入 {{p.evidence.window.buy_date||'待确认'}} · 最早卖出 {{p.evidence.window.earliest_sell_date||'待确认'}}</p><p v-else>观察记录，尚无明确买卖日期</p><small>{{p.evidence?.reconstruction?'事后整理的备选记录':'保存当时的观察依据'}} · 不代表成交</small></div><div><span>报价时间</span><p>源行情 {{p.current_source_at||'暂无有效对照行情'}}</p><small>保存 {{time(p.created_at)}} · 评估 {{p.evaluation_date||day}}</small></div></div></td></tr></template><tr v-if="!pager.total"><td colspan="8" class="plans-empty"><EmptyState compact :title="plans.length?'没有匹配的计划，请调整筛选。':'暂无观察计划，可在标的工作台添加。'"/></td></tr></tbody></table></div>
  <div class="plans-footer"><span>冻结报价与所选日期行情对照 · 未计交易费用，非账户收益</span><PagerBar :pager="pager"/></div>
 </section>
</template>
<script setup>
import KronosStatus from './KronosStatus.vue'
import {useExperimentalFactor} from "./experimentalFactor.js"
import EmptyState from './EmptyState.vue'
import {usePager} from './pager.js'
import PagerBar from './PagerBar.vue'
import {ref,computed,watch,nextTick} from 'vue'
const props=defineProps({plans:{type:Array,default:()=>[]},day:String});defineEmits(['refresh','stock'])
const factor=useExperimentalFactor(()=>props.day)
const tableWrap=ref(null)
const resetScroll=()=>nextTick(()=>{if(tableWrap.value)tableWrap.value.scrollTop=0})
const query=ref(''),dateFilter=ref(''),phase=ref(''),order=ref('recent'),expanded=ref(null)
const dates=computed(()=>[...new Set(props.plans.map(p=>p.trade_date))].sort().reverse())
const matchPlan=computed(()=>{
 const text=query.value.trim().toLowerCase(), date=dateFilter.value, stage=phase.value
 return p=>(!text || (p.name+' '+p.code+' '+(p.note||'')).toLowerCase().includes(text)) &&
   (!date || p.trade_date===date) && (!stage || p.phase===stage)
})
const comparePlans=computed(()=>{
 const key=order.value
 return (a,b)=>{
   if(key==='recent')return String(b.created_at||'').localeCompare(String(a.created_at||''))
   if(a.change_since_saved==null)return b.change_since_saved==null?0:1
   if(b.change_since_saved==null)return -1
   return key==='gain'?b.change_since_saved-a.change_since_saved:a.change_since_saved-b.change_since_saved
 }
})
const pager=usePager(()=>props.plans,10,{
 filter:()=>matchPlan.value,sort:()=>comparePlans.value,resetOn:[()=>props.day],
})
const uniqueStocks=computed(()=>new Set(props.plans.filter(matchPlan.value).map(p=>p.code)).size)
watch([query,dateFilter,phase,order,()=>pager.page,()=>pager.size],()=>{expanded.value=null;resetScroll()})
const phaseLabel=p=>({pre:'竞价',live:'盘中',review:'盘后'}[p]||p)
const price=v=>v==null?'—':Number(v).toFixed(2),pct=v=>v==null?'—':(v>0?'+':'')+Number(v).toFixed(2)+'%',tone=v=>v>0?'wb-up':v<0?'wb-down':''
const time=v=>v?new Intl.DateTimeFormat('zh-CN',{timeZone:'Asia/Shanghai',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit'}).format(new Date(v)):'—'
</script>
<style scoped>
.observation-plans{padding:12px!important}.plans-toolbar{display:flex;justify-content:space-between;align-items:center;gap:12px;margin-bottom:12px}.plans-toolbar h3{margin:0 0 4px;font-size:15px}.plans-toolbar h3 span{font-size:12px;font-weight:400;color:#62768b;margin-left:8px}.plans-toolbar small{color:#62768b}.plans-filters{display:flex;align-items:center;gap:6px;flex-wrap:wrap}.plans-filters input,.plans-filters select,.plans-footer select{border:1px solid #c9d4df;border-radius:4px;background:#f5f8fb;color:#344f69;padding:6px 8px;font-size:12px}.plans-filters input{width:180px}.plans-table-wrap{max-height:65vh;overflow:auto;border:1px solid #d5dfe7;border-radius:5px}.plans-table{width:100%;border-collapse:separate;border-spacing:0;font-size:12px;min-width:690px;font-variant-numeric:tabular-nums}.plans-table th{position:sticky;top:0;z-index:1;text-align:left;background:#e8eef4;color:#536c83;font-size:12px;font-weight:600;padding:9px 12px;border-bottom:1px solid #cdd8e2;white-space:nowrap}.plans-table td{padding:6px 12px;border-bottom:1px solid #dfe6ec;color:#354d63;background:#f5f8fa;white-space:nowrap;height:44px}.plans-table tr:nth-child(even)>td{background:#edf2f6}.plans-table tbody tr:hover>td,.plans-table tr.expanded>td{background:#e6eff7}.plans-table td>small{display:block;margin-top:3px;color:#6b7e8e;font-size:12px}.plans-table .numeric{text-align:right}.plans-table td.wb-up{color:#ba4651}.plans-table td.wb-down{color:#287c68}.plan-stock{display:grid;gap:3px;text-align:left;background:none;border:0;padding:0;color:#294966}.plan-stock b{font-size:12px;font-weight:600}.plan-stock small{color:#6b7e8e;font-size:12px}.plan-stock:hover b{text-decoration:underline}.plan-actions{display:flex;gap:5px}.plan-actions button,.plans-footer button{font-size:12px;border:1px solid #c5d3df;border-radius:4px;padding:4px 7px;background:#f4f7fa;color:#3c6588}.plans-table .plan-detail td{white-space:normal;background:#eaf0f5;padding:12px 16px}.plan-detail-grid{display:grid;grid-template-columns:1.2fr 1fr 1fr;gap:20px;line-height:1.6}.plan-detail-grid span{font-size:12px;color:#61788d}.plan-detail-grid p{margin:4px 0;font-size:12px;overflow-wrap:anywhere}.plan-detail-grid small{color:#687e90}.plans-footer{display:flex;justify-content:space-between;align-items:center;gap:12px;padding-top:10px;color:#677d90;font-size:12px}.plans-footer>div{display:flex;gap:8px;align-items:center;white-space:nowrap}.plans-footer select{padding:4px;font-size:12px}.plans-footer button{font-size:16px;line-height:18px;padding:1px 8px}.plans-table .plans-empty{text-align:center;height:90px;color:#687f91}@media(max-width:1050px){.plans-toolbar{align-items:flex-start;flex-direction:column}.plans-filters{width:100%}.plans-footer{flex-wrap:wrap}}@media(max-width:650px){.plan-detail-grid{grid-template-columns:1fr;gap:8px}.plans-filters input{width:100%}.plans-filters select{flex:1}.plans-table th,.plans-table td{padding-left:8px;padding-right:8px}}
</style>
