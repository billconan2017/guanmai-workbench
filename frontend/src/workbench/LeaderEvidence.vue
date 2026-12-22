<template>
  <section class="study-card leader-check" aria-label="龙头首阴核验" :aria-busy="busy">
    <header class="study-head">
      <h3>龙头首阴核验</h3>
      <small>{{shortDay(session.day)}} 收盘</small>
      <span v-if="rows.length" class="study-pill study-ok">首阴通过 {{passed}} 只</span>
      <span v-if="report?.status==='partial'" class="study-pill study-warn">部分待核</span>
      <div v-if="excluded.length" class="study-actions" aria-label="首阴核验分组">
        <button :aria-pressed="!showExcluded" @click="showExcluded=false">身份核验 {{rows.length}}</button>
        <button :aria-pressed="showExcluded" @click="showExcluded=true">高板排除 {{excluded.length}}</button>
      </div>
    </header>
    <LoadingSkeleton v-if="busy && !report" label="正在核对行业封板顺序…"/>
    <EmptyState v-else-if="error" compact :title="error"><button class="study-link" @click="reload">重新读取</button></EmptyState>
    <template v-else>
      <p v-if="report?.missing_days?.length || (report?.status==='partial' && report.reason)" class="study-note missing" role="status">
        {{report.reason || '行业证据待核'}}<span v-if="report.missing_days?.length"> · 缺 {{report.missing_days.join('、')}}</span>
      </p>
      <template v-if="showExcluded">
        <p class="study-note">上一交易日高板 · 未取得龙头身份</p>
        <div class="excluded" v-for="s in rejected.rows" :key="s.code">
          <button class="study-cell ticker" :data-code="s.code" @click="open(s,s.day)"><b>{{s.name}}</b><small>{{s.code}} ↗</small></button>
          <strong>{{shortDay(s.day)}} · {{height(s)}}</strong>
          <span>{{s.reason || '排除依据待核'}}</span>
        </div>
        <PagerBar v-if="rejected.pages>1" :pager="rejected"/>
      </template>
      <template v-else-if="rows.length">
        <div class="check-grid">
          <article v-for="s in candidates.rows" :key="s.code+'/'+s.anchor_day+'/'+s.stage">
            <div class="identity">
              <button class="study-cell ticker" :data-code="s.code" @click="open(s,session.day)">
                <b>{{s.name}}</b><small>{{s.code}} ↗</small>
              </button>
              <span class="stage" :data-stage="s.stage">{{s.stage || '待核'}}</span>
            </div>
            <div class="facts"><b>{{s.kind}}</b><span>{{s.industry}}</span><span>{{shortDay(s.anchor_day)}} · {{height(s)}}</span></div>
            <div class="facts">
              <span>首封 <b>{{s.first_at || '待核'}}</b></span>
              <span>随后封板 <b>{{s.followers==null?'待核':s.followers+' 只'}}</b></span>
            </div>
            <details>
              <summary><span>{{s.detail || '查看封板与扩散依据'}}</span><b>依据</b></summary>
              <p>{{s.reason || '封板证据待核'}}</p>
              <button v-for="e in s.evidence" :key="e.day" class="study-cell evidence" @click="open(s,e.day)">
                <b>{{shortDay(e.day)}} ↗</b>
                <span>封稳 {{e.locked_at || '待核'}}</span>
                <span v-if="e.followers?.length">随后 {{e.followers.length}} 只</span>
                <span v-if="e.next_new?.length">隔日新增 {{e.next_new.length}} 只</span>
              </button>
            </details>
          </article>
        </div>
        <PagerBar v-if="candidates.pages>1" :pager="candidates"/>
      </template>
      <EmptyState v-else compact :title="report?.status==='missing'?'首阴资料待核':'当日暂无符合身份条件的股票'"
        :detail="report?.missing_days?.length ? '' : report?.reason"/>
    </template>
  </section>
</template>

<script setup>
import {computed,ref,watch} from 'vue'
import {shortDay,useStudyReport} from './studyViews.js'
import {usePager} from './pager.js'
import PagerBar from './PagerBar.vue'
import LoadingSkeleton from './LoadingSkeleton.vue'
import EmptyState from './EmptyState.vue'

const props=defineProps({session:{type:Object,required:true}})
const emit=defineEmits(['stock'])
// The parent replaces its report on date change and on a manual refresh.
const {report,busy,error,reload}=useStudyReport('leader-first-yin',()=>({day:props.session.day}))
const rows=computed(()=>report.value?.items||[])
const passed=computed(()=>rows.value.filter(r=>r.stage==='首阴通过').length)
const excluded=computed(()=>report.value?.excluded_high||[])
const showExcluded=ref(false)
watch(report,()=>{showExcluded.value=false})
const candidates=usePager(rows,6,{resetOn:[report]})
const rejected=usePager(excluded,6,{resetOn:[report]})
const height=s=>s.height==null?'高度待核':s.height+' 板'
function open(s,day){emit('stock',{code:s.code,name:s.name,day:day||props.session.day})}
</script>

<style scoped>
.leader-check .missing{color:var(--warn);background:var(--warn-soft)}
.check-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,326px),1fr));gap:10px;padding:12px;align-items:start}
.check-grid article{border:1px solid var(--line);border-radius:9px;padding:5px 12px 3px;background:linear-gradient(115deg,var(--surface-2),var(--surface) 75%)}
.identity,.facts,.excluded,.leader-check .ticker,.leader-check .evidence,.leader-check summary{display:flex;align-items:center;flex-wrap:wrap;gap:4px 10px}
.identity,.leader-check summary{justify-content:space-between}
.leader-check .ticker{color:var(--accent);font-size:15px;padding:2px 0;gap:6px}
.leader-check .ticker:hover{color:var(--accent);text-decoration:underline}
.stage{font-size:12px;font-weight:600;color:var(--text-2);background:var(--surface-3);padding:3px 8px;border-radius:6px}
.stage[data-stage="首阴通过"]{color:var(--teal);background:var(--teal-soft)}
.stage[data-stage="持续观察"]{color:var(--accent);background:var(--accent-soft)}
.stage:is([data-stage="待扩散"],[data-stage="行情待核"]){color:var(--warn);background:var(--warn-soft)}
.facts,.excluded,.leader-check details{font-size:13px;color:var(--text-2);overflow-wrap:anywhere}
.facts{margin:5px 0 7px}
.facts b{color:var(--text);font-weight:550}
.facts>b{color:var(--violet)}
.facts>span:last-child{margin-left:auto}
.leader-check details,.excluded,.leader-check .evidence{border-top:1px solid var(--line-soft)}
.leader-check summary{list-style:none;flex-wrap:nowrap;line-height:1.4;padding-block:4px}
.leader-check summary::-webkit-details-marker{display:none}
.leader-check summary b{flex:none;color:var(--accent);font-weight:500}
.leader-check summary b::after{content:' ＋'}
.leader-check details[open] summary b::after{content:' －'}
.leader-check details p{margin:0 0 8px;color:var(--text)}
.leader-check .evidence{padding:6px 0;width:100%;font-size:12px}
.leader-check .evidence b{color:var(--accent)}
.excluded{padding:4px 12px;gap:4px 16px}
.excluded strong{color:var(--violet)}
@media(max-width:600px){
  .check-grid{padding:8px}
  .leader-check .study-actions{flex-basis:100%}
  .excluded>span{flex-basis:100%;padding-bottom:6px}
}
</style>
