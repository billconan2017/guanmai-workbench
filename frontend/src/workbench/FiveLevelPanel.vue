<template>
  <section ref="panel" class="wb-panel five-level-panel" :class="{embedded}" aria-label="盘口与资金">
    <div class="wb-panel-title">
      <div>
        <h3>盘口与资金</h3>
        <span>量脉五档 · 5 秒<template v-if="kind"> · 柚子补位</template></span>
      </div>
      <button v-if="liveReady" type="button" class="wb-button small" :disabled="busy" @click="refreshAll(true)">{{ busy ? '读取中…' : '刷新' }}</button>
    </div>

    <p v-if="!isToday" class="wb-footnote">盘口与资金只有当前快照，不能回溯历史日期。</p>
    <p v-else-if="readOnly" class="wb-footnote">复盘模式不请求实时盘口与资金；切到「实时」查看当前五档。</p>
    <template v-else>
      <p v-if="error && !packet && !board" class="wb-footnote" role="status">{{ error }}（每 5 秒自动重试）</p>
      <LoadingSkeleton v-else-if="loading && !packet && !board" label="正在读取盘口…"/>
      <p v-else-if="!hasLevels && (packet?.status==='warming' || warming)" class="wb-footnote" role="status">盘口采集中 · 自动更新</p>
      <EmptyState v-else-if="!hasLevels" compact title="盘口暂不可用" :detail="packet?.reason || board?.reason || '上游未返回模型数据'"/>

      <template v-else>
        <p class="wb-footnote five-meta">
          代码 {{ code }} ·
          <template v-if="packet?.status==='ready'">五档 {{ frameClock(packet.as_of || packet.time) }}<template v-if="packet.stale"> · 滞后 {{ packet.age_seconds }} 秒</template></template>
          <template v-else>柚子盘口</template>
          <template v-if="board"> · 柚子收件 {{ frameClock(board.received_at) }}{{ board.stale ? '（滞后）' : '' }}</template>
          <template v-if="indicator?.status==='ready'"> · 指标 {{ frameClock(indicator.as_of || indicator.time) }}{{ indicator.stale ? '（滞后）' : '' }}</template>
        </p>

        <div v-if="quote" class="five-quote">
          <strong>{{ fmt(quote.price) }}</strong>
          <em :class="tone(quote.pct)">{{ signed(quote.pct) }}</em>
          <small>涨停 {{ fmt(quote.high_limit) }} / 跌停 {{ fmt(quote.low_limit) }}</small>
        </div>

        <table class="five-table">
            <thead><tr><th>档位</th><th>价格</th><th>数量</th></tr></thead>
            <tbody>
              <tr v-for="lv in asks" :key="'ask' + lv.level" class="ask-row">
                <td>卖{{ lv.level }}</td><td>{{ fmt(lv.ask) }}</td><td>{{ qty(lv.ask_volume) }}</td>
              </tr>
              <tr v-for="(lv, i) in bids" :key="'bid' + lv.level" class="bid-row" :class="{ 'bid-first': i === 0 }">
                <td>买{{ lv.level }}</td><td>{{ fmt(lv.bid) }}</td><td>{{ qty(lv.bid_volume) }}</td>
              </tr>
            </tbody>
        </table>

        <dl v-if="facts.length" class="five-facts">
          <div v-for="f in facts" :key="f.key" :title="f.source==='youzi'?'柚子补位（量脉无此维度）':'量脉 market_indicator'">
            <dt>{{ f.label }}<i v-if="f.source==='youzi'" class="fact-src">柚</i></dt>
            <dd>{{ f.key==='outer'||f.key==='inner'||f.key==='bid_diff' ? qty(f.value) : num(f.value) }}{{ f.unit||'' }}</dd>
          </div>
        </dl>

        <dl v-if="indicator?.status==='ready'" class="five-facts five-indicator">
          <div><dt>1分钟涨速</dt><dd :class="tone(indicator.change_1m)">{{ signed(indicator.change_1m) }}</dd></div>
          <div><dt>5分钟涨速</dt><dd :class="tone(indicator.change_5m)">{{ signed(indicator.change_5m) }}</dd></div>
          <div><dt>3日涨幅</dt><dd :class="tone(indicator.change_3d)">{{ signed(indicator.change_3d) }}</dd></div>
          <div><dt>5日涨幅</dt><dd :class="tone(indicator.change_5d)">{{ signed(indicator.change_5d) }}</dd></div>
          <div><dt>10日涨幅</dt><dd :class="tone(indicator.change_10d)">{{ signed(indicator.change_10d) }}</dd></div>
        </dl>

        <template v-if="hasFlow">
          <h4 class="five-sub">资金净额 <small>柚子补位 · 元（量脉五档不含资金维度）</small></h4>
          <dl class="five-flows">
            <div v-for="f in flowRows" :key="f.key">
              <dt>{{ f.label }}</dt>
              <dd><i :class="tone(f.value)" :style="{ width: flowBar(f.value, maxFlow) }" aria-hidden="true"></i><span :class="tone(f.value)">{{ money(f.value) }}</span></dd>
            </div>
          </dl>
        </template>
        <p v-else-if="youziLive" class="wb-footnote">暂无资金净额（开盘前或当日尚无成交）</p>

        <p v-if="youziError && !youziLive" class="wb-footnote">柚子盘口暂不可用（{{ youziError }}）</p>
      </template>

      <template v-if="series.length">
        <h4 class="five-sub">1 分钟资金 <small>主力累计净流入 · 源时间 {{ fundStamp.clock }}<span v-if="fundStale" class="wb-amber"> · 滞后</span></small></h4>
        <div class="five-fund">
          <b :class="tone(series.at(-1).main)">{{ money(series.at(-1).main) }}</b>
          <small v-if="series.at(-1).main_delta != null" :class="tone(series.at(-1).main_delta)">本分钟 {{ money(series.at(-1).main_delta) }}</small>
          <svg viewBox="0 0 120 34" aria-hidden="true" :class="tone(series.at(-1).main)">
            <path :d="spark" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round"/>
          </svg>
        </div>
      </template>
      <p v-else-if="fundMissing" class="wb-footnote">暂无当日分钟资金，可点刷新补采</p>
    </template>
  </section>
</template>
<script setup>
import {computed,onBeforeUnmount,onMounted,ref,watch} from 'vue'
import axios from 'axios'
import EmptyState from './EmptyState.vue'
import LoadingSkeleton from './LoadingSkeleton.vue'
import {currentStock} from './currentStock.js'
import {useWorkbenchContext} from './workbenchContext.js'
import {minuteSessionOpen,sourceStamp} from './marketFreshness.js'
import {nextFrameDelay,frameClock,boardFacts,canRequestLive,flowBar,flowMax as flowMaxOf,flowRows as flowRowsOf,hasFlow as hasFlowOf,isTradableBoard,quoteHead,resolveLevels,sparkPath,visibleLevels} from './fiveLevelModel.js'

const props=defineProps({day:{type:String,required:true},autoRefresh:{type:Boolean,default:true},
  code:String,embedded:Boolean})
const ctx=useWorkbenchContext()
// 复盘模式只读：盘口/资金是瞬时快照，复盘面不发任何 /api/live 请求。
const readOnly=computed(()=>Boolean(ctx.readOnly?.value))
// 嵌入股票抽屉时跟随抽屉里的标的；不传 code 时跟随全局当前选中标的。
const code=computed(()=>props.code || currentStock.value || '')
const packet=ref(null),board=ref(null),series=ref([]),indicator=ref(null),loading=ref(false),busy=ref(false),error=ref(''),youziError=ref('')
let lastCode=''
const warming=ref(false),flowStale=ref(false),fundMissing=ref(false)
const panel=ref(null),inView=ref(false)
const now=()=>ctx.clockTick?.value ?? Date.now()
const fundStamp=computed(()=>sourceStamp(series.value.at(-1)?.t,props.day))
const fundStale=computed(()=>flowStale.value || !fundStamp.value ||
  (minuteSessionOpen(ctx.session?.value,props.day,now()) && now()-fundStamp.value.ms>120000))

const tradingDate=new Intl.DateTimeFormat('en-CA',{timeZone:'Asia/Shanghai'})
const isToday=computed(()=>props.day===tradingDate.format(now()))
const liveReady=computed(()=>canRequestLive({readOnly:readOnly.value,isToday:isToday.value}))
// 柚子五档/资金快照：盘前或上游返回全 0 时视为无数据，不把它们当成有效盘口展示。
const youziLive=computed(()=>isTradableBoard(board.value))
// 报价头与事实表都走融合模型：量脉优先、柚子补量脉没有的维度，逐字段带来源标注。
const quote=computed(()=>quoteHead(board.value))
const facts=computed(()=>boardFacts(indicator.value,board.value))
const levels=computed(()=>visibleLevels(resolveLevels(packet.value,board.value)))
const hasLevels=computed(()=>levels.value.some(l=>l.ask!=null||l.bid!=null))
const asks=computed(()=>levels.value.slice().reverse())
const bids=computed(()=>levels.value)
const kind=computed(()=>youziLive.value || series.value.length)

const flowRows=computed(()=>flowRowsOf(board.value))
const maxFlow=computed(()=>flowMaxOf(flowRows.value))
const hasFlow=computed(()=>hasFlowOf(flowRows.value))

function fmt(v){return v==null||!Number.isFinite(Number(v))?'—':Number(v).toFixed(2)}
function num(v){return v==null||!Number.isFinite(Number(v))?'—':Number(v).toFixed(2)}
function qty(v){return v==null||!Number.isFinite(Number(v))?'—':Number(v).toLocaleString('zh-CN',{maximumFractionDigits:0})}
function money(v){return v==null||!Number.isFinite(Number(v))?'—':(Number(v)/1e8).toFixed(2)+' 亿'}
function signed(v){const n=Number(v);return Number.isFinite(n)?(n>0?'+':'')+n.toFixed(2)+'%':'—'}
function tone(v){const n=Number(v);return Number.isFinite(n)&&n>0?'wb-up':Number.isFinite(n)&&n<0?'wb-down':''}

const spark=computed(()=>sparkPath(series.value))

let timer,request,quickCheck,observer,fundSlot
async function load5(force=false){
  if(!liveReady.value)return
  const target=code.value
  if(!/^\d{6}$/.test(target))return
  if(target!==lastCode){packet.value=null;lastCode=target}
  // 轮询发现上一次还没回来就直接等它：5 秒一次的 tick 不能把正在跑的请求掐掉，
  // 否则每次都被取消，面板永远显示“暂不可用”。
  if(request){
    if(!force)return
    request.abort()
  }
  const ctrl=new AbortController();request=ctrl
  loading.value=true
  try{
    const {data}=await axios.get('/api/live/five/'+target,{params:{day:props.day},signal:ctrl.signal,timeout:30000})
    if(request===ctrl && !ctrl.signal.aborted && data.code===target){
      packet.value=data;lastCode=target;error.value=''
      if(force && data.status==='warming'){
        clearTimeout(quickCheck)
        quickCheck=setTimeout(()=>{if(!document.hidden)load5()},2000)
      }
    }
  }catch{if(request===ctrl && !ctrl.signal.aborted)error.value='五档读取失败'}
  finally{if(request===ctrl){request=null;loading.value=false}}
}
// Each source retries only its own incomplete local frame. Superseded reads
// cannot update an unrelated security or postpone the other panels.
const pending = new Map()
function cancelExtras(){
  for(const task of pending.values()){clearTimeout(task.timer);task.controller.abort()}
  pending.clear()
  busy.value=false
  warming.value=false
}
function readExtra(name,url,params,accept){
  const task={controller:new AbortController(),timer:null,attempt:0,reading:false}
  pending.set(name,task)
  const update=()=>{
    busy.value=[...pending.values()].some(t=>t.reading)
    warming.value=pending.has('book')
  }
  async function read(){
    if(task.controller.signal.aborted || !liveReady.value || document.hidden || (name==='fund' && !inView.value)){
      if(pending.get(name)===task){pending.delete(name);update()}
      return
    }
    task.timer=null
    task.reading=true;update()
    try{
      const {data}=await axios.get(url,{params,signal:task.controller.signal,timeout:8000})
      if(pending.get(name)!==task)return
      if(data.status!=='warming')accept(data)
      const delay=nextFrameDelay(data,task.attempt++)
      if(delay!=null){task.timer=setTimeout(read,delay);return}
      if(data.status==='warming' && name==='book')youziError.value='等待下一次收件'
    }catch{
      if(!task.controller.signal.aborted && name==='book')youziError.value='本地盘口读取失败'
      if(!task.controller.signal.aborted && name==='fund'){flowStale.value=true;fundMissing.value=true}
    }finally{
      task.reading=false
      if(pending.get(name)===task && !task.timer)pending.delete(name)
      update()
    }
  }
  read()
}
function loadExtras(){
  cancelExtras()
  const target=code.value,day=props.day
  if(!liveReady.value||!/^\d{6}$/.test(target))return
  youziError.value=''
  readExtra('book','/api/live/youzi/bid-ask',{codes:target},data=>{
    const item=data.rows?.find(r=>r.code===target)
    board.value=item?{...item,received_at:data.received_at,stale:data.stale}:null
    youziError.value=data.ok?'':(data.reason||'柚子盘口不可用')
  })
  readExtra('indicator','/api/live/indicator/'+target,{day},data=>{
    indicator.value=data.code===target?data:null
  })
}
function readFund(manual=false){
  const target=code.value,day=props.day
  if(!liveReady.value || !inView.value || document.hidden || !/^\d{6}$/.test(target) || pending.has('fund'))return
  const trading=minuteSessionOpen(ctx.session?.value,day,now())
  // The server collects at :08 in two serial batches. Recheck the committed
  // archive at :40. Only an explicit click during trading can request a fill.
  const slot=Math.floor((now()-40000)/60000)
  // A newly opened card can still read the last local frame at lunch or after
  // close. It never schedules another read until continuous trading resumes.
  const firstLocal=fundSlot==null && ctx.session?.value?.state==='open'
  if(!manual && (!props.autoRefresh || (!trading && !firstLocal) || fundSlot===slot))return
  fundSlot=slot
  readExtra('fund','/api/live/youzi/fund-1min',{codes:target,day,local_only:!manual || !trading},data=>{
    const rows=(data.series?.[target]||[]).filter(row=>{
      const stamp=sourceStamp(row?.t,day)
      return stamp?.date===day && stamp.ms<=now() && Number.isFinite(row.main)
    })
    const last=sourceStamp(rows.at(-1)?.t,day)
    fundMissing.value=!last
    if(!last || (fundStamp.value && last.ms<fundStamp.value.ms)){flowStale.value=true;return}
    series.value=rows
    flowStale.value=Boolean(data.stale)
  })
}
function refreshAll(manual=false){load5(true);loadExtras();readFund(manual)}
function reset(){
  clearTimeout(quickCheck)
  request?.abort();request=null;cancelExtras()
  indicator.value=null;packet.value=null;board.value=null;series.value=[];flowStale.value=false
  fundSlot=null;fundMissing.value=false
  error.value='';youziError.value='';loading.value=false;lastCode=''
}
watch([code,()=>props.day,liveReady],()=>{reset();refreshAll()},{immediate:true})
function tick(){if(props.autoRefresh&&!document.hidden&&liveReady.value){load5();readFund()}}
function visibility(){if(document.hidden){cancelExtras();fundSlot=null}else if(props.autoRefresh)refreshAll()}
onMounted(()=>{
  observer=new IntersectionObserver(([entry])=>{
    inView.value=entry.isIntersecting
    if(inView.value)readFund()
  })
  observer.observe(panel.value)
})
document.addEventListener('visibilitychange',visibility)
timer=setInterval(tick,5000)
onBeforeUnmount(()=>{observer?.disconnect();clearInterval(timer);reset();document.removeEventListener('visibilitychange',visibility)})
</script>
<style scoped>
.five-meta{margin:0 0 6px}
.five-quote{display:flex;align-items:baseline;gap:8px;flex-wrap:wrap;font-variant-numeric:tabular-nums;margin:0 0 6px}
.five-quote strong{font-size:18px}
.five-quote em{font-style:normal;font-size:13px;font-weight:600}
.five-quote small{color:var(--text-3);font-size:12px}
.five-table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}
.five-table th{font-size:12px;color:var(--text-2);font-weight:500;text-align:left;padding:4px 6px;background:none;border:0}
.five-table th:last-child{text-align:right}
.five-table td{padding:4px 6px;border-bottom:1px solid var(--line);font-size:13px}
.five-table td:first-child{color:var(--text-2);width:52px}
.five-table td:last-child{text-align:right}
.five-table tr.ask-row td:nth-child(2){color:var(--down)}
.five-table tr.bid-row td:nth-child(2){color:var(--up)}
.five-table tr.bid-first td{border-top:2px solid var(--line)}
.five-facts{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:6px;margin:8px 0 0;font-size:12px;font-variant-numeric:tabular-nums}
.five-facts div{display:flex;flex-direction:column;gap:2px;min-width:0;padding:5px 7px;border-radius:6px;background:var(--surface-2);border:1px solid var(--line-soft)}
.five-facts dt{color:var(--text-3);white-space:nowrap;font-size:11px}
.five-facts dt .fact-src{font-style:normal;font-size:10px;color:var(--info);border:1px solid var(--line);border-radius:3px;padding:0 3px;margin-left:4px}
.five-facts dd{margin:0;white-space:nowrap;font-size:12px}
.five-indicator{margin-top:8px}
.five-sub{margin:10px 0 4px;font-size:12px;color:var(--text-2);font-weight:600}
.five-sub small{color:var(--text-3);font-weight:400;margin-left:4px}
.five-flows{display:grid;gap:3px;margin:0;font-size:12px;font-variant-numeric:tabular-nums}
.five-flows div{display:flex;align-items:center;justify-content:space-between;gap:8px}
.five-flows dt{color:var(--text-3);width:44px;flex:none}
.five-flows dd{position:relative;margin:0;flex:1;text-align:right;min-width:0}
.five-flows dd span{position:relative;z-index:1;white-space:nowrap}
.five-flows dd i{position:absolute;right:0;top:12%;height:76%;border-radius:3px;opacity:.14;background:currentColor}
.five-fund{display:flex;align-items:center;gap:8px;flex-wrap:wrap;font-variant-numeric:tabular-nums}
.five-fund b{font-size:15px}
.five-fund small{font-size:12px}
.five-fund svg{width:120px;height:34px;margin-left:auto}
.five-level-panel.embedded{padding:12px 14px}
.five-level-panel.embedded .wb-panel-title{margin-bottom:4px}
.five-level-panel.embedded h3{margin:0;font-size:15px}
.five-level-panel.embedded .wb-panel-title span{font-size:12px;margin-top:2px}
@media(max-width:420px){.five-facts{grid-template-columns:minmax(0,1fr)}}
</style>
