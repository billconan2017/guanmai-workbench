<template>
  <section class="wb-panel daily-research" :aria-busy="busy">
    <div class="wb-panel-title">
      <h3>{{process ? '执行追踪' : single==='next'?'次日入选依据':single==='compare'?'策略实验室':'每日交易研究'}} <small>{{day}}</small></h3>
      <span v-if="report">{{report.is_closed?'盘后复核':'盘中记录'}} · {{time(report.generated_at)}} 读取</span>
      <button class="wb-button small" :disabled="busy" @click="load">刷新</button>
    </div>
    <LoadingSkeleton v-if="busy && !report" label="读取当日记录"/>
    <EmptyState v-else-if="error || !report?.decisions" compact :title="error || report?.reason || '当日记录未生成'"/>
    <template v-else>
      <div v-if="!process && !single" class="lens-market">
        <button @click="emit('open','mood')">涨停 <b class="red">{{market.limit_up??'待核'}}</b>　炸板 <b>{{market.broken??'待核'}}</b> ↗</button>
        <button @click="emit('open','dragon')">龙虎榜 <b>{{market.lhb_count==null?'待核':market.lhb_count+' 只'}}</b> {{market.leaders?.[0]?.name}} ↗</button>
        <button v-for="s in market.sectors.slice(0,2)" :key="s.code" @click="emit('open','capital')" :title="s.name+' · 资金流向'">{{s.window_days}}日 {{s.name}} <b :class="tone(s.net_inflow)">{{signed(s.net_inflow/1e8)}} 亿</b></button>
        <div class="study-shortcuts">
          <button @click="emit('open','diary','cycle')">涨停日记 ↗</button>
          <button @click="emit('open','sector','evolution')">板块演化 ↗</button>
          <button @click="emit('open','execution','attribution')">交易归因 ↗</button>
          <button @click="emit('open','strategy','lab')">策略实验室 ↗</button>
        </div>
      </div>
      <nav v-if="!process && !single" class="lens-tabs" aria-label="每日研究视图">
        <button v-for="v in views" :key="v.id" :aria-pressed="tab===v.id" :data-review-tab="v.id" @click="show(v.id)">
          <span>{{v.title}}</span><strong>{{v.value}}</strong><small>{{v.note}}</small>
        </button>
      </nav>
      <template v-if="tab==='compare'">
        <div class="experiment">
          <strong>样本外验证</strong>
          <b>{{exp.passing_days}} / {{exp.required_days}} 日达标</b>
          <span v-for="t in exp.failed" :key="t">{{t}}</span>
          <small v-if="!exp.metrics">{{exp.status==='frozen'?'策略冻结 · 暂不比较收益':exp.blockers?.[0] || '缺少可比回执'}}</small>
        </div>
        <div v-if="exp.metrics" class="lens-metrics">
          <b>{{exp.metrics.start}} — {{exp.metrics.end}} · {{exp.metrics.sample_count}} 个配对交易日</b>
          <div v-for="v in [exp.metrics.baseline,exp.metrics.candidate]" :key="v.version">
            <strong>{{v.version}}</strong><span v-for="(label,key) in metrics" :key="key">{{label}} <b>{{v[key]??'待核'}}</b></span>
          </div>
        </div>
        <details><summary>验证口径</summary>同一留出期、同一股票池与成本口径，按实际可见时间和净值对照。持仓方案按同批入场记录核验，未通过校验不替换模拟规则。</details>
      </template>
      <template v-else>
        <div class="lens-controls">
          <div class="lens-options">
            <button v-for="item in filters" :key="item.key" :aria-pressed="filter===item.key" @click="filter=item.key">{{item.name}} <b>{{item.count}}</b></button>
          </div>
          <input type="search" v-model.trim="search" placeholder="代码 / 名称" aria-label="研究名单搜索"/>
        </div>
        <div class="lens-caption" v-if="tab==='next'">
          <b>{{next?.source_day}} {{time(next?.source_at)}} 冻结</b>
          <span>→ {{next?.target_day || '日历待核'}} {{phase}}</span>
          <span v-for="s in next?.sources" :key="s.api" :title="time(s.fetched_at)+' 冻结前回执'">{{s.name}} {{s.status==='empty'?'冻结时未收到':s.rows==null?'待核':s.rows+' 条'}}</span>
          <span v-if="next?.gaps?.length">{{next.gaps.join(' · ')}}</span>
        </div>
        <div class="lens-caption" v-if="tab==='decisions'">
          <b>市场检查 {{health.rounds??'待核'}} 轮</b><span>缺行情 {{health.market_data_rounds??'待核'}}</span><span>偏弱 {{health.market_weak_rounds??'待核'}}</span><span>放行 {{health.market_pass_rounds??'待核'}}</span>
          <span>当日损益 <b :class="tone(dec.account.daily_pnl)">{{signed(dec.account.daily_pnl)}}</b></span>
        </div>
        <div class="lens-caption" v-if="tab==='follow'">
          <b>{{follow.start}} → {{follow.end || '待收盘'}}</b>
          <span>前复权收盘价变化 · 不代表可成交收益</span>
          <span v-if="follow.start!==day">所选日尚无次日收盘，展示上一批</span>
        </div>
        <div v-if="pager.total" class="lens-list">
          <div v-for="r in pager.rows" :key="keyOf(r)" class="lens-item">
            <button class="lens-code" @click="stock(r)"><strong>{{r.name||r.code}}</strong><small>{{r.code}} ↗</small></button>
            <button class="lens-proof" @click="toggle(r)" :aria-expanded="opened===keyOf(r)" :title="label(r)+' · '+reason(r)">
              <b :class="tag(r)">{{label(r)}}</b><span>{{reason(r)}}</span>
              <strong v-if="tab==='follow'" :class="tone(r.prices?.pct)">{{signed(r.prices?.pct,'%')}}</strong>
              <small v-else>{{tail(r)}}</small><i>{{opened===keyOf(r)?'−':'＋'}}</i>
            </button>
            <section v-if="opened===keyOf(r)" class="lens-detail">
              <template v-if="tab==='next'">
                <span>{{r.source_day}} {{time(r.source_at)}} · {{r.group_label}}</span>
                <span>{{r.strategy_selected?'策略第 '+r.strategy_rank+' 位':'仅竞价监测'}}</span>
                <span v-if="r.industry">{{r.industry}}</span>
                <span v-if="r.amount!=null">成交 {{(r.amount/1e8).toFixed(2)}} 亿</span>
                <span>{{r.reasons?.join(' · ') || r.reason}}</span>
              </template>
              <template v-else-if="tab==='follow'">
                <span>{{follow.start}} 收盘 {{r.prices?.start_close??'缺数据'}}</span><span>{{follow.end}} 收盘 {{r.prices?.end_close??'缺数据'}}</span><span>{{r.reason}}</span>
              </template>
              <template v-else-if="filter==='fills'">
                <span>触发参考收盘 {{r.trigger_bar_close??'未记录'}}</span><span>委托 {{r.order_price??'未单列'}}</span><span>成交 {{r.price}} × {{r.shares}} 股</span><span>费用 {{r.fees??'待核'}} 元</span><span>成交后现金 {{r.cash_after??'待核'}}</span><span v-if="r.pnl!=null">已实现 {{signed(r.pnl)}}</span><span>{{r.reason}}</span>
              </template>
              <template v-else>
                <span>信号 #{{r.signal_id}} · {{r.industry || r.source}}</span>
                <span v-for="(event,i) in r.events" :key="i"><b>{{event.at.slice(5,10)}} {{time(event.at)}} {{event.label}}</b>　{{event.reason}}</span>
                <template v-if="r.round">
                  <span v-if="r.round.bar_count!=null">判定用线 {{r.round.bar_count}} 根</span>
                  <span v-if="r.round.bar_at">信号柱 {{time(r.round.bar_at)}} · {{r.round.bar_close}} 元 · {{r.round.source}}</span>
                  <span v-if="r.round.sample!=null">同轮市场 {{time(r.round.market_at)}} · 有效 {{r.round.sample}} 只</span>
                  <span v-if="r.round.breadth_pct!=null">上涨占比 {{r.round.breadth_pct}}%</span>
                </template>
                <span v-if="r.closed && r.raw_state==='waiting'">原记录 waiting · 窗口已关闭</span>
              </template>
            </section>
          </div>
          <PagerBar :pager="pager"/>
        </div>
        <EmptyState v-else compact :title="search?'没有匹配的股票':tab==='next' ? next?.reason || '名单待冻结' : filter==='fills' ? '未查到同日模拟成交' : '当日没有对应记录'"/>
      </template>
    </template>
  </section>
</template>
<script setup>
import {useArchiveRefresh} from './liveArchiveRefresh.js'
import {ref,computed,watch,onBeforeUnmount} from 'vue'
import axios from 'axios'
import {usePager} from './pager.js'
import PagerBar from './PagerBar.vue'
import LoadingSkeleton from './LoadingSkeleton.vue'
import EmptyState from './EmptyState.vue'
const props=defineProps({day:String,process:Boolean,single:String})
const emit=defineEmits(['stock','open'])
const report=ref(null), error=ref(''), busy=ref(false),tab=ref('next'),filter=ref('strategy'),search=ref(''),opened=ref('')
useArchiveRefresh('daily-review',()=>({day:props.day}),{report,busy,error})
const dec=computed(()=>report.value?.decisions), health=computed(()=>dec.value?.health||{})
const next=computed(()=>report.value?.next_session), follow=computed(()=>report.value?.follow),exp=computed(()=>report.value?.holdout),market=computed(()=>report.value?.market)
const phase=computed(()=>({preview:'竞价预案',reconstructed:'按历史重建',recorded:'竞价实收'})[next.value?.phase]||'名单待核')
const views=computed(()=>[
 {id:'next',title:'次日入选依据',value:next.value?.strategy_count==null?'待核':next.value.strategy_count+' 只',note:phase.value+' · '+(next.value?.total??'待核')+' 只'},
 {id:'decisions',title:'交易决策',value:dec.value.items.length+' 只',note:'已结束 '+dec.value.closed+' · 买入 '+(dec.value.account.buys??'待核')},
 {id:'follow',title:'淘汰后表现',value:follow.value.items.some(r=>['rose','fell','flat'].includes(r.classification))?(follow.value.counts.rose||0)+' 只走高':'待核',note:follow.value.end ? follow.value.start.slice(5)+' → '+follow.value.end.slice(5):'等待下一交易日'},
 {id:'compare',title:'策略对照',value:exp.value.status==='frozen'?'冻结中':exp.value.metrics?'已核验':'待验证',note:'数据达标 '+exp.value.passing_days+' / '+exp.value.required_days+' 日'},
])
const metrics={net_return_pct:'净收益 %',max_drawdown_pct:'回撤 %',trade_count:'交易数',win_rate_pct:'胜率 %',payoff_ratio:'盈亏比',expectancy_yuan:'期望元',max_loss_streak:'最长连亏',profitable_month_pct:'盈利月 %'}
const kinds={bought:'模拟买入',blocked:'受阻',setup:'形态未达',data_gap:'缺证据',pending:'观察中',unknown:'待核验',other:'未入场'}
const moves={rose:'未买后走高',fell:'未买后回落',flat:'走平',held:'有买入',unverified:'证据不足',missing:'日线缺失'}
const filters=computed(()=>{
 if(!dec.value)return []
 const counts=(all,options,stats)=>[{key:'all',name:'全部',count:all},...Object.entries(options).filter(([k])=>stats[k]).map(([key,name])=>({key,name,count:stats[key]}))]
 if(tab.value==='next')return [{key:'strategy',name:'策略候选',count:next.value?.strategy_count??'待核'},{key:'auction',name:'竞价监测',count:next.value?.total??'待核'}]
 if(tab.value==='follow')return counts(follow.value.items.length,moves,follow.value.counts)
 return [...counts(dec.value.items.length,kinds,dec.value.breakdown),{key:'fills',name:'买卖流水',count:dec.value.orders.length}]
})
const rows=computed(()=>{
 const d=dec.value,k=filter.value
 if(!d)return []
 let items=[]
 if(tab.value==='next')items=(k==='strategy'?next.value?.strategy_items:next.value?.items)||[]
 if(tab.value==='decisions')items=k==='fills'?d.orders:d.items.filter(r=>k==='all'||r.kind===k)
 if(tab.value==='follow')items=follow.value.items.filter(r=>k==='all'||r.classification===k)
 return items.filter(r=>(r.code+(r.name||'')).includes(search.value))
})
const pager=usePager(rows,6,{resetOn:[tab,filter,search,()=>props.day]})
const time=t=>t?.slice(11,19)||'待核'
const signed=(x,u='')=>Number.isFinite(x)?(x>0?'+':'')+x.toFixed(2)+u:'待核'
const tone=x=>x>0?'red':x<0?'green':''
const keyOf=r=>[r.code,r.at,r.signal_id,r.side,r.action].join('|')
const tag=r=>r.kind==='data_gap'||r.kind==='blocked'?'amber':r.kind==='bought'||r.strategy_selected?'blue':''
function toggle(r){opened.value=opened.value===keyOf(r)?'':keyOf(r)}
function stock(r){emit('stock',{code:r.code,name:r.name,day:tab.value==='follow'?follow.value.start:props.day})}
function show(v){tab.value=v;filter.value=v==='next'?'strategy':'all';search.value='';opened.value=''}
function label(r){
 if(tab.value==='next')return filter.value==='auction'?r.group_label:r.industry||'观察池'
 if(tab.value==='follow')return moves[r.classification]
 if(filter.value==='fills')return ({open:'建仓',add:'加仓',reduce:'减仓',close:'平仓'})[r.action]||(r.side==='buy'?'买入':'卖出')
 return kinds[r.kind]||'待核'
}
const reason=r=>filter.value==='fills'?r.price+' 元 × '+r.shares+' 股 · '+r.reason:r.reason
const tail=r=>tab.value==='next'?(r.strategy_rank?'策略 #'+r.strategy_rank:'仅监测'):time(r.decision_at||r.at)
let controller
async function load(){
 controller?.abort()
 const request=controller=new AbortController()
 busy.value=true;error.value=''
 try {
  const {data}=await axios.get('/api/workbench/daily-review',{params:{day:props.day},signal:request.signal,timeout:8500})
  if(!request.signal.aborted && data.day===props.day)report.value=data
 }catch{if(!request.signal.aborted)error.value='研究记录暂不可读'}
 finally{if(controller===request)busy.value=false}
}
watch(()=>props.day,()=>{report.value=null;show(props.single || (props.process?'decisions':'next'));load()},{immediate:true})
watch(filter,()=>{opened.value='';search.value=''})
onBeforeUnmount(()=>controller?.abort())
</script>
<style scoped>
.study-shortcuts{display:flex;align-items:center;flex-wrap:wrap;gap:4px 12px;margin-inline-start:auto}
.lens-market .study-shortcuts button{color:var(--accent);padding:4px 0;font-size:13px}
.daily-research{min-width:0;margin-bottom:14px;font-variant-numeric:tabular-nums}
.daily-research h3 small,.lens-item small,.daily-research small{font-size:12px;color:var(--text-2);font-weight:400}
.lens-market,.lens-options,.lens-controls,.lens-caption,.experiment,.lens-metrics div,.lens-detail{display:flex;align-items:center;gap:8px;flex-wrap:wrap;min-width:0}
.lens-market{margin-top:10px;gap:6px 16px}
.lens-market button,.lens-code,.lens-proof,.lens-options button,.lens-tabs button{border:0;background:none;color:var(--text);cursor:pointer;text-align:left;font:inherit}
.lens-market button{font-size:13px;color:var(--text-2);padding:0}
.lens-market b{color:var(--violet)}
.lens-tabs{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;margin:10px 0 14px}
.lens-tabs button{display:grid;gap:5px;padding:12px 16px;color:var(--text-2);font-size:13px;border:1px solid var(--line);border-radius:10px;background:var(--surface-2);transition:background .15s,border-color .15s}
.lens-tabs strong{font-size:20px;color:var(--text);font-weight:650}
.lens-tabs button:nth-child(2){--tab-tone:var(--teal)}
.lens-tabs button:nth-child(3){--tab-tone:var(--violet)}
.lens-tabs button:nth-child(4){--tab-tone:var(--warn)}
.lens-tabs button:hover,.lens-tabs button[aria-pressed=true]{border-color:var(--tab-tone,var(--accent));background:color-mix(in srgb,var(--tab-tone,var(--accent)) 9%,var(--surface))}
.lens-tabs button[aria-pressed=true] strong{color:var(--tab-tone,var(--accent))}
.lens-controls{justify-content:space-between;gap:8px}
.lens-controls input{width:155px;min-height:36px;border:1px solid var(--line);border-radius:8px;background:var(--surface);padding:0 12px;color:var(--text)}
.lens-options button{background:var(--surface-2);border-radius:7px;padding:6px 10px;font-size:13px}
.lens-options button[aria-pressed=true]{background:var(--accent-soft);color:var(--accent)}
.lens-caption{margin:10px 0;color:var(--text-2);font-size:12px;gap:4px 14px}
.lens-list{border-top:1px solid var(--line)}
.lens-item{display:grid;grid-template-columns:160px minmax(0,1fr);border-bottom:1px solid var(--line-soft,var(--line))}
.lens-code,.lens-proof{display:flex;align-items:center;gap:10px;min-width:0;min-height:44px;padding:6px 8px;font-size:13px}
.lens-code:hover,.lens-item:has(.lens-proof:hover) .lens-code{color:var(--accent)}
.lens-item:hover{background:var(--surface-2)}
.lens-proof b,.experiment span{border-radius:6px;background:var(--info-soft);color:var(--info);font-size:12px;font-weight:550;padding:4px 8px;flex:none}
.lens-proof .amber,.experiment span{color:var(--warn);background:var(--warn-soft)}
.lens-proof .blue{color:var(--accent);background:var(--accent-soft)}
.lens-proof span{flex:1;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;color:var(--text-2)}
.lens-proof i{font-style:normal;color:var(--text-3)}
.lens-detail{grid-column:1/-1;padding:12px 16px;background:var(--surface-2);font-size:13px;color:var(--text-2);gap:8px 20px}
.lens-detail b{color:var(--text)}
.experiment,.lens-metrics div{padding:12px 0;gap:12px;font-size:13px}
.daily-research .red{color:var(--up)}.daily-research .green{color:var(--down)}
@media(max-width:760px){
 .lens-tabs{grid-template-columns:repeat(2,minmax(0,1fr));gap:8px}
 .lens-market{gap:0 10px}
 .lens-market button{font-size:12px}
 .daily-research .wb-panel-title>span{display:none}
 .lens-caption{line-height:1.5}
 .lens-tabs button{padding:9px 10px}
 .lens-tabs strong{font-size:17px}
 .lens-controls input{width:100%}
 .lens-item{grid-template-columns:86px minmax(0,1fr)}
 .lens-code{flex-direction:column;align-items:start;gap:2px;padding-inline:0}
 .lens-proof{display:grid;grid-template-columns:auto minmax(0,1fr) auto;gap:3px 5px;padding-inline:0}
 .lens-proof span{grid-column:1/-1;grid-row:2}
 .lens-proof small,.lens-proof strong{text-align:right}
 .lens-caption{gap:6px 10px}
}
</style>
