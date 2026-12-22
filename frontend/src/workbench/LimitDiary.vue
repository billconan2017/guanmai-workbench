<template>
  <section class="study-view limit-diary" aria-label="涨停日记">
    <div class="study-tools">
      <div class="study-actions">
        <button v-if="panel!=='cycle'" class="study-link" @click="emit('panel','cycle')">情绪周期 ↗</button>
        <span class="study-pill">{{day}}</span>
        <small v-if="today">{{today.final?'收盘':'暂列'}} · 收件 {{today.received_at?.slice(11,19) || '待核'}}</small>
      </div>
      <div class="study-actions" aria-label="日记时间范围">
        <template v-if="panel!=='ladder'">
          <button v-for="n in [5,10,20]" :key="n" :aria-pressed="span===n" @click="span=n">{{n}} 日</button>
        </template>
        <button v-if="panel==='hotspots'" class="study-link" @click="emit('open','sector','evolution')">板块演化 ↗</button>
        <button :disabled="busy" @click="reload">{{busy?'读取中':'刷新'}}</button>
      </div>
    </div>
    <FuyaoPanel v-if="panel==='cycle'" :day="day" page="diary" @stock="open"/>
    <LoadingSkeleton v-if="busy && !report" label="读取本地涨停池与历史收件…"/>
    <EmptyState v-else-if="error || !today || report.status==='missing'" :title="error || report?.reason || '所选日期无涨停记录'"/>
    <template v-else>
      <section v-if="panel==='cycle'" class="study-card diary-headline">
        <div class="pulse" :data-phase="today.phase">
          <span>市场情绪 · 涨停池</span>
          <strong>{{today.phase}} <small v-if="today.percentile!=null">历史分位 {{today.percentile}}</small></strong>
          <small>{{today.phase_reason}}</small>
        </div>
        <button v-for="tile in metrics" :key="tile.name" class="study-cell metric" :style="{color:tile.ink}"
          :disabled="!tile.dest" @click="choose(tile.dest)">
          <span>{{tile.name}}</span>
          <b>{{tile.value}}</b>
          <small>{{tile.caption}}</small>
        </button>
      </section>
      <section v-if="panel==='cycle'" class="study-card">
        <div class="study-head">
          <h3>情绪变化</h3>
          <div class="study-actions" aria-label="历史走势指标">
            <button v-for="(label,key) in chartFields" :key="key" :aria-pressed="chart===key" @click="chart=key">{{label}}</button>
          </div>
          <button class="study-link" @click="emit('open','sector','evolution')">板块演化 ↗</button>
        </div>
        <div class="pulse-history" ref="strip">
          <button v-for="d in report.history" :key="d.day" :title="historyTitle(d)" class="study-cell session-day"
            :aria-pressed="day===d.day" :data-phase="d.phase" :data-day="d.day" @click="emit('date',d.day)">
            <span>{{d.phase}}</span>
            <div><i :style="{height:relativeWidth(d[chart],high)}"></i></div>
            <b>{{formatPoint(d[chart])}}</b>
            <small>{{shortDay(d.day)}}</small>
          </button>
        </div>
      </section>
      <section v-if="panel==='cycle'" class="study-card shortcuts">
        <button class="study-cell" @click="emit('panel','leaders')">
          <small>市场最高板 ↗</small>
          <b v-if="report.leaders.length">{{today.height}} 板 · {{report.leaders[0].name}} <small>{{report.leaders[0].code}}{{report.leaders.length>1?' 等 '+report.leaders.length+' 只':''}}</small></b>
          <b v-else>待核</b>
        </button>
        <button class="study-cell" @click="emit('panel','hotspots')">
          <small>涨停最多的行业 ↗</small>
          <b>{{hotLabel}}</b>
        </button>
        <button v-for="g in report.promotions.slice(0,2)" :key="g.label" class="study-cell" @click="choose('promotion',g.label)">
          <small>昨日 {{g.label}} ↗</small><b>{{percent(g.rate,g.eligible===0?'无样本':'待核')}} <small v-if="g.eligible">{{g.advanced??'待核'}} / {{g.eligible}}</small></b>
        </button>
      </section>
      <div v-if="panel==='ladder'" class="study-tools">
        <div class="study-actions" aria-label="涨停研究视图">
          <button v-for="(title,k) in tabs" :key="k" :aria-pressed="tab===k" @click="choose(k)">{{title}}</button>
        </div>
        <button v-if="report.leaders.length" class="study-link daily-leader" @click="emit('panel','leaders')">最高 {{today.height}} 板 · {{report.leaders[0].name}}{{report.leaders.length>1?' 等 '+report.leaders.length+' 只':''}} ↗</button>
      </div>
      <DiaryLeaders v-if="panel==='leaders'" :report="report" @date="emit('date',$event)" @stock="open"/>
      <div v-else-if="panel==='ladder'||panel==='hotspots'" class="study-columns diary-split">
        <section class="study-card" ref="master">
          <template v-if="tab==='sectors'">
            <div class="study-head"><h3>行业涨停家数</h3><small>昨日 → 今日 · 仅当日分类</small></div>
            <div class="study-actions trend-filter">
              <button v-for="s in trends" :key="s" :aria-pressed="filter===s" @click="filter=s;active=''">{{s}}</button>
            </div>
            <button v-for="g in sectorPager.rows" :key="g.name" class="study-cell industry-row"
              :aria-pressed="sector?.name===g.name" @click="select(g.name)">
              <span><b>{{g.name}}</b><small>{{g.streak==null?'持续待核':g.streak?'连续 '+g.streak+' 日':'今日未封板'}}</small></span>
              <span class="spark" :title="historyLabel(g)"><i v-for="(n,i) in g.history" :key="i" :class="{unknown:n==null,zero:n===0}" :style="{height:n?relativeWidth(n,maxSector):'2px'}"></i></span>
              <span>{{g.previous??'待核'}} → <b>{{g.count}}</b></span>
              <span class="trend" :class="tone(g.delta)">{{g.trend}}</span>
            </button>
            <PagerBar :pager="sectorPager"/>
            <p v-if="!sectorPager.total" class="study-note">没有匹配的行业样本</p>
          </template>
          <template v-else-if="tab==='promotion'">
            <div class="study-head"><h3>昨日梯队 → 今日晋级</h3><small>{{shortDay(today.previous_day)}} → {{shortDay(day)}}</small></div>
            <button v-for="g in report.promotions" class="study-cell stage-row" :key="g.label" :disabled="!g.eligible"
              :aria-pressed="promotion?.label===g.label" @click="select(g.label)">
              <b>{{g.label}}</b>
              <span class="track"><i :style="{width:relativeWidth(g.rate,100)}"></i></span>
              <span>{{g.eligible==null?'待核':g.eligible?(g.advanced??'待核')+' / '+g.eligible:'无样本'}}</span>
              <b>{{percent(g.rate,g.eligible===0?'':'待核')}}</b>
            </button>
            <p class="study-note">分母取昨日同一梯队，七板及以上合并。未晋级仅代表未连续封板。</p>
          </template>
          <template v-else>
            <div class="study-head"><h3>{{tab==='broken'?'炸板分布':'连板梯队'}}</h3><small>{{tab==='broken'?'分组可能重叠':(today.consecutive??'待核')+' 只连板'}}</small></div>
            <button v-for="g in levels" class="study-cell stage-row ladder-row" :key="g.label"
              :aria-pressed="level?.label===g.label" @click="select(g.label)">
              <b>{{g.label}}</b><span class="track"><i :style="{width:relativeWidth(g.count,levelMax)}"></i></span>
              <small>{{g.stocks[0]?.name}}</small><b>{{g.count==null?'待核':g.count+' 只'}}</b>
            </button>
          </template>
        </section>
        <section class="study-card diary-detail" ref="detail">
          <div class="study-head">
            <h3>{{heading}}</h3>
            <span class="study-pill">{{stocks.length}} 只</span>
            <button class="study-link back" @click="focus(master)">返回 ↑</button>
            <small>{{shortDay(stocks[0]?.day||day)}} 行情</small>
          </div>
          <div v-if="tab==='promotion' && promotion" class="study-actions promotion-groups">
            <button v-for="(v,k) in groups" :key="k" :aria-pressed="cohort===k" :disabled="!promotion[k]?.length && k==='unverified'" @click="cohort=k">{{v}} {{promotion[k].length}}</button>
          </div>
          <div class="study-note sector-counts" v-if="tab==='sectors' && sector">
            <span>新增 <b>{{sector.new_count??'待核'}}</b></span><span>延续 <b>{{sector.retained??'待核'}}</b></span>
            <span>首板 <b>{{sector.first??'待核'}}</b></span><span>炸板 <b>{{sector.broken??'待核'}}</b></span>
          </div>
          <div v-if="tab==='sectors' && sector" class="pulse-history industry-history" :aria-label="sector.name+'涨停家数'" ref="strip">
            <button v-for="(n,i) in sector.history" :key="report.history[i].day" class="study-cell session-day" :data-day="report.history[i].day"
              :data-phase="report.history[i].phase" :aria-pressed="day===report.history[i].day" @click="emit('date', report.history[i].day)">
              <div><i :style="{height:relativeWidth(n,sectorHigh)}"></i></div>
              <b>{{n??'待核'}}</b>
              <small>{{shortDay(report.history[i].day)}}</small>
            </button>
          </div>
          <p class="study-note" v-if="tab==='promotion' && cohort==='missed'">以下为昨日行情，点击查看昨日分时。</p>
          <div class="ticker-row columns" v-if="stocks.length"><span>股票 / 行业</span><span>{{tab==='broken'?'开板':'连板'}}</span><span>{{tab==='broken'?'首封':'首封 / 末封'}}</span><span>涨跌幅</span><span>成交额</span></div>
          <button class="study-cell ticker-row" v-for="s in stockPager.rows" :key="s.code" :data-code="s.code" @click="open(s)">
            <span><b>{{s.name}}</b> <small>{{s.code}}</small><small class="industry">{{s.industry||'行业待核'}}</small></span>
            <b>{{tab==='broken'?(s.open_count==null?'待核':s.open_count+'次'):s.height==null?'待核':s.height+'板'}}</b>
            <span>{{s.first_at?.slice(0,5)||'待核'}}<small v-if="tab!=='broken'" class="industry">{{s.last_at?.slice(0,5)||'待核'}}</small></span>
            <span :class="tone(s.change_pct)">{{signed(s.change_pct,'%')}}</span><span>{{amount(s.turnover)}}</span>
          </button>
          <PagerBar v-if="stockPager.pages>1" :pager="stockPager"/>
          <p v-if="!stocks.length" class="study-pad">{{emptyText}}</p>
        </section>
      </div>
      <section v-else class="study-card notes">
        <div class="study-head">
          <h3>博主观察 · 淘股吧</h3><small>韭菜抄家</small>
          <div class="study-actions" aria-label="观点可见时点">
            <button v-for="item in report.notes.windows" :key="item.key" :aria-pressed="noteKey===item.key" @click="noteKey=item.key">{{item.label}}</button>
          </div>
          <small>截至 {{stamp(notes?.cutoff)}} · 近 72 小时</small>
        </div>
        <article v-for="item in notes?.items" :key="item.url" class="note-line">
          <div><a :href="item.url" target="_blank" rel="noopener noreferrer">{{item.title}} ↗</a>
            <small>发布 {{stamp(item.published_at)}} · 版本收件 {{stamp(item.observed_at)}} {{item.short?'· 短摘':''}}</small>
          </div>
          <div class="study-actions">
            <span class="study-pill" v-for="t in item.themes" :key="t">{{t}}</span>
            <button class="study-link" v-for="s in item.stocks" :key="s.code" @click="open(s)">{{s.name}} {{s.code}} · 提及 {{s.mentions}} 次 ↗</button>
          </div>
        </article>
        <p class="study-note" v-if="report.notes.reason || !notes?.items.length">{{report.notes.reason || '该时点没有可核验的近期观点'}}</p>
        <p class="study-note">仅按已收版本统计正文提及。与当日涨停股的关联为盘后对照，不代表作者看好。</p>
      </section>
      <details class="study-note" :open="today.gaps?.length>0">
        <summary>计算口径与缺口 · {{report.gaps.length}} 项待核</summary>
        <p v-for="gap in report.gaps" :key="gap">{{gap}}</p>
        <p v-for="rule in report.method" :key="rule">{{rule}}</p>
      </details>
    </template>
  </section>
</template>
<script setup>
import FuyaoPanel from './FuyaoPanel.vue'
import {useArchiveRefresh} from './liveArchiveRefresh.js'
import {computed,nextTick,ref,watch} from 'vue'
import {amount,maxAbs,relativeWidth,shortDay,signed,stamp,tone,useStudyReport} from './studyViews.js'
import {usePager} from './pager.js'
import LoadingSkeleton from './LoadingSkeleton.vue'
import EmptyState from './EmptyState.vue'
import PagerBar from './PagerBar.vue'
import DiaryLeaders from './DiaryLeaders.vue'

const props=defineProps({day:{type:String,required:true},panel:{type:String,required:true}})
const emit=defineEmits(['date','stock','open','panel'])
const span=ref(10),chart=ref('limit_up'),ladderView=ref('promotion'),cohort=ref('stocks')
const noteKey=ref('latest'),filter=ref('全部'),active=ref('')
const detail=ref(null),master=ref(null),strip=ref(null)
const tabs={promotion:'晋级率',ladder:'连板梯队',broken:'炸板复盘'}
const tab=computed(()=>props.panel==='hotspots'?'sectors':ladderView.value)
const chartFields={limit_up:'涨停家数',promotion_rate:'晋级率',seal_rate:'封板率',height:'最高板'}
const groups={stocks:'晋级',missed:'未晋级',unverified:'待核'}
const params=()=>({day:props.day,window:span.value})
const {report,busy,error,reload}=useStudyReport('limit-diary',params)
useArchiveRefresh('limit-diary',params,{report,busy,error})
const today=computed(()=>report.value?.today)
const notes=computed(()=>report.value?.notes.windows.find(r=>r.key===noteKey.value))
const percent=(v,empty='待核')=>Number.isFinite(v)?v.toFixed(2)+'%':empty
const formatPoint=v=>chart.value.endsWith('rate')?percent(v):v??'待核'
const high=computed(()=>maxAbs(report.value?.history||[],chart.value))
const historyTitle=d=>d.day+' · '+[d.phase,chartFields[chart.value],formatPoint(d[chart.value]),d.phase_reason].join(' ')
const metrics=computed(()=>{
  const d=today.value
  return [
    {name:'涨停',value:d.limit_up??'待核',caption:'首板 '+(d.first??'待核'),ink:'var(--up)',dest:'all'},
    {name:'炸板',value:d.broken??'待核',caption:'封板 '+percent(d.seal_rate),ink:'var(--warn)',dest:'broken'},
    {name:'连板',value:d.consecutive??'待核',caption:'最高 '+(d.height??'待核')+' 板',ink:'var(--violet)',dest:'ladder'},
    {name:'昨日晋级',value:percent(d.promotion_rate),caption:d.eligible? (d.advanced??'待核')+' / '+d.eligible+' 只':'样本待核',ink:'var(--teal)',dest:'promotion'}
  ]
})
const levels=computed(()=>{
  const r=report.value
  if(!r)return []
  if(tab.value!=='broken'){
    return [...r.ladder,{label:'全部涨停',count:r.today?.limit_up,stocks:r.ladder.flatMap(g=>g.stocks)}]
  }
  const rows=r.broken_stocks
  const cases=[
    ['全部炸板',rows],
    ['昨日涨停',rows.filter(s=>s.previous_height>0)],
    ['多次开板',rows.filter(s=>s.open_count>=2)],
    ['10点前首封',rows.filter(s=>s.first_at && s.first_at<'10:00:00')],
    ['午后首封',rows.filter(s=>s.first_at>='13:00:00')]
  ]
  return cases.map(([label,stocks],i)=>({label,stocks,count:r.today?.broken==null?null:
    i===1 && r.today?.eligible==null?null:stocks.length}))
})
const level=computed(()=>levels.value.find(g=>g.label===active.value)||levels.value[0])
const levelMax=computed(()=>maxAbs(levels.value,'count'))
const promotion=computed(()=>{
  const r=report.value?.promotions||[]
  return r.find(x=>x.label===active.value)||r.find(x=>x.eligible)
})
const trends=computed(()=>['全部',...new Set(report.value?.sectors.map(g=>g.trend)||[])])
const maxSector=computed(()=>Math.max(1,...(report.value?.sectors||[]).flatMap(g=>g.history.map(v=>v??0))))
const historyLabel=g=>g.history.map((n,i)=>shortDay(report.value.history[i]?.day)+' '+(n??'缺')).join(' · ')
const sectorPager=usePager(()=>report.value?.sectors,8,{resetOn:[filter,span],filter:()=>r=>filter.value==='全部'||r.trend===filter.value})
const sector=computed(()=>sectorPager.rows.find(g=>g.name===active.value)||sectorPager.rows[0])
const sectorHigh=computed(()=>Math.max(1,...(sector.value?.history||[]).map(x=>x??0)))
const hotLabel=computed(()=>{
  const sectors=report.value?.sectors||[]
  if(!sectors[0]?.count || sectors.some(s=>s.name==='行业未核' && s.count))return '行业待核'
  const leading=sectors.filter(s=>s.count===sectors[0].count)
  return leading.slice(0,2).map(s=>s.name).join('、')+(leading.length>2?' 等':'')+' · '+sectors[0].count+' 只'
})
const heading=computed(()=>tab.value==='sectors'?sector.value?.name:tab.value==='promotion'?promotion.value?.label || '晋级待核':level.value?.label)
const stocks=computed(()=>{
  if(tab.value==='promotion')return promotion.value?.[cohort.value]||[]
  if(tab.value==='sectors')return sector.value?.stocks||[]
  return level.value?.stocks||[]
})
const emptyText=computed(()=>{
  if(tab.value==='promotion' && promotion.value?.rate===0 && cohort.value==='stocks')return '昨日该梯队今日无人晋级'
  if(tab.value==='sectors' && sector.value?.count===0)return '今日该行业没有涨停股'
  return '当前分组无可展示样本'
})
const stockPager=usePager(stocks,8,{resetOn:[heading,tab,cohort]})
watch([report,()=>props.panel],async([r,panel],[prev,old])=>{
  if(!trends.value.includes(filter.value))filter.value='全部'
  if(r && prev?.day===r.day && panel===old)return
  await nextTick()
  if(strip.value)strip.value.scrollLeft=strip.value.scrollWidth
})
function open(s){emit('stock',{code:s.code,name:s.name,day:s.day||props.day})}
watch(()=>props.panel,()=>{
  active.value=''
  cohort.value='stocks'
  filter.value='全部'
  ladderView.value='promotion'
  sectorPager.reset()
  stockPager.reset()
})
async function choose(k,label=''){
  if(k==='leaders')return emit('panel','leaders')
  if(props.panel!=='ladder'){
    emit('panel','ladder')
    await nextTick()
  }
  ladderView.value=k==='all'?'ladder':k
  active.value=k==='all'?'全部涨停':label
  cohort.value='stocks'
  stockPager.reset()
}
function select(key){
  active.value=key;cohort.value='stocks';focus(detail.value)
}
function focus(el){
  if(el && matchMedia('(max-width:1050px)').matches)el.scrollIntoView({block:'start'})
}
</script>
<style scoped>
.limit-diary{--study:var(--violet);--study-wash:var(--violet-soft);grid-template-columns:minmax(0,1fr)}
.diary-headline{display:grid;grid-template-columns:minmax(236px,1.7fr) repeat(4,minmax(0,1fr));align-items:stretch}
.pulse,.metric{display:grid;gap:4px;align-content:center;padding:12px 16px;border-right:1px solid var(--line-soft)}
.pulse{background:linear-gradient(110deg,var(--wash),var(--surface))}
.pulse b,.metric b,.pulse strong{font-size:23px;letter-spacing:-.02em}
.metric>span,.pulse>span{color:var(--text-2);font-size:13px}
.pulse strong{color:var(--ink)}
.metric:last-child{border-right:0}
.limit-diary [data-phase]{--ink:var(--info);--wash:var(--info-soft)}
.limit-diary [data-phase="高潮"]{--ink:var(--up);--wash:var(--up-soft)}
.limit-diary [data-phase="升温"]{--ink:var(--up);--wash:var(--up-soft)}
.limit-diary [data-phase="退潮"]{--ink:var(--down);--wash:var(--down-soft)}
.limit-diary [data-phase="分歧"]{--ink:var(--warn);--wash:var(--warn-soft)}
.limit-diary [data-phase="待核"]{--ink:var(--text-2);--wash:var(--surface-2)}
.shortcuts{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:1px;background:var(--line-soft)}
.limit-diary .shortcuts button{display:grid;align-content:center;gap:4px;background:var(--surface);padding:10px 14px}
.limit-diary .shortcuts button:hover{background:var(--study-wash)}
.shortcuts b{font-size:16px}
.shortcuts small{font-weight:400}
.industry-history{border-bottom:1px solid var(--line-soft)}
.industry-history .session-day{flex-basis:52px}
.pulse-history{display:flex;overflow-x:auto;gap:4px;padding:8px;scrollbar-width:thin}
.session-day{display:grid;align-items:center;gap:4px;justify-items:center;flex:1 0 63px;padding:6px 4px;border-radius:7px;font-size:12px}
.session-day>span{color:var(--ink);background:var(--wash);padding:2px 7px;border-radius:4px}
.session-day>div{width:100%;height:38px;display:flex;align-items:flex-end;justify-content:center;background:linear-gradient(to bottom,transparent 96%,var(--line-soft) 96%)}
.session-day i{display:block;width:min(44%,32px);background:var(--ink);border-radius:3px 3px 0 0}
.limit-diary .session-day[aria-pressed=true]{box-shadow:inset 0 0 0 1px var(--study)}
.limit-diary .diary-split{grid-template-columns:minmax(0,1fr) minmax(0,1.48fr)}
.diary-split .study-card{scroll-margin-top:145px}
.stage-row,.industry-row{display:grid;width:100%;grid-template-columns:1.45fr 1fr 1fr .9fr;align-items:center;gap:6px;padding:8px 12px;font-size:13px;min-height:46px;border-bottom:1px solid var(--line-soft)}
.stage-row>:nth-child(n+3),.industry-row>:nth-child(n+3){text-align:right}
.stage-row .track{height:7px;background:var(--surface-3);border-radius:5px}
.stage-row i{display:block;height:100%;background:var(--teal);border-radius:5px}
.ladder-row i{background:var(--violet)}
.industry-row small,.ticker-row .industry,.note-line small{display:block}
.spark{display:flex;gap:2px;align-items:end;height:25px}
.spark i{flex:1;background:var(--up);border-radius:2px;min-height:4px}
.spark i:is(.zero,.unknown){min-height:0}
.spark i.zero{background:var(--line)}
.spark i.unknown{background:transparent;border-bottom:1px dotted var(--line)}
.trend{font-weight:650}
.promotion-groups,.trend-filter,.sector-counts{padding:6px 10px}
.sector-counts{display:flex;gap:8px 18px;flex-wrap:wrap;background:var(--surface-2);font-size:13px}
.ticker-row{display:grid;grid-template-columns:1.55fr .62fr .75fr .85fr 1fr;width:100%;align-items:center;gap:6px;text-align:right;font-size:13px;padding:6px 12px;border-bottom:1px solid var(--line-soft)}
.ticker-row:not(.columns){min-height:48px}
.ticker-row.columns{min-height:36px;font-size:12px;background:var(--surface-3);color:var(--text-2)}
.limit-diary .ticker-row{text-align:right}
.ticker-row>:first-child{text-align:left}
.ticker-row>:last-child{color:var(--teal)}
.note-line{display:grid;grid-template-columns:1fr 1fr;align-items:center;gap:12px;padding:12px 16px;border-bottom:1px solid var(--line-soft)}
.note-line a{display:block;color:var(--text);font-weight:600;text-decoration:none;margin-bottom:4px}
.note-line a:hover{color:var(--accent)}
@media(min-width:1051px){.back{display:none}}
@media(max-width:1050px){.shortcuts{grid-template-columns:repeat(2,minmax(0,1fr))}.limit-diary .diary-split,.note-line{grid-template-columns:minmax(0,1fr)}}
@media(max-width:730px){
  .diary-headline{grid-template-columns:repeat(2,1fr)}
  .limit-diary .shortcuts button{padding:9px 11px}
  .shortcuts b{font-size:14px}
  .shortcuts b small{display:block}
  .pulse{grid-column:1/-1}
  .metric{padding:8px 14px}
  .metric b{font-size:19px}
  .diary-headline .metric:nth-child(even){border-right:0}
  .diary-headline .metric:nth-child(n+4){border-top:1px solid var(--line-soft)}
  .ticker-row{grid-template-columns:1.35fr .55fr .73fr .95fr 1.1fr;gap:4px;font-size:12px;padding:7px}
  .ticker-row b{display:block}
  .ticker-row>:last-child{overflow-wrap:anywhere}
  .stage-row,.industry-row{padding-inline:9px;font-size:12px;grid-template-columns:1.35fr .85fr .9fr .82fr}
  .limit-diary .study-control{max-width:100%}
  .limit-diary .study-head{gap:6px}
  .limit-diary .study-head h3{flex-basis:100%}
}
@media(max-width:365px){
  .ticker-row{grid-template-columns:minmax(65px,1fr) 29px 37px 52px 68px;gap:3px}
  .ticker-row>span:first-child{overflow-wrap:anywhere}
  .ticker-row.columns>span:nth-child(3){letter-spacing:-.1px}
}
</style>
