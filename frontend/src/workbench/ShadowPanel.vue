<template>
 <section v-if="!compact || report || screening" class="shadow-zone" :class="{compact}">
   <div class="shadow-banner">
     <div><b>多策略择一</b><small>{{ report?.day || screening?.day || gate.day || '待核对' }} · {{screening?'信号观察':'独立模拟'}}</small></div>
     <span :class="['gate-chip',state]"><i></i>{{ label }}</span>
     <button v-if="compact" class="wb-text-button" @click="emit('inspect')">查看逐笔 ↗</button>
     <button v-else class="wb-button small" :disabled="loading" @click="load">刷新</button>
   </div>
   <p v-if="error || model?.issue" class="shadow-alert">{{ error || model.issue }}</p>
   <template v-if="report">
     <div class="shadow-kpis">
       <div><small>权益 · 元</small><b>{{ money(report.equity) }}</b></div>
       <div><small>日盈亏</small><b :class="tone(report.daily_pnl)">{{ signed(report.daily_pnl) }}</b></div>
       <div><small>可用资金</small><b>{{money(report.cash)}}</b></div>
       <div><small>候选 / 买入</small><b>{{candidates.length}} / {{report.selected?1:0}}</b></div>
     </div>
     <div class="shadow-status"><strong>{{report.summary}}</strong><span>{{report.source_status}} · {{stamp(report.asof)}}</span></div>
     <template v-if="!compact">
       <div class="shadow-line">
         <strong>策略对照</strong>
         <nav class="wb-tabs"><button v-for="p in periods" :key="p" @click="span=p" :class="{active:span===p}" :aria-pressed="span===p">{{p}}</button></nav>
       </div>
       <div class="strat-cards">
         <article v-for="(row,i) in rows" :key="row.strategy" :class="'group-'+i">
           <header><b>{{row.strategy}}</b><small>持仓 {{row.open}}</small></header>
           <div class="shadow-pairs"><div v-for="pair in [['信号',row.triggered],['买入',row.buys],['平仓',row.closed],['盈利',row.wins]]" :key="pair[0]">
              <small>{{pair[0]}}</small><strong>{{pair[1]}}</strong>
           </div></div>
           <footer><span>{{row.win_rate==null?'尚无平仓':'胜率 '+row.win_rate+'%'}}</span>
           <b :class="tone(row.closed_pnl)">{{signed(row.closed_pnl)}}</b></footer>
         </article>
       </div>
       <div v-if="report.pause?.active || report.stale_codes?.length || report.blocked" class="shadow-alert">
         {{[report.pause?.active&&report.pause.reason, report.stale_codes?.length&&'估值待核 '+report.stale_codes.join('、'),report.blocked?.reason].filter(Boolean).join(' · ')}}
       </div>
       <section class="wb-panel" v-if="report.positions.length">
         <div class="wb-panel-title"><h3>跨日持仓</h3></div>
         <button v-for="p in report.positions" :key="p.id" class="shadow-row" @click="open(p)">
           <b>{{p.name}} {{p.code}}</b><span>{{p.buy_day}} · {{p.shares}} 股</span>
           <span>{{money(p.price)}} → {{money(p.mark)}} · {{stamp(p.mark_at)}}</span>
           <strong>{{p.buy_day===report.day?'T+1 锁定':'跟踪退出'}}</strong>
         </button>
       </section>
       <section class="wb-panel" v-if="report.orders.length">
         <div class="wb-panel-title"><h3>模拟成交</h3><WatchExport :rows="report.orders" :day="report.day"/></div>
         <button v-for="o in report.orders" :key="o.id" class="shadow-row" @click="open(o)">
           <b>{{stamp(o.at)}}　{{o.name}} {{o.code}}</b><span>{{o.side==='buy'?'买入':'卖出'}} {{o.shares}} 股 × {{money(o.price)}}</span>
           <span>{{o.strategy}} · {{o.reason}}</span><strong>费用 {{money(o.fees)}}</strong>
         </button>
       </section>
       <section class="wb-panel">
         <div class="wb-panel-title"><h3>竞价候选</h3><WatchExport v-if="candidates.length" :rows="candidates" :day="report.day"/></div>
         <button v-for="r in candidates" :key="r.code" class="shadow-row" @click="open(r)">
           <b>{{r.rank}}　{{r.name}} {{r.code}}</b><span>竞价 {{r.score}} 分</span>
           <span>{{verdict(r)}}</span><strong>{{r.code===report.selected?'入选':r.formal?'正式池':'仅观察'}}</strong>
         </button>
         <p class="wb-footnote" v-if="!candidates.length">{{ report.source_status||'无候选记录' }}</p>
       </section>
     </template>
   </template>
   <template v-else-if="screening">
     <div class="shadow-status">
       <button v-if="screening.preferred" class="wb-text-button" @click="open(screening.preferred)">
         {{screening.preferred.name}} {{screening.preferred.code}} · {{screening.preferred.strategy}} · {{stamp(screening.preferred.at)}}
       </button>
       <strong v-else>{{screening.summary}}</strong>
       <span>只观察，不下单 · {{stamp(screening.asof)}}</span>
     </div>
     <template v-if="!compact">
       <div class="strat-cards">
         <article v-for="(group,i) in screening.strategies" :key="group.strategy" :class="'group-'+i">
           <header><b>{{group.strategy}}</b><small>{{screening.frozen_at ? group.codes.length+' 只' : '未冻结'}}</small></header>
           <footer v-if="group.codes.length">
             <span>已查 {{group.checked}} · 缺证 {{group.gaps}}</span><b>信号 {{group.triggered}}</b>
           </footer>
         </article>
       </div>
       <section v-if="screening.roster.length" class="wb-panel">
         <div class="wb-panel-title"><h3>观察候选</h3><small>竞价冻结 {{stamp(screening.frozen_at)}}</small></div>
         <button v-for="r in screening.roster" :key="r.code" class="shadow-row" @click="open(r)">
           <b>{{r.rank}}　{{r.name}} {{r.code}}</b><span>竞价 {{r.score}} 分</span>
           <span>{{observationReason(r)}}</span>
           <strong>{{r.code===screening.preferred?.code?'观察首选':r.formal?'正式池':'仅观察'}}</strong>
         </button>
       </section>
       <div class="shadow-status"><strong>独立模拟未启用</strong><span>{{gate.reason}}</span></div>
     </template>
   </template>
   <div v-else-if="loading" class="shadow-status">正在核对试验记录…</div>
   <div v-else-if="readOnly" class="shadow-status">所选日期没有独立试验记录</div>
   <template v-else-if="!error">
     <div class="shadow-kpis">
       <div><small>初始资金</small><b>¥10,000</b></div>
       <div><small>持仓上限</small><b>1 只</b></div>
       <div><small>正式竞价池</small><b>最多 10 只</b></div>
       <div><small>启动条件</small><b>实测通过</b></div>
     </div>
     <div class="strat-cards">
       <article v-for="(r,i) in methods" :key="r[0]" :class="'group-'+i">
         <header><b>{{r[0]}}</b><small>{{r[1]}}</small></header>
         <p>{{r[2]}}</p>
       </article>
     </div>
     <div class="shadow-status"><strong>{{gate.reason}}</strong><span>先通过验价，同一时点按竞价名次择一</span></div>
     <div class="shadow-status" v-if="model?.trial">
       <span v-for="(name,k) in sources" :key="k">{{name}} · {{model.trial[k]||'待收件'}}</span>
     </div>
   </template>
   <div v-if="!compact && !screening && model?.preview && model.preview.day===gate.day" class="shadow-status">
     <strong>龙头首阴 · 试验日只观察</strong><span>{{model.preview.source_status}}</span>
     <button v-for="r in model.preview.roster" :key="r.code" class="wb-text-button" @click="emit('stock',{...r,day:gate.day})">
       {{r.name}} {{r.code}} · {{r.board?.identity?.kind}} · {{model.preview.assessments?.find(a=>a.code===r.code)?.reason || '待复核'}}
     </button>
   </div>
   <details v-if="!compact && gate.day" class="shadow-help">
     <summary>验收与执行规则</summary>
     <p>试验日 {{gate.day}}，11:32 后检查五份实测记录。未通过时按交易日独立筛选，不记成交。龙头首阴首日只观察，后续须进入正式池，09:45 同行承接通过才验价。</p>
     <p>主账户与试验的盈亏分开。胜率只算已平仓，未买入的信号不算赢亏。自选文件仅含证券代码。</p>
     <span v-for="(ok,k) in gate.checks" :key="k">{{k}} {{ok?'✓':'待核'}}　</span>
   </details>
 </section>
</template>
<script setup>
import {ref,computed,onUnmounted,watch} from 'vue'
import axios from 'axios'
import {useLiveInterval} from './workbenchContext.js'
import WatchExport from './WatchExport.vue'
const props=defineProps({day:String,readOnly:Boolean,compact:Boolean})
const emit=defineEmits(['stock','inspect'])
const sources={four:'旧版对照',joint:'双验重确',reclaim:'竞价回踩',dual:'同池双验',choice:'统一账户'}
const methods=[['正式池双验','09:42 起','两次核价，失效后再确认'],['竞价回踩','09:51 起','回踩转强后，次分钟验价'],['龙头首阴','09:46 起','同行先后封板 → 首阴 → 板块承接']]
const periods=['当日','累计'],span=ref('当日')
const model=ref(null),error=ref(''),loading=ref(false)
const gate=computed(()=>model.value?.gate||{})
const report=computed(()=>model.value?.report)
const screening=computed(()=>model.value?.screening?.observation_only?model.value.screening:null)
const state=computed(()=>!model.value?.running?'inactive':gate.value.status)
const label=computed(()=>error.value?'读取失败':loading.value&&!model.value?'核对中':screening.value&&model.value?.running?(screening.value.finished?'观察结束':'观察中'):({waiting:'待实测',failed:'验收未过',passed:'已启用',inactive:'未运行',disabled:'未配置'})[state.value])
const candidates=computed(()=>report.value?.roster||[])
const rows=computed(()=>span.value==='当日'?report.value?.strategies:report.value?.cumulative_strategies)
const money=v=>v==null?'—':Number(v).toLocaleString('zh-CN',{maximumFractionDigits:2,minimumFractionDigits:2})
const signed=v=>v==null?'—':(v>0?'+':'')+money(v)
const tone=v=>v>0?'wb-up':v<0?'wb-down':''
const stamp=v=>v?.slice(11,19)||'待核'
function verdict(r){
 const list=report.value.decisions.filter(x=>x.code===r.code)
 return list.find(x=>x.state==='bought')?.strategy||list.at(-1)?.reason||report.value.assessments?.find(x=>x.code===r.code && x.strategy==='龙头首阴')?.reason||'未产生可执行信号'
}
function observationReason(r){
 const sc=screening.value
 return sc.assessments.filter(x=>x.code===r.code).map(x=>x.strategy+' · '+x.reason).join(' / ') || sc.source_status
}
function open(x){emit('stock',{code:x.code,name:x.name,day:report.value?.day||screening.value?.day})}
let current
async function load(){
 current?.abort()
 const request=current=new AbortController()
 loading.value=true;error.value=''
 try{
  const response=await axios.get('/api/workbench/shadow-account',{params:props.readOnly?{day:props.day}:{},timeout:5000,signal:request.signal})
  if(request===current)model.value=response.data
 }catch{if(current===request)error.value='未读到试验记录，请重试'}
 finally{if(request===current)loading.value=false}
}
watch(()=>[props.day,props.readOnly],()=>{model.value=null;span.value='当日';load()},{immediate:true})
useLiveInterval(()=>{if(!props.readOnly&&!loading.value)load()},15000)
onUnmounted(()=>{current?.abort();current=null})
</script>
<style scoped>
.shadow-zone{display:grid;gap:14px;color:var(--text);font-variant-numeric:tabular-nums;min-width:0}
.shadow-banner,.shadow-line,.shadow-status,.strat-cards header,.strat-cards footer{display:flex;align-items:center;gap:12px;flex-wrap:wrap}
.shadow-banner>div,.shadow-line>strong,.strat-cards header b{margin-right:auto}
.shadow-banner>div>b{font-size:18px}.shadow-banner>div>small{margin-left:12px}
.shadow-zone small,.shadow-status span,.shadow-help,.strat-cards p,footer{color:var(--text-2);font-size:13px}
.shadow-status,.shadow-kpis,.strat-cards article{border-radius:10px;border:1px solid var(--line);background:var(--surface);box-shadow:var(--card-shadow)}
.shadow-status,.shadow-alert{justify-content:space-between;padding:12px 16px}
.shadow-alert{border-radius:8px;color:var(--warn);background:var(--warn-soft)}
.shadow-kpis,.shadow-pairs{display:grid;grid-template-columns:repeat(4,minmax(0,1fr))}
.shadow-kpis>div{padding:12px 16px}.shadow-kpis>div+div{border-left:1px solid var(--line)}
.shadow-kpis b{display:block;font-size:20px}
.strat-cards{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px}
.strat-cards article{padding:16px;border-top:3px solid var(--key);overflow:hidden}
.group-0{--key:var(--info)}.group-1{--key:var(--violet)}.group-2{--key:var(--warn)}
.strat-cards header b{font-size:16px}.strat-cards header small{color:var(--key)}
.strat-cards p{margin:12px 0 0}.strat-cards footer{justify-content:space-between;border-top:1px solid var(--line-soft);padding-top:8px}
.shadow-pairs{padding:12px 0}.shadow-pairs strong{display:block;font-size:17px}
.shadow-zone .shadow-row{display:grid;grid-template-columns:1fr 1fr 1.4fr .7fr;text-align:left;align-items:center;width:100%;border:0;border-bottom:1px solid var(--line-soft);color:var(--text);padding:10px 12px;background:transparent;cursor:pointer;gap:6px}
.shadow-zone .shadow-row:hover{background:var(--surface-2)}.shadow-row strong{justify-self:end;color:var(--accent)}
.shadow-help{padding:8px}.shadow-help summary{cursor:pointer;color:var(--accent)}
.compact{padding:14px;border-radius:10px;border:1px solid var(--line);background:var(--surface)}
.compact .shadow-kpis{grid-template-columns:repeat(2,minmax(0,1fr));background:var(--surface-2)}
.compact .shadow-kpis b{font-size:16px}
@media(max-width:950px){.strat-cards{grid-template-columns:1fr}.shadow-kpis,.shadow-zone .shadow-row{grid-template-columns:repeat(2,minmax(0,1fr))}.shadow-row>*{overflow-wrap:anywhere}.shadow-kpis>div:nth-child(3){border-left:none}}
</style>
