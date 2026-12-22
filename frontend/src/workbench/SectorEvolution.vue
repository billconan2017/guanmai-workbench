<template>
  <section class="study-view evolution" aria-label="板块历史演化">
    <div class="study-tools">
      <div class="study-actions" aria-label="板块类型">
        <button v-for="(label,id) in kinds" :key="id" :aria-pressed="category===id" @click="category=id">{{label}}</button>
      </div>
      <div class="study-actions" aria-label="交易日窗口">
        <button v-for="n in [5,10,20]" :key="n" :aria-pressed="period===n" @click="period=n">{{n}} 日</button>
      </div>
      <input class="study-control" type="search" v-model.trim="filter" placeholder="搜索当前与近期热门" aria-label="搜索板块">
    </div>
    <template v-if="category==='concept'">
      <div class="study-tools source-pick">
        <div class="study-actions" aria-label="概念成分来源">
          <button v-for="(title,id) in sources" :key="id" :aria-pressed="source===id" @click="source=id">{{title}}</button>
        </div>
        <span>{{source==='concept_prior'?'旧成分与当日股池对照，不计当日核验':'仅按当日收到的成分排名，各来源独立计算'}}</span>
      </div>
      <ConceptEvidence :day="pointDay" @stock="emit('stock',$event)"/>
    </template>
    <LoadingSkeleton v-if="busy" label="正在读取历史排名…"/>
    <EmptyState v-else-if="!report?.items.length" :title="error || '所选日期暂无可核验的板块排名'" :detail="report?.gaps.join(' · ')">
      <button v-if="category==='concept' && source!=='concept_prior' && !error" class="study-link"
        @click="source='concept_prior'">查看旧版成分对照</button>
      <button class="study-link" @click="reload">重新读取</button>
    </EmptyState>
    <template v-else>
      <div class="study-columns">
        <section ref="matrix" class="study-card">
          <div class="study-head">
            <h3>每日排名</h3>
            <span class="study-pill">{{report.covered_days}} 日有榜</span>
            <small>{{report.rank_by}} · 越深越靠前</small>
          </div>
          <div ref="scroll" class="matrix-scroll" tabindex="0" aria-label="历史排名，点日期格查看当日样本">
            <div class="rank-row dates" :style="grid">
              <span>板块<small>{{kind==='auction'?'成分可核板块':kind==='concept_prior'?'旧版覆盖':'股池匹配率'}}</small></span>
              <button v-for="c in coverage" :key="c.day" type="button" :class="{partial:c.partial}"
                :aria-pressed="pointDay===c.day" :title="[c.day,c.label,c.text,c.note].filter(Boolean).join(' · ')"
                @click="pick(row,c.day)">{{shortDay(c.day).replace('-','/')}}<small>{{c.compact}}</small></button>
            </div>
            <div class="rank-row" v-for="r in pager.rows" :key="r.key" :style="grid" :class="{picked:r.key===key}">
              <button class="study-cell sector-name" :title="r.name" :aria-pressed="key===r.key" @click="pick(r,pointDay)">{{r.name}}</button>
              <button v-for="(rank,i) in r.history" :key="report.days[i]" class="rank-cell" :class="rankTone(rank)"
                :title="r.name+' · '+report.days[i]+' · '+(rank?'第 '+rank+' 名':report.missing_days.includes(report.days[i])?'缺榜':'未上榜')"
                :aria-pressed="key===r.key && pointDay===report.days[i]" @click="pick(r,report.days[i])">{{rank ?? (report.missing_days.includes(report.days[i])?'缺':'·')}}</button>
            </div>
          </div>
          <p v-if="!pager.total" class="study-pad">没有匹配的板块</p>
          <PagerBar :pager="pager"/>
          <div class="study-note">
            三池为涨停、炸板、强势股去重。格内「·」未上榜，「缺」无榜。
            <details><summary>成员可核验 {{report.sample_days}} 日 · 有资金样本 {{report.flow_available_days}} 日</summary>
              {{report.scope}} · {{report.gaps.join(' · ') || '每日按当时收录的样本计算'}}
            </details>
          </div>
        </section>
        <section ref="detail" class="study-card evolution-detail" aria-live="polite">
          <div class="study-head">
            <h3>{{row?.name || '当日覆盖'}}</h3><span class="study-pill">{{pointDay}}</span>
            <button class="study-link to-grid" @click="focusBlock(matrix)">返回排名 ↑</button>
          </div>
          <div v-if="coverageDay" class="day-sample" :class="{partial:coverageDay.partial}">
            <span>{{coverageDay.label}}</span><strong>{{coverageDay.text}}</strong>
            <small v-if="coverageDay.note">{{coverageDay.note}}</small>
          </div>
          <div v-if="!row" class="study-pad">请选择板块</div>
          <LoadingSkeleton v-else-if="loadingPoint" label="正在读取当日成员…"/>
          <div v-else-if="pointError" class="study-pad">{{pointError}} <button class="study-link" @click="retryPoint">重试</button></div>
          <div v-else-if="!point?.rank" class="study-pad">{{point?.status==='missing'?'当日无榜单':'当日未上榜'}} · {{pointDay}}</div>
          <template v-else>
            <dl class="study-stats">
              <div><dt>当日排名</dt><dd>#{{point.rank}} <small v-if="point.rank_delta" :class="tone(point.rank_delta)">{{point.rank_delta>0?'↑':'↓'}}{{Math.abs(point.rank_delta)}}</small></dd></div>
              <div><dt>{{kind==='auction'?'竞价涨幅':'样本涨幅中位数'}}</dt><dd :class="tone(point.change_pct)">{{signed(point.change_pct,'%')}}</dd></div>
              <div><dt>样本成交额</dt><dd>{{amount(point.turnover)}}</dd></div>
              <div><dt>涨停 / 炸板</dt><dd>{{point.limit_up??'待核'}} / {{point.broken??'待核'}}</dd></div>
            </dl>
            <div class="study-note signals">
              <span class="study-pill">截至 {{shortDay(pointDay)}} · 前十 {{run.appearances}} / {{run.observed}} 日</span>
              <span v-if="run.streak" class="study-pill study-ok">连续 {{run.streak}} 日</span>
              <span v-if="point.status==='partial' && point.count" class="study-pill study-warn">{{category==='concept'?'样本未齐':'股池不全'}}</span>
              <span class="study-pill study-warn" v-for="s in point.signals" :key="s">{{s}}</span>
            </div>
            <div v-if="point.ladder" class="ladder">
              <span v-for="(n,i) in point.ladder" :key="i">{{['首板','二板','三板','四板+'][i]}} <b>{{n}}</b></span>
            </div>
            <div v-if="point.flow_count" class="study-note">
              {{point.flow_at?.slice(11,19)}} · {{point.flow_count}} 只资金净额
              <b :class="tone(point.net_inflow)">{{amount(point.net_inflow,true)}}</b> · 收件 {{stamp(point.flow_received_at)}}
            </div>
            <template v-if="point.leaders.length">
              <div class="study-head"><h3>当日代表股</h3><small>本板块{{kind==='auction'?'交集':'样本'}} {{point.count}} 只 · 上涨 {{money(point.up_pct)}}{{point.up_pct!=null?'%':''}}</small></div>
              <button class="study-cell leader" v-for="s in point.leaders" :key="s.code" @click="emit('stock',{code:s.code,name:s.name,day:point.day})">
                <span><b>{{s.name}}</b> <small>{{s.code}}</small></span>
                <small>{{s.broken?'炸板':s.limit_height?s.limit_height+' 板':''}}</small>
                <b :class="tone(s.change_pct)">{{signed(s.change_pct,'%')}}</b>
                <span>{{amount(s.turnover)}}</span>
              </button>
            </template>
            <p v-else class="study-note">{{point.membership_at && point.pool_size?'本板块与当日股池无交集':'当日成分或股池待核验'}}</p>
            <p class="study-note" v-if="point.received_at"><template v-if="kind==='concept_prior'">旧成分最晚更新 {{point.membership_at?.slice(0,10)}} · 股池 {{stamp(point.pool_at)}}</template><template v-else>榜单收件 {{stamp(point.received_at)}}</template><template v-if="kind==='auction' && point.pool_at"> · 股池收件 {{stamp(point.pool_at)}}</template></p>
          </template>
        </section>
      </div>
    </template>
  </section>
</template>

<script setup>
import {useArchiveRefresh} from './liveArchiveRefresh.js'
import {computed,nextTick,ref,watch} from 'vue'
import {amount,money,rankTone,shortDay,signed,stamp,tone,useStudyReport} from './studyViews.js'
import {dailyCoverage,rankRun} from './sectorCoverage.js'
import ConceptEvidence from './ConceptEvidence.vue'
import PagerBar from './PagerBar.vue'
import {usePager} from './pager.js'
import LoadingSkeleton from './LoadingSkeleton.vue'
import EmptyState from './EmptyState.vue'

const props=defineProps({day:{type:String,required:true}})
const emit=defineEmits(['stock'])
const kinds={industry:'行业',concept:'概念',auction:'竞价板块'}
const category=ref('industry'),source=ref('concept')
const sources={concept:'量脉当日',concept_ths:'同花顺当日',concept_prior:'旧版对照'}
const kind=computed(()=>category.value==='concept'?source.value:category.value)
watch(kind,()=>{filter.value='';choice.value='';clicked.value=''})
const period=ref(10),filter=ref(''),choice=ref(''),clicked=ref('')
const matrix=ref(null),detail=ref(null),scroll=ref(null)
const params=()=>({day:props.day,kind:kind.value,window:period.value})
const {report,busy,error,reload}=useStudyReport('sector-evolution',params)
const pager=usePager(()=>report.value?.items,10,{
  resetOn:[()=>props.day,kind,period,filter],filter:()=>r=>r.name.includes(filter.value)||r.key.includes(filter.value),
})
const row=computed(()=>pager.rows.find(r=>r.key===choice.value) || pager.rows[0])
const key=computed(()=>row.value?.key)
const pointDay=computed(()=>clicked.value || report.value?.days.at(-1) || props.day)
const coverage=computed(()=>report.value?.days.map(d=>dailyCoverage(report.value,d)) || [])
const coverageDay=computed(()=>coverage.value.find(c=>c.day===pointDay.value))
const run=computed(()=>rankRun(report.value,row.value,pointDay.value))
const {report:extra,busy:loadingPoint,error:pointError,reload:retryPoint}=useStudyReport('sector-evolution',
  ()=>key.value && report.value?.selected?.key!==key.value ? {...params(),key:key.value} : null)
useArchiveRefresh('sector-evolution',()=>({...params(),...(key.value?{key:key.value}:{})}),
  {report,busy,error},{enabled:()=>!loadingPoint.value && (!clicked.value || clicked.value===props.day)})
const point=computed(()=>{
  const selected=key.value===report.value?.selected?.key?report.value?.selected:extra.value?.selected
  return selected?.key===key.value ? selected?.points.find(p=>p.day===pointDay.value):null
})
const grid=computed(()=>({gridTemplateColumns:'minmax(98px,1.9fr) repeat('+report.value.days.length+',minmax(39px,1fr))'}))
watch(report,async(r,prev)=>{
  if(r && prev?.day===r.day)return
  clicked.value=choice.value=''
  await nextTick()
  if(scroll.value)scroll.value.scrollLeft=scroll.value.scrollWidth
})
function focusBlock(el){
  if(el && matchMedia('(max-width:1130px)').matches)el.scrollIntoView({block:'start'})
}
function pick(r,d){choice.value=r?.key || '';clicked.value=d;focusBlock(detail.value)}
</script>

<style scoped>
.evolution{--study:var(--violet);--study-wash:var(--violet-soft);grid-column:1/-1;width:100%;grid-template-columns:minmax(0,1fr)}
.source-pick span{font-size:13px;color:var(--text-2)}
.evolution .study-card{scroll-margin-top:135px}
.matrix-scroll{overflow-x:auto;margin-inline:8px;padding-block:4px;scrollbar-width:thin;scrollbar-color:var(--text-3) var(--surface-2)}
.rank-row{display:grid;gap:3px;align-items:center;padding-block:2px}
.rank-row.dates{font-size:12px;color:var(--text-2);text-align:center}
.rank-row.dates button{font:inherit;line-height:1.5;padding:4px 0;border:0;border-radius:6px;background:transparent;color:inherit;cursor:pointer}
.rank-row.dates button:hover,.rank-row.dates button[aria-pressed=true]{background:var(--study-wash);color:var(--study);font-weight:650}
.rank-row.dates small{display:block;color:var(--teal);font-size:12px}
.rank-row.dates span small{color:var(--text-2)}
.rank-row.dates .partial small{color:var(--warn)}
.day-sample{display:flex;align-items:center;flex-wrap:wrap;gap:4px 8px;padding:8px 12px;background:var(--teal-soft);font-size:13px}
.day-sample strong{color:var(--teal)}
.day-sample.partial{background:var(--warn-soft)}
.day-sample.partial strong{color:var(--warn)}
.rank-row>*:first-child{position:sticky;left:0;z-index:1;background:var(--surface);box-shadow:4px 0 0 var(--surface)}
.rank-row .sector-name{text-align:left;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;padding:5px 8px;min-height:36px;font-size:13px;border-radius:6px}
.rank-row.picked .sector-name{color:var(--study);background:var(--surface-2);font-weight:650}
.rank-row .rank-cell{font-size:13px;font-weight:560;border:none;padding:0;border-radius:5px;min-height:36px;color:var(--text);background:var(--surface-2);cursor:pointer}
.rank-row .rank-first{background:#6348ce;color:#fff}
.rank-row .rank-leading{background:color-mix(in srgb,var(--study) 70%,var(--surface));color:var(--text)}
.rank-row .rank-high{background:color-mix(in srgb,var(--study) 44%,var(--surface))}
.rank-row .rank-top{background:var(--study-wash);color:var(--study)}
.rank-row .rank-absent{color:var(--text-3);background:transparent}
.rank-row .rank-cell:hover,.rank-row .rank-cell[aria-pressed=true]{box-shadow:inset 0 0 0 2px var(--accent)}
.evolution-detail .study-stats{--n:2}
.evolution-detail .study-stats>div{padding:10px 12px}
.ladder,.signals{display:flex;align-items:center;flex-wrap:wrap;gap:6px}
.ladder{padding:8px 12px;font-size:13px;color:var(--text-2);justify-content:space-between;background:var(--surface-2)}
.ladder b{color:var(--up)}
.leader{width:100%;min-height:45px;display:grid;grid-template-columns:1.45fr .55fr .85fr 1fr;align-items:center;gap:5px;padding:6px 12px;border-bottom:1px solid var(--line-soft);font-size:13px}
.leader>*:nth-last-child(-n+2){text-align:right}
.leader span:first-child{display:flex;gap:2px 6px;flex-wrap:wrap;align-items:center}
@media(min-width:1131px){.to-grid{display:none}}
@media(max-width:500px){.evolution .study-control{width:100%}.leader{padding-inline:7px;font-size:12px}}
</style>
