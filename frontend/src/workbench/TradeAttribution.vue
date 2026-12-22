<template>
  <section class="study-view attribution" aria-label="交易归因">
    <LoadingSkeleton v-if="busy" label="核对成交与持仓…"/>
    <EmptyState v-else-if="!report?.total" :title="error || report?.reason || '当日无可核验的账户记录'">
      <button class="study-link" @click="reload">重新读取</button>
    </EmptyState>
    <template v-else>
      <nav class="study-actions" aria-label="交易归因视图">
        <button type="button" :aria-pressed="!rhythm" @click="rhythm=false">盈亏拆解</button>
        <button type="button" :aria-pressed="rhythm" @click="rhythm=true">持仓节奏</button>
      </nav>
      <HoldingRhythm v-if="rhythm" :report="report" @stock="emit('stock',$event)"/>
      <template v-else>
      <section class="study-card">
        <div class="study-head">
          <h3>盈亏拆解 <small>元 · {{stamp(report.as_of)}}</small></h3>
          <div class="study-actions">
            <button :aria-pressed="!daily" @click="daily=false">累计</button>
            <button :aria-pressed="daily" @click="daily=true">当日</button>
          </div>
          <span class="study-pill" :class="reconciled?'study-ok':'study-warn'">{{reconciled?'账差 '+money(totals.difference)+' 元':'账目待核'}}</span>
        </div>
        <dl class="study-stats">
          <div><dt>毛盈亏</dt><dd :class="tone(totals.gross)">{{signed(totals.gross)}}</dd></div>
          <div><dt>减 · 费用含滑点</dt><dd>{{money(totals.fees)}}</dd></div>
          <div><dt>净盈亏</dt><dd :class="tone(totals.net)">{{signed(totals.net)}}</dd></div>
          <div><dt>已实现</dt><dd :class="tone(totals.realized)">{{signed(totals.realized)}}</dd></div>
          <div><dt>{{daily?'浮盈变化':'未实现'}}</dt><dd :class="tone(totals.unrealized)">{{signed(totals.unrealized)}}</dd></div>
        </dl>
        <div class="profit-track" ref="chart" v-if="report.series.length" aria-label="每日净盈亏，点击切换复盘日">
          <button v-for="v in report.series" :key="v.day" class="study-cell" :title="v.day+' · '+signed(v.net,' 元')"
            :aria-pressed="v.day===day" @click="emit('date',v.day)">
            <i :class="tone(v.net)" :style="{height:relativeWidth(v.net,range*3.6)}"></i>
            <small>{{shortDay(v.day)}}</small>
          </button>
        </div>
        <details class="study-note" :open="report.gaps.length>0">
          <summary><template v-if="report.total.fills">累计成交 {{report.ledger?.matched}} / {{report.total.fills}} 笔核对相符</template><template v-else>尚无模拟成交</template> · 平仓 {{report.total.closed}} 笔 · {{report.total.wins}} 盈 {{report.total.losses}} 亏 · {{report.gaps.length?'有待核项':'查看执行质量'}}</summary>
          <p v-if="report.execution">有效报价 {{report.execution.fresh_quotes}} 笔 · 最长报价时差 {{report.execution.max_quote_age_seconds??'待核'}} 秒 · 重复买入信号 {{report.execution.duplicate_signals.length}} 个 · 独立委托价 {{report.execution.order_prices}} 笔</p>
          <p v-for="g in report.gaps" :key="g">{{g}}</p>
        </details>
      </section>

      <div class="study-columns">
        <section class="study-card" ref="table">
          <div class="study-head">
            <div class="study-actions" aria-label="归因维度">
              <button v-for="(title,k) in dimensions" :key="k" :aria-pressed="axis===k" @click="axis=k">{{title}}</button>
            </div>
            <button class="study-link" @click="desc=!desc">{{desc?'收益优先 ↓':'亏损优先 ↑'}}</button>
          </div>
          <template v-if="axis==='positions'">
            <button v-for="r in pager.rows" :key="r.position_id" :aria-pressed="selected?.position_id===r.position_id"
              class="study-cell profit-row" @click="select(r)">
              <span><b>{{r.name}}</b><small>{{r.code}}</small></span>
              <span><small>{{shortDay(r.entry_at)}} → {{r.exit_at?shortDay(r.exit_at):'在持'}}</small>{{r.setup || r.source}}</span>
              <span class="profit-bar"><i :class="tone(r[field])" :style="{width:relativeWidth(r[field],peak*2)}"></i></span>
              <b :class="tone(r[field])">{{signed(r[field])}}</b>
            </button>
            <PagerBar v-if="pager.total" :pager="pager"/>
            <p class="study-pad" v-else>{{daily?'当日没有成交或持仓变动':'尚未记录模拟成交'}}</p>
          </template>
          <template v-else>
            <p class="study-pad" v-if="!grouped.length">该区间没有可归因的记录</p>
            <table class="study-tabular" v-else>
              <thead><tr><th>{{dimensions[axis]}}</th><th>累计笔数</th><th>平仓</th><th>累计胜率</th><th>{{daily?'当日':'累计'}}净额</th></tr></thead>
              <tbody>
                <tr v-for="g in grouped" :key="g.label">
                  <td>{{g.label}}</td><td>{{g.count}}</td><td>{{g.closed}}</td>
                  <td>{{g.win_rate==null?(g.closed?'待核':'未平仓'):g.win_rate+'%'}}</td><td :class="tone(g[field])">{{signed(g[field])}}</td>
                </tr>
              </tbody>
            </table>
            <p class="study-note">{{axis==='exits'?'仅已平仓，不含持仓变动。':''}}笔数与胜率按截至所选日的交易统计。{{axis==='holding'?report.basis.holding:''}}</p>
          </template>
        </section>
        <section ref="trace" v-if="selected" class="study-card fill-trace">
          <div class="study-head">
            <h3>{{selected.name}} <small>{{selected.code}}</small></h3>
            <span class="study-pill">{{selected.industry || selected.source}}</span>
            <button class="study-link to-grid" @click="focusBlock(table)">返回 ↑</button>
          </div>
          <div class="study-note">{{selected.source}} · {{selected.setup || selected.strategy}} · 持有 {{selected.holding_days??'待核'}} 日 · 累计净额 <b :class="tone(selected.net)">{{signed(selected.net)}}</b></div>
          <p v-if="daily || selected.shares" class="study-note">当日贡献 <b :class="tone(selected.daily_net)">{{signed(selected.daily_net)}}</b> 元<template v-if="selected.shares"> · 余 {{selected.shares}} 股 × {{money(selected.mark)}} 元</template></p>
          <article v-for="f in selected.fills" :key="f.order_id" class="fill">
            <button class="study-cell" :title="'打开 '+f.at.slice(0,10)+' 成交分时'" @click="emit('stock',{code:selected.code,name:selected.name,day:f.at.slice(0,10)},f)">
              <b :class="f.side==='buy'?'study-up':'study-down'">{{actions[f.action]}}</b> {{stamp(f.at)}} <strong>{{money(f.price)}} × {{f.shares}} 股</strong> ↗
            </button>
            <p>{{f.reason || '原因未记录'}} <b v-if="f.pnl!=null" :class="tone(f.pnl)">{{signed(f.pnl,' 元')}}</b></p>
            <p v-if="f.trigger_price!=null">触发 {{money(f.trigger_price)}} · 成交差 {{signed(f.price_delta)}} 元</p>
            <p v-if="f.sector_count!=null">同行业涨停 {{f.sector_count}} 家 · 市场上涨占比 {{f.breadth_pct??'待核'}}{{f.breadth_pct==null?'':'%'}}</p>
            <details>
              <summary>费用 {{money(f.fees)}} 元 · 余 {{f.shares_after}} 股 · 成交明细</summary>
              <p>委托价 {{f.order_price==null?'未独立记录':money(f.order_price)}} · 报价 {{f.quote_at?.slice(11,19) || '待核'}} · 时差 {{f.quote_age_seconds??'待核'}} 秒</p>
              <p>成交前可卖 {{f.sellable_before??'待核'}} 股 · 成交后现金 {{money(f.cash_after)}} 元</p>
              <p>信号 {{f.signal_id??'未记录'}} · {{f.ledger_matched?'流水一致':'流水待核'}}</p>
            </details>
          </article>
          <div class="study-note" v-if="selected.follow_up?.length">
            平仓后涨跌 · 前复权收盘对照（可含事后补数，不计模拟盈亏）
            <div class="after-exit">
              <span v-for="p in selected.follow_up" :key="p.offset" :title="p.day"><small>+{{p.offset}} 日</small>
                <b :class="tone(p.change_pct)">{{p.change_pct==null?(p.status==='pending'?'未到':'待核'):signed(p.change_pct,'%')}}</b></span>
            </div>
          </div>
        </section>
        <section class="study-card" v-else>
          <div class="study-head"><h3>{{shortDay(day)}} · 账户变动</h3></div>
          <p class="study-pad">{{report.daily.buys}} 买 · {{report.daily.sells}} 卖 · 净额 {{signed(report.daily.net)}} 元</p>
        </section>
      </div>
      <section v-if="report.obstacles.length" class="study-card blocks">
        <div class="study-head"><h3>{{shortDay(day)}} · 未成交原因</h3><small>买入按信号，卖出按受阻轮次</small></div>
        <details v-for="v in report.obstacles" :key="v.side+v.reason">
          <summary><span class="study-pill study-warn">{{v.side==='buy'?'买入':'卖出'}} {{v.count}}</span> {{v.reason}} · {{v.last_at?.slice(11,19)}}</summary>
          <button v-for="c in v.codes" :key="c" class="study-link" @click="emit('stock',{code:c,day})">{{c}} ↗</button>
        </details>
      </section>
      </template>
    </template>
  </section>
</template>

<script setup>
import {useArchiveRefresh} from './liveArchiveRefresh.js'
import {computed,ref,watch,nextTick} from 'vue'
import {maxAbs,money,relativeWidth,shortDay,signed,stamp,tone,useStudyReport} from './studyViews.js'
import {useWorkbenchContext} from './workbenchContext.js'
import {usePager} from './pager.js'
import PagerBar from './PagerBar.vue'
import LoadingSkeleton from './LoadingSkeleton.vue'
import EmptyState from './EmptyState.vue'
import HoldingRhythm from './HoldingRhythm.vue'

const props=defineProps({day:{type:String,required:true},snapshot:String})
const emit=defineEmits(['stock','date'])
const {report,busy,error,reload}=useStudyReport('trade-attribution',()=>({day:props.day}))
useArchiveRefresh('trade-attribution',()=>({day:props.day}),{report,busy,error},{
  sourceChanged:()=>props.snapshot && Date.parse(props.snapshot)>Date.parse(report.value?.as_of),
})
const dimensions={positions:'个股',groups:'来源',setups:'形态',holding:'持有期',exits:'离场'}
const actions={open:'建仓',add:'加仓',reduce:'减仓',close:'平仓'}
const {axis,daily,desc}=useWorkbenchContext().attributionPrefs
const choice=ref(''),rhythm=ref(false)
const chart=ref(null),table=ref(null),trace=ref(null)
const totals=computed(()=>daily.value?report.value?.daily:report.value?.total)
const reconciled=computed(()=>report.value?.status==='ready' && report.value.ledger?.consistent && Number.isFinite(totals.value?.difference) && Math.abs(totals.value.difference)<=1)
const field=computed(()=>daily.value?'daily_net':'net')
const range=computed(()=>maxAbs(report.value?.series || [],'net'))
function compare(a,b){
  const x=a[field.value],y=b[field.value]
  return x==null?1:y==null?-1:desc.value?y-x:x-y
}
const grouped=computed(()=>{
  const groups=report.value?.[axis.value]||[]
  if(!daily.value)return [...groups].sort(compare)
  const active=new Set(rows.value.map(r=>({groups:r.source,setups:r.setup,holding:r.holding_days!=null?r.holding_days+' 日':null,exits:r.exit_reason})[axis.value]||'未记录'))
  return groups.filter(g=>active.has(g.label)).sort(compare)
})
const rows=computed(()=>[...(report.value?.positions||[])].filter(p=>!daily.value || p.traded_today || p.shares || p.daily_net).sort(compare))
const peak=computed(()=>maxAbs(rows.value,field.value))
const pager=usePager(rows,10,{resetOn:[daily,desc,()=>props.day]})
const selected=computed(()=>pager.rows.find(r=>r.position_id===choice.value) || pager.rows[0])
watch([report,rhythm],async([r,mode],[prev,old])=>{
  if(r && prev?.day===r.day && mode===old)return
  await nextTick()
  if(chart.value)chart.value.scrollLeft=chart.value.scrollWidth
})
function focusBlock(el){
  if(el && matchMedia('(max-width:1130px)').matches)el.scrollIntoView({block:'start'})
}
function select(r){choice.value=r.position_id;focusBlock(trace.value)}
</script>
<style scoped>
.attribution{--study:var(--teal);--study-wash:var(--teal-soft);grid-template-columns:minmax(0,1fr)}
.attribution .study-stats{--n:5}
@media(max-width:750px){.attribution .study-stats>div:nth-child(3){grid-column:1/-1;grid-template-columns:auto 1fr;align-items:center}.attribution .study-stats>div:nth-child(3) dd{text-align:right}}
.attribution .study-card{scroll-margin-top:135px}
.profit-track{display:flex;align-items:center;overflow-x:auto;padding:0 12px;gap:2px}
.profit-track button{flex:1 0 48px;position:relative;display:flex;align-items:flex-end;justify-content:center;height:72px;padding:4px 0;background:linear-gradient(transparent 32px,var(--line) 32px 33px,transparent 33px)}
.profit-track i{position:absolute;bottom:40px;width:min(22px,70%);max-height:31px;background:currentColor;border-radius:3px 3px 0 0}
.profit-track i.study-down{bottom:auto;top:32px;max-height:20px;border-radius:0 0 3px 3px}
.profit-track button[aria-pressed=true]{box-shadow:inset 0 -2px var(--study)}
.profit-row{display:grid;grid-template-columns:1.1fr 1.1fr 1.5fr 90px;align-items:center;gap:8px;border-bottom:1px solid var(--line-soft);width:100%;padding:7px 14px;min-height:48px;font-size:13px}
.profit-row small{display:block;font-size:12px}
.profit-row>b{text-align:right}
.profit-bar{position:relative;height:17px;background:linear-gradient(to right,transparent 49.5%,var(--text-3) 49.5% 50.5%,transparent 50.5%)}
.profit-bar i{position:absolute;height:10px;top:3px;left:50%;background:currentColor;border-radius:0 3px 3px 0}
.profit-bar i.study-down{left:auto;right:50%;border-radius:3px 0 0 3px}
.fill{border-top:1px solid var(--line-soft);padding:6px 12px 10px;line-height:1.7}
.fill :is(p,details){color:var(--text-2);font-size:13px}
.fill button{display:flex;gap:6px;align-items:center;width:100%;min-height:36px;padding:3px 0;font-size:13px;flex-wrap:wrap}
.fill strong{margin-left:auto}
.fill summary,.blocks summary{cursor:pointer;line-height:1.5;padding:8px 0}
.after-exit{display:grid;grid-template-columns:repeat(5,1fr);margin-top:6px}
.after-exit span{display:grid}
.blocks{--study:var(--warn)}
.blocks details{padding:0 12px;border-top:1px solid var(--line-soft);font-size:13px}
@media(min-width:1131px){.to-grid{display:none}}
@media(max-width:550px){.profit-row{grid-template-columns:1fr 1.2fr 1fr;padding:6px 10px}.profit-bar{display:none}}
</style>
