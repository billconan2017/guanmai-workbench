<template>
  <section class="study-card concept-trace" aria-label="概念证据">
    <div class="sources">
      <b>{{day}} · 三池 {{report?.pool_size ?? '…'}} 只</b>
      <span v-if="busy">读取当日凭据…</span>
      <button v-else-if="error" class="study-link" @click="reload">{{error}} · 重试</button>
      <template v-else-if="report?.pool_size">
        <button v-for="(title,group) in labels" :key="group" class="scope" :class="group"
          :aria-pressed="opened && scope===group" @click="toggle(group)">{{title}} <strong>{{report.counts[group]}}</strong></button>
        <button class="study-link" @click="toggle('all')">{{opened?'收起明细':'逐股核对'}}</button>
      </template>
      <span v-else>该日未收到股池</span>
    </div>
    <div v-if="opened && report" class="trace-list">
      <div class="study-tools">
        <span>{{labels[scope] || '全部样本'}} · 标签和领涨记录不计入当日成分</span>
        <input v-model.trim="filter" class="study-control" type="search" aria-label="查找概念证据" placeholder="名称、代码或概念">
      </div>
      <div v-for="row in pager.rows" :key="row.code" class="trace-row">
        <button class="study-link" @click="emit('stock',{code:row.code,name:row.name,day})">{{row.name}} <small>{{row.code}}</small></button>
        <details>
          <summary>{{description(row)}}</summary>
          <div v-for="[label,names] in groups(row)" :key="label" class="record"><b>{{label}}</b> {{names.join('、')}}</div>
        </details>
      </div>
      <p v-if="!pager.total" class="study-note">没有匹配记录</p>
      <PagerBar :pager="pager"/>
    </div>
  </section>
</template>
<script setup>
import {ref,watch} from 'vue'
import {useStudyReport} from './studyViews.js'
import {usePager} from './pager.js'
import PagerBar from './PagerBar.vue'

const props=defineProps({day:{type:String,required:true}})
const emit=defineEmits(['stock'])
const labels={direct:'当日成分',hint_only:'仅有线索',unknown:'当日缺证'}
const names={anomaly_popularity_rank:'量脉人气标签',sector_concept_list:'量脉领涨',youzi_sector_fund_concept:'柚子领涨'}
const scope=ref('all'),opened=ref(false),filter=ref('')
const {report,busy,error,reload}=useStudyReport('concept-evidence',()=>({day:props.day}))
const direct=r=>r.lm.length || r.ths.length
const category=r=>direct(r)?'direct':r.hints.length?'hint_only':'unknown'
const description=r=>[labels[category(r)],r.lm.length?'量脉 '+r.lm.length:'',r.ths.length?'同花顺 '+r.ths.length:'',
  r.hints.length?r.hints.slice(0,2).map(h=>h.name).join('、'):'',r.prior.length?'旧版 '+r.prior.length:''].filter(Boolean).join(' · ')
const pager=usePager(()=>report.value?.items,10,{resetOn:[scope,filter,()=>props.day],filter:()=>r=>
  (scope.value==='all'||category(r)===scope.value) && (!filter.value || r.code.includes(filter.value) ||
  r.name.includes(filter.value) || [...r.lm,...r.ths,...r.hints,...r.prior].some(v=>v.name.includes(filter.value)))})
function groups(r){
  const out=new Map()
  for(const [column,label] of [['lm','量脉'],['ths','同花顺'],['hints','当日线索'],['prior','旧版参考']]){
    for(const item of r[column]){
      const title=(names[item.source]||label)+' '+(column==='prior'?item.at.slice(0,10):item.at.slice(11,19))
      if(!out.has(title))out.set(title,[])
      out.get(title).push(item.name)
    }
  }
  if(!out.size)out.set('无可核验记录',[])
  return out
}
function toggle(group){
  opened.value=!opened.value || (group!=='all' && scope.value!==group)
  scope.value=group
  filter.value=''
}
watch(()=>props.day,()=>{opened.value=false;scope.value='all';filter.value=''})
</script>
<style scoped>
.concept-trace .sources{display:flex;align-items:center;flex-wrap:wrap;gap:6px 12px;padding:6px 12px;font-size:13px}
.sources b{font-weight:600}
.sources .scope{font-size:13px;background:var(--surface-2);border:1px solid var(--line);border-radius:8px;color:var(--text-2);padding:4px 10px}
.sources .scope[aria-pressed=true]{border-color:currentColor}
.sources .direct{color:var(--teal);background:var(--teal-soft)}
.sources .hint_only{color:var(--warn);background:var(--warn-soft)}
.sources .study-link{margin-left:auto}
.trace-list{padding:0 12px 8px}
.trace-list .study-tools{justify-content:space-between;font-size:13px;color:var(--text-2)}
.trace-row{padding:4px 0;display:grid;grid-template-columns:minmax(146px,18%) minmax(0,1fr);align-items:baseline;border-top:1px solid var(--line-soft);font-size:13px}
.trace-row button{text-align:left}
.trace-row small{font-size:12px;color:var(--text-2)}
.trace-row summary{cursor:pointer;line-height:1.6;padding-block:8px}
.record{color:var(--text-2);line-height:1.7;margin-block:5px;overflow-wrap:anywhere}
.record b{color:var(--text);margin-right:8px}
@media(max-width:650px){.trace-row{grid-template-columns:1fr}.trace-row summary{padding:4px}.trace-list input{width:100%}}
</style>
