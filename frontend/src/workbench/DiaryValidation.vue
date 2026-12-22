<template>
  <section class="study-view diary-validation" aria-label="涨停历史验证">
    <div class="study-tools">
      <div class="study-actions" aria-label="验证样本">
        <button v-for="(name,k) in sources" :key="k" :aria-pressed="source===k" @click="source=k">{{ name }}</button>
      </div>
      <div class="study-actions" aria-label="模拟入场">
        <button v-for="(name,k) in modes" :key="k" :aria-pressed="mode===k" @click="mode=k">{{ name }}</button>
        <span class="study-pill">研究专用</span>
      </div>
    </div>
    <LoadingSkeleton v-if="busy"/>
    <EmptyState v-else-if="error || !active" :title="error || report?.reason || '尚无验证记录'">
      <button class="study-link" @click="reload">重试</button>
    </EmptyState>
    <template v-else>
      <div class="study-tools">
        <small>{{ report.start }} 至 {{ report.last_entry }} 入场 · 结算截至 {{ report.cutoff }}</small>
        <small>每组按可比样本选均值最高的持有期 · 已扣费和滑点</small>
      </div>
      <div class="validation-cards" aria-label="研究组合">
        <button v-for="group in report.groups" :key="group.id" class="study-cell model"
            :aria-pressed="active.id===group.id" @click="select(group)">
          <strong>{{ group.name }}</strong>
          <span v-if="group.best" class="model-stat"><b :class="tone(group.best.mean)">{{ signed(group.best.mean,'%') }}</b> T+{{group.best.h}}</span>
          <span v-else>暂无完整样本</span>
          <small>可比 {{ group.common }} 笔 · {{ group.days }} 个买入日</small>
        </button>
      </div>
      <div class="validation-layout">
        <section class="study-card">
          <div class="study-head"><h3>持有天数 · {{active.name}}</h3>
            <span v-if="active.days<10 || active.common<30" class="study-pill study-warn">样本少</span>
            <span v-else-if="active.best?.mean<0" class="study-pill study-warn">全部期限平均亏损</span>
          </div>
          <div class="study-note">{{ active.rule }}</div>
          <template v-if="active.best">
            <div class="holding-grid header"><span>持有</span><span>净收益均值</span><span>中位数</span><span>胜率</span><span>延后卖出</span></div>
            <button v-for="x in active.curve" :key="x.h" class="holding-grid study-cell" :aria-pressed="period===x.h" @click="period=x.h">
              <span>T+{{x.h}}</span>
              <b :class="tone(x.mean)"><i :style="{width:relativeWidth(x.mean,maxMove)}"/>{{ signed(x.mean,'%') }}</b>
              <span :class="tone(x.median)">{{ signed(x.median,'%') }}</span>
              <span>{{ x.win_rate.toFixed(1) }}%</span>
              <span>{{ x.delayed }} 笔</span>
            </button>
            <div class="period-details" v-if="point">
              <span>按买入日等权 <b :class="tone(point.daily)">{{ signed(point.daily,'%') }}</b></span>
              <span>双倍滑点 <b :class="tone(point.stress)">{{ signed(point.stress,'%') }}</b></span>
              <span>同期可结算 {{point.settled}} 笔 <b :class="tone(point.all_mean)">{{signed(point.all_mean,'%')}}</b></span>
              <span>未到期 {{point.immature}} · 未结 {{point.unsettled}} · 延后 {{point.delayed}}</span>
            </div>
          </template>
          <p v-else class="study-note">尚无覆盖全部持有期的成交。</p>
        </section>
        <section class="study-card">
          <div class="study-head"><h3>从候选到退出</h3><span class="study-pill">{{ modes[mode] }}</span></div>
          <div class="funnel">
            <div v-for="[label,n] in counts" :key="label">
              <span>{{label}}</span><span class="rail"><i :style="{width:relativeWidth(n,active.signals)}"/></span><b>{{n}}</b>
            </div>
          </div>
          <div class="outcomes">
            <div v-for="[label,n] in rejected" :key="label"><span>{{label}}</span><b>{{n}}</b></div>
            <div><span>尚未到 T+10</span><b>{{active.pending}}</b></div>
            <div><span>受阻或缺资料等</span><b>{{active.unresolved}}</b></div>
            <div v-if="active.matched_total"><span>抢筹榜量价核对</span><b>{{active.matched}} / {{active.matched_total}}</b></div>
          </div>
          <p class="study-note">{{ mode==='open'?'首分钟收盘不低于竞价，按下一分钟成交均价估算。':'前晚确定候选，按竞价撮合价估算。' }} 拟买时涨停不排队，无法还原真实委托顺序。</p>
          <details class="study-note">
            <summary>成交、费用和样本口径</summary>
            <p>每个信号独立测算，单笔上限 {{money(report.budget)}} 元，最多占对应成交量的 {{report.participation*100}}%。不同组可包含同一只股票。沪深非 ST，次日起可卖。收盘跌停、停牌或容量不足最多延后 3 个交易日。</p>
            <p>佣金万三、每边至少 5 元，过户费万分之 0.1，卖出印花税万五，双边各计 0.1% 滑点。可比样本要求 T+1 到 T+10 均能结算。同期可结算包含只完成当前持有期的样本。</p>
            <p>旧档题材来自事后归档，日记行业来自同日收件。用 09:30 单价分钟记录核对竞价。单笔净收益不代表账户收益。</p>
          </details>
        </section>
      </div>
      <section v-if="active.examples.length" class="study-card">
        <div class="study-head"><h3>近期样本 · T+{{period}}</h3><small>点股票查看拟买入日行情</small></div>
        <button class="study-cell verification-row" v-for="r in active.examples" :key="r.entry+r.code" @click="emit('stock',{code:r.code,name:r.name,day:r.entry})">
          <span>{{ r.entry }}</span><span><strong>{{r.name}}</strong> <small>{{r.code}}</small></span>
          <span v-if="r.auction">竞价 {{money(r.auction)}} <small :class="tone(r.gap)">{{signed(r.gap,'%')}}</small></span><span v-else>竞价待核</span>
          <span>{{r.price ? money(r.price)+' × '+r.qty+' 股' : r.status}}</span>
          <b v-if="r.net" :class="tone(r.net[period-1])">{{signed(r.net[period-1],'%')}}{{r.delay[period-1]?' · 延后'+r.delay[period-1]+'日':''}}</b>
          <small v-else>{{r.price?'未入可比组':'未买入'}}</small>
        </button>
      </section>
    </template>
  </section>
</template>

<script setup>
import {computed,ref,watch} from 'vue'
import LoadingSkeleton from './LoadingSkeleton.vue'
import EmptyState from './EmptyState.vue'
import {useStudyReport,money,signed,tone,relativeWidth} from './studyViews.js'
const props=defineProps({day:{type:String,required:true}})
const emit=defineEmits(['stock'])
const sources={archive:'历史题材 · 2024 起',diary:'日记行业 · 2026.09 起'}
const modes={auction:'竞价预挂',open:'开盘确认'}
const source=ref('archive'),mode=ref('open'),choice=ref('repair'),period=ref(1)
const {report,busy,error,reload}=useStudyReport('limit-diary/validation',()=>props.day?{day:props.day,source:source.value,mode:mode.value}:null)
const active=computed(()=>report.value?.groups?.find(x=>x.id===choice.value))
const counts=computed(()=>[['候选',active.value.signals],['模拟买入',active.value.filled],['可比样本',active.value.common]])
const rejected=computed(()=>Object.entries(active.value.outcomes).filter(([k])=>k!=='模拟成交').sort((a,b)=>b[1]-a[1]))
const point=computed(()=>active.value?.curve.find(x=>x.h===period.value))
const maxMove=computed(()=>Math.max(.01,...active.value.curve.map(x=>Math.abs(x.mean))))
function select(group){choice.value=group.id;period.value=group.best?.h || 1}
watch(active,group=>{if(group)select(group)})
</script>

<style scoped>
.validation-cards,.validation-layout,.model,.holding-grid,.verification-row,.funnel>div{display:grid;gap:10px;align-items:center}
.validation-cards{grid-template-columns:repeat(4,minmax(0,1fr))}
.validation-cards .model{gap:5px;border:1px solid var(--line);border-radius:10px;background:var(--surface);padding:14px}
.model-stat{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;font-size:13px;color:var(--text-2)}
.model-stat b{font-size:21px}
.validation-layout{grid-template-columns:minmax(0,1.75fr) minmax(275px,1fr);align-items:start}
.holding-grid{grid-template-columns:50px minmax(110px,1.35fr) 1fr .85fr 1fr;text-align:right;padding:6px 12px;font-size:13px;min-height:40px;width:100%;border-bottom:1px solid var(--line-soft)}
.holding-grid.study-cell{text-align:right}
.header{background:var(--surface-3);color:var(--text-2);font-size:12px}
.holding-grid>:first-child{text-align:left}
.holding-grid b{position:relative;padding:4px}
.holding-grid i{position:absolute;right:0;inset-block:0;background:currentColor;opacity:.12;border-radius:4px}
.period-details{display:flex;flex-wrap:wrap;padding:12px;gap:8px 16px;font-size:13px}
.funnel,.outcomes{padding:8px 14px}
.funnel>div{grid-template-columns:68px 1fr 48px;min-height:36px;font-size:13px}
.funnel b{text-align:right}
.rail{background:var(--surface-3);height:8px;border-radius:6px;overflow:hidden}
.rail i{display:block;background:var(--accent);height:100%}
.funnel>div:last-child i{background:var(--teal)}
.outcomes>div{display:flex;justify-content:space-between;border-top:1px solid var(--line-soft);padding:6px 0;color:var(--text-2);font-size:13px}
.verification-row{grid-template-columns:100px 1fr 1fr 1fr .8fr;width:100%;font-size:13px;padding:10px 14px;border-bottom:1px solid var(--line-soft)}
.verification-row>:last-child{text-align:right}
@media(max-width:1080px){.validation-layout{grid-template-columns:1fr}.validation-cards{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(max-width:710px){
.validation-cards .model{padding:10px}.model-stat b{font-size:17px}
.holding-grid{grid-template-columns:36px 1fr 1fr .75fr;font-size:12px;padding:6px;gap:3px}
.holding-grid>:last-child{display:none}.holding-grid b{padding:3px 0}
.verification-row{grid-template-columns:1fr 1fr;gap:6px;padding:9px;font-size:12px;overflow-wrap:anywhere}
.verification-row>:last-child{text-align:left;grid-column:1/-1}
}
</style>
