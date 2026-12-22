<template>
  <section class="directions" aria-label="板块方向">
    <header class="directions-bar">
      <nav aria-label="板块方向视图">
        <button v-for="(label,key) in modes" :key="key" type="button" :aria-pressed="mode===key" @click="mode=key">{{label}}</button>
      </nav>
      <template v-if="mode!=='heat'">
        <small v-if="rows.length">柚子板块净额 · {{ stamp }} · 单位 亿</small>
        <input v-model.trim="query" type="search" aria-label="查板块或领涨股" placeholder="板块、代码或领涨股"/>
      </template>
    </header>
    <slot v-if="mode==='heat'"/>
    <div v-else-if="busy && !rows.length" class="direction-note" role="status">正在读取本地板块归档…</div>
    <div v-else-if="!rows.length" class="direction-note" role="status">
      {{day}} {{failed?'板块归档读取失败':'暂无当日板块资金归档'}}
      <button type="button" @click="reload++">重读</button>
      <button type="button" @click="mode='heat'">查看分钟热力</button>
    </div>
    <template v-else>
      <div class="direction-content">
        <section class="direction-ranking">
          <div class="direction-groups">
            <button type="button" v-for="g in filters" :key="g.id" :aria-pressed="filter===g.id" @click="filter=g.id">
              {{g.title}} <b>{{g.count}}</b>
            </button>
          </div>
          <div class="direction-grid" role="group" aria-label="板块资金排行">
            <div class="direction-row direction-head">
              <span>{{mode==='industry'?'行业':'概念'}}</span>
              <button v-for="[key,label] in columns" type="button" :key="key" :aria-pressed="sort===key" @click="order(key)">{{label}}{{sort===key?(desc?' ↓':' ↑'):''}}</button>
            </div>
            <button type="button" class="direction-row direction-choice" v-for="r in pager.rows" :key="r.code" :aria-pressed="r.code===current?.code"
              @click="select(r)" :title="r.name+' · '+r.code">
              <strong>{{r.name}}</strong>
              <span :class="tone(r.pct)">{{fmt(r.pct,'%')}}</span>
              <span :class="tone(r.net)">{{fmt(r.net)}}</span>
              <span :class="tone(r.net3)">{{fmt(r.net3)}}</span>
              <span>{{r.rank3?'#'+r.rank3:'—'}}</span>
            </button>
          </div>
          <div v-if="!pager.total" class="direction-note">没有匹配的板块 <button type="button" @click="clear">清除筛选</button></div>
          <PagerBar :pager="pager"/>
        </section>
        <section ref="details" v-if="current" class="direction-focus" aria-label="选中板块走势">
          <header><div><h3>{{ current.name }}</h3><small>{{current.code}} · {{current.companies??'待核'}} 家</small></div>
            <div class="direction-tools">
              <button v-if="mode==='industry'" type="button" @click="showPeers">同业个股</button>
              <button type="button" @click="kOpen=true">板块 K 线 ↗</button>
            </div></header>
          <div class="direction-values">
            <div>当日涨幅<b :class="tone(current.pct)">{{fmt(current.pct,'%')}}</b></div>
            <div>当日净额<b :class="tone(current.net)">{{fmt(current.net)}}</b></div>
            <div>3 日净额<b :class="tone(current.net3)">{{fmt(current.net3)}}</b></div>
          </div>
          <h4>资金方向 <small>{{busy?'核对前两日…':current.daysIn==null?'3 日数据未齐':'近 3 日有 '+current.daysIn+' 日净流入'}}</small></h4>
          <div class="direction-plot">
            <div v-for="p in current.points" :key="p.day" class="direction-bar" :title="p.day">
              <div class="bar-rail"><i v-if="Number.isFinite(p.item?.net)" :style="barStyle(p.item.net)"></i></div>
              <b :class="tone(p.item?.net)">{{p.item ? fmt(p.item.net):'缺档'}}</b>
              <small>{{p.day.slice(5)}}</small>
            </div>
          </div>
          <h4>每日领涨 <small>点击个股查看当日分时</small></h4>
          <div v-for="p in [...current.points].reverse()" :key="p.day" class="direction-leader">
            <small>{{p.day.slice(5)}}</small>
            <button v-if="p.item?.leader" type="button" @click="openLeader(p)">{{p.item.leader}} ↗</button><span v-else>未收录</span>
            <b :class="tone(p.item?.leader_pct)">{{fmt(p.item?.leader_pct,'%')}}</b>
          </div>
          <small v-if="leaderNote" role="status">{{leaderNote}}</small>
        </section>
      </div>
      <footer>{{day}} · {{busy?'正在核对前两日':('3 日排名覆盖 '+rankedCount+' / '+rows.length)}} · {{mode==='industry'?'按板块原始资金排名，与逐股归集分列':'概念成分可能重叠，净额不加总'}}</footer>
      <SectorKDialog :anchor-day="day" v-if="kOpen && current" :name="current.name" :code="current.code" @close="kOpen=false"/>
    </template>
  </section>
</template>
<script setup>
import {computed,onBeforeUnmount,ref,shallowRef,watch} from 'vue'
import axios from 'axios'
import {buildDirections,tradingWindow,directionSort,exactLeader} from './sectorDirections.js'
import {sourceStamp} from './marketFreshness.js'
import {usePager} from './pager.js'
import PagerBar from './PagerBar.vue'
import SectorKDialog from './SectorKDialog.vue'
const props=defineProps({day:{type:String,required:true},live:Boolean})
const emit=defineEmits(['stock','detail'])
function showPeers() {
  const r=current.value
  emit('detail',{
    title:r.name,code:r.code,context:'行业方向 · 柚子板块归档',day:props.day,
    at:r.update_time,timeLabel:'板块数据',peerQuery:{code:r.code,day:props.day,name:r.name,phase:'review'},
    metrics:[
      {label:'涨幅',value:fmt(r.pct,'%'),tone:tone(r.pct)},
      {label:'当日净额（亿）',value:fmt(r.net),tone:tone(r.net)},
      {label:'3 日净额（亿）',value:fmt(r.net3),tone:tone(r.net3)},
      {label:'净额排名（3 日）',value:r.rank3?'#'+r.rank3:'未核验'}
    ],
  })
}
const modes={industry:'行业方向',concept:'概念方向',heat:'分钟热力'}
const mode=ref(props.live?'heat':'industry'), sort=ref('net'),desc=ref(true), query=ref(''), filter=ref('all')
const columns=[['pct','涨幅'],['net','当日净额'],['net3','3 日净额'],['rank3','3 日排名']]
const busy=ref(false), failed=ref(false), packets=shallowRef({}),days=ref([]),reload=ref(0)
const rows=computed(()=>buildDirections(packets.value,days.value,mode.value))
const stamp=computed(()=>sourceStamp(packets.value[props.day]?.as_of)?.clock||props.day)
const rankedCount=computed(()=>rows.value.filter(r=>r.rank3!=null).length)
const filters=computed(()=>[
  {id:'all',title:'全部',test:()=>true},
  {id:'positive',title:'连入 3 日',test:r=>r.daysIn===3},
  {id:'turn',title:'转为流入',test:r=>r.net>0 && r.points.at(-2)?.item?.net<0},
  {id:'reverse',title:'上涨流出',test:r=>r.pct>0 && r.net<0},
  {id:'weak',title:'下跌流入',test:r=>r.pct<0 && r.net>0},
].map(f=>({...f,count:rows.value.filter(f.test).length})))
const matches=computed(()=>{
 const test=filters.value.find(f=>f.id===filter.value).test
 return rows.value.filter(r=>test(r) && [r.code,r.name,r.leader].some(x=>String(x||'').includes(query.value)))
})
const pager=usePager(matches,10,{sort:()=>directionSort(sort.value,desc.value),resetOn:[filter,query,mode,()=>props.day]})
const chosen=ref(''),kOpen=ref(false),details=ref(null)
const current=computed(()=>pager.rows.find(r=>r.code===chosen.value)||pager.rows[0])
function clear(){query.value='';filter.value='all';chosen.value=''}
function order(key){desc.value=sort.value===key?!desc.value:key!=='rank3';sort.value=key;chosen.value=''}
function select(row){
 chosen.value=row.code
 if(window.matchMedia('(max-width:980px)').matches)details.value?.scrollIntoView({block:'start'})
}
watch([filter,query,()=>pager.page],()=>{chosen.value=''})
const tone=v=>v>0?'wb-up':v<0?'wb-down':''
const fmt=(v,suffix='')=>Number.isFinite(v)?(v>0?'+':'')+v.toFixed(2)+suffix:'—'
const scale=computed(()=>Math.max(.01,...(current.value?.points||[]).map(p=>Math.abs(p.item?.net||0))))
const barStyle=v=>({height:(Math.abs(v)/scale.value*47)+'%',[v<0?'top':'bottom']:'50%',background:v<0?'var(--down)':'var(--up)'})
let lookup
const leaderNote=ref('')
function cancelLeader(){lookup?.abort();lookup=null;leaderNote.value=''}
watch([()=>current.value?.code,mode,()=>props.day],()=>{cancelLeader();kOpen.value=false})
async function openLeader({day,item}){
 cancelLeader()
 const controller=lookup=new AbortController()
 try{
  const {data}=await axios.get('/api/workbench/quote-search',{params:{day,q:item.leader},signal:controller.signal,timeout:4000})
  if(controller!==lookup)return
  const match=exactLeader(data.items,item.leader)
  if(match)emit('stock',{...match,day})
  else leaderNote.value='当日股票代码未能唯一匹配'
 }catch{if(controller===lookup)leaderNote.value='读取股票名册失败，请重试'}
}
onBeforeUnmount(cancelLeader)
watch([()=>props.day,mode,reload],async([day,kind],old,cleanup)=>{
 const controller=new AbortController(),signal=controller.signal
 cleanup(()=>controller.abort())
 clear();busy.value=false;failed.value=false;days.value=[day];packets.value={}
 if(kind==='heat')return
 busy.value=true
 const read=d=>axios.get('/api/review/youzi/sector-fund',{params:{day:d,kind},signal,timeout:4500}).then(r=>r.data)
 const calendar=axios.get('/api/review/youzi/trading-days',{signal,timeout:4000}).then(r=>r.data.days).catch(()=>[])
 try{
  const archive=await read(day)
  if(signal.aborted)return
  packets.value={[day]:archive}
  if(!rows.value.length){
   if(kind==='industry' && !props.live && !old?.[1])mode.value='heat'
   return
  }
  const dates=tradingWindow(await calendar,day)
  if(signal.aborted)return
  const older=await Promise.all(dates.slice(0,-1).map(async d=>[d,await read(d).catch(()=>null)]))
  if(!signal.aborted){packets.value={...packets.value,...Object.fromEntries(older)};days.value=dates}
 }catch{if(!signal.aborted)failed.value=true}
 finally{if(!signal.aborted)busy.value=false}
},{immediate:true})
</script>
<style scoped>
.directions {grid-column:1/-1;display:grid;gap:12px;min-width:0;color:var(--text);font-size:14px;font-variant-numeric:tabular-nums}
.directions-bar,.directions-bar nav,.direction-tools,.direction-groups,.direction-focus header,.direction-focus h4,.direction-note {
 display:flex;align-items:center;flex-wrap:wrap;gap:8px
}
.directions-bar nav{margin-right:auto}
.directions-bar input {width:185px;min-width:0;padding:8px 12px;border:1px solid var(--line);border-radius:8px;background:var(--surface);color:var(--text);font:inherit}
.directions small,.directions footer {color:var(--text-2);font-size:12px}
.directions button {background:transparent;cursor:pointer;color:var(--text-2);border:0;font:inherit}
.directions-bar nav button,.direction-groups button,.direction-note button,.direction-focus header button {
 border:1px solid var(--line);border-radius:8px;background:var(--surface);padding:6px 10px;font-size:13px
}
.directions-bar nav button[aria-pressed=true] {color:var(--surface);background:var(--accent);border-color:var(--accent);font-weight:650}
.direction-groups button[aria-pressed=true],.direction-choice[aria-pressed=true],.direction-choice:hover {background:var(--accent-soft);color:var(--accent)}
.direction-content {display:grid;gap:12px;grid-template-columns:minmax(0,1.55fr) minmax(340px,1fr);align-items:start}
.direction-focus,.direction-ranking,.direction-note {min-width:0;padding:12px 16px;border:1px solid var(--line);border-radius:10px;background:var(--surface);box-shadow:var(--card-shadow)}
.direction-groups{gap:4px}
.direction-groups button {font-size:12px;padding:4px 8px;border-color:transparent}
.direction-grid {margin:8px 0;max-height:490px;overflow:auto}
.direction-grid .direction-row {display:grid;grid-template-columns:minmax(92px,1.5fr) 1fr 1.05fr 1.05fr .9fr;align-items:center;gap:4px;width:100%;text-align:right;min-height:40px;padding:0 10px;border-bottom:1px solid var(--line-soft);font-size:13px}
.direction-row strong,.direction-row>span:first-child {text-align:left;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.direction-grid .direction-head {position:sticky;top:0;background:var(--surface-3);z-index:1;font-size:12px;color:var(--text-2);border-radius:6px}
.direction-head button {text-align:right;padding:0;white-space:nowrap}
.direction-head button[aria-pressed=true],.direction-focus header button,.direction-leader button {color:var(--accent);font-weight:650}
.direction-choice[aria-pressed=true] {box-shadow:inset 3px 0 var(--accent)}
.direction-focus{scroll-margin-top:90px}
.direction-focus h3,.direction-focus h4,.direction-focus header small {margin:0;line-height:1.55}
.direction-focus h3 {font-size:19px}
.direction-focus h4 {margin:16px 0 8px;font-size:14px}
.direction-focus h4 small {font-weight:400}
.direction-focus header,.direction-focus h4 {justify-content:space-between}
.direction-values {display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px;padding:12px;margin-top:12px;background:var(--surface-2);border-radius:8px;color:var(--text-2);font-size:12px}
.direction-values b {display:block;font-size:clamp(15px,1.3vw,20px);margin-top:4px}
.direction-plot {display:flex;gap:0;justify-content:center;border:1px solid var(--line-soft);border-radius:8px;padding:8px 0;background:var(--surface)}
.direction-bar {width:33.333%;text-align:center;display:grid;gap:4px;font-size:13px}
.bar-rail {height:80px;position:relative}
.bar-rail::before {content:"";position:absolute;left:0;right:0;top:50%;border-top:1px solid var(--line)}
.bar-rail i {position:absolute;width:34%;left:33%;border-radius:3px}
.direction-leader {display:grid;grid-template-columns:auto 1fr auto;gap:16px;align-items:center;border-top:1px solid var(--line-soft);min-height:42px}
.direction-leader button {text-align:left;padding:0}
.direction-leader button:hover {text-decoration:underline}
.direction-ranking :deep(.wb-pager){font-size:12px;margin-bottom:0}
@media(max-width:1120px){
 .direction-content{grid-template-columns:minmax(0,1.45fr) minmax(290px,1fr)}
 .direction-focus,.direction-ranking {padding:10px}
}
@media(max-width:980px){
 .direction-content{grid-template-columns:minmax(0,1fr)}
 .direction-bar{max-width:180px}
}
@media(max-width:600px){
 .directions-bar input {width:100%}
 .direction-grid .direction-row{grid-template-columns:minmax(66px,1.3fr) 1fr 1fr 1fr;padding:0 4px;font-size:12px}
 .direction-row>:last-child{display:none}
 .directions-bar nav button{padding:6px 8px}
 .direction-grid {max-height:420px}
 .direction-ranking :deep(.wb-pager>span:first-child){width:100%}
 .direction-ranking :deep(.wb-pager){justify-content:space-between}
 .direction-focus header button{padding:5px 8px}
 .direction-focus h3{font-size:16px}
}
</style>
