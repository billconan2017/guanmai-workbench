<template>
  <section class="study-view lab" aria-label="策略实验室">
    <LoadingSkeleton v-if="busy" label="核对数据与研究记录…"/>
    <EmptyState v-else-if="!report" :title="error || '暂无验证记录'"><button class="study-link" @click="reload">重新读取</button></EmptyState>
    <template v-else>
      <section class="study-card gate-board">
        <header class="study-head">
          <h3>数据门槛</h3>
          <span class="study-pill" :class="frozen?'study-warn':'study-ok'">{{frozen?'策略冻结':'只读研究'}} · {{gate.start?shortDay(gate.start)+' 起计':'计入期'}}达标 {{gate.passing_days}} / {{gate.required_days}} 日</span>
          <small>截止 {{day}} · 不自动启用</small>
        </header>
        <div v-if="gate.rows.length" class="checks">
          <div class="gate-row keys"><strong>交易日</strong><span v-for="c in gate.rows[0].cells" :key="c.key" :title="c.title">{{titles[c.key] || c.title}}</span></div>
          <div class="gate-row" v-for="r in gate.rows" :key="r.day">
            <strong>{{shortDay(r.day)}}</strong>
            <button v-for="c in r.cells" :key="c.key" :class="c.pass==null?'na':c.pass?'pass':'fail'"
              :aria-label="r.day+' '+c.title+' '+label(c)" :title="c.title+' · '+c.value"
              :aria-pressed="chosen?.item===c" @click="cell={day:r.day,item:c}">{{label(c)}}</button>
          </div>
        </div>
        <div class="study-note" v-if="chosen">
          <b>{{shortDay(chosen.day)}} · {{chosen.item.title}}</b>　{{chosen.item.value}}
          <template v-if="chosen.item.detail && chosen.item.detail!==chosen.item.value"> · {{chosen.item.detail}}</template>
        </div>
        <p v-else class="study-note">{{gate.blockers.join(' · ') || '尚无逐日核验回执'}}</p>
      </section>
      <nav class="study-actions" aria-label="实验室视图">
        <button :aria-pressed="!registered" @click="registered=false">研究档案 {{report.summary.archive_count}}</button>
        <button :aria-pressed="registered" @click="registered=true">样本外验证 · {{report.summary.experiment_count?report.summary.verified_count+' / '+report.summary.experiment_count:'未登记'}}</button>
      </nav>
      <template v-if="!registered">
        <div class="study-columns" v-if="a">
          <section class="study-card" ref="list">
            <div class="study-head"><h3>历史探索</h3><small>对照样本与参数 · 不作业绩排名</small></div>
            <button class="study-cell archive" v-for="r in report.archives" :key="r.id" :aria-pressed="a.id===r.id" @click="choose(r)">
              <b>{{r.name}}</b><span>{{r.sample_count??'待核'}} {{r.sample_unit}}</span><small>{{r.start || '待核'}} — {{r.end || '待核'}}</small>
            </button>
          </section>
          <section class="study-card archive-info" ref="compare">
            <div class="study-head">
              <h3>档案对照</h3>
              <button class="study-link to-grid" @click="focusBlock(list)">返回列表 ↑</button>
            </div>
            <div class="study-pad archive-picks">
              <span>A</span><b>{{a.name}}</b><span>B</span>
              <select class="study-control" :value="b?.id||''" aria-label="选择对照档案" @change="second=$event.target.value">
                <option v-for="r in report.archives.filter(r=>r.id!==a.id)" :key="r.id" :value="r.id">{{r.name}}</option>
                <option v-if="!b" value="">暂无其他档案</option>
              </select>
            </div>
            <table class="study-tabular">
              <thead><tr><th>记录项</th><th>A</th><th v-if="b">B</th></tr></thead>
              <tbody>
                <tr v-for="item in compareRows" :key="item[0]">
                  <td>{{item[0]}}</td><td>{{item[1]??'未记录'}}</td>
                  <td v-if="b" :class="{'different':item[1]!=null && item[2]!=null && item[1]!==item[2]}">{{item[2]??'未记录'}}</td>
                </tr>
              </tbody>
            </table>
            <details class="study-note" v-for="r in [a,b].filter(Boolean)" :key="r.id">
              <summary>{{r.name}} · {{r.input_verified?'已核输入':'输入待核'}}</summary>
              <p>{{r.reason}}</p><p>{{r.source}} · {{r.generated_at?.slice(0,10)}}</p><p>SHA256 {{r.sha256}}</p>
              <p v-if="r.source_sha256">输入 SHA256 {{r.source_sha256}}</p>
            </details>
          </section>
        </div>
        <EmptyState v-else title="截止所选日没有可核验的研究档案"/>
        <p v-if="report.unavailable.length" class="study-note">校验未通过 · {{report.unavailable.join('、')}}</p>
      </template>
      <template v-else>
        <section class="study-card">
          <div class="study-head">
            <h3>滚动验证</h3>
            <span class="study-pill">{{experiment?.folds.length??report.summary.fold_count}} 个验证窗口</span>
            <select v-if="report.experiments.length" v-model="experimentId" class="study-control" aria-label="选择实验">
              <option v-if="report.comparison.metrics" value="">历史配对回执</option>
              <option v-for="r in report.experiments" :key="r.id" :value="r.id">{{r.name}} · {{r.version}}</option>
            </select>
          </div>
          <template v-if="experiment">
            <p class="study-note">{{experiment.baseline}} → {{experiment.candidate}} · {{experiment.data_version}} · {{experiment.universe_version}} · {{experiment.cost_version}}</p>
            <details class="study-note"><summary>{{experiment.name}} · 登记于 {{stamp(experiment.registered_at)}} · 参数</summary>
              <span v-for="p in experiment.parameters" :key="p.name">{{p.name}} {{p.value}}　</span>
            </details>
            <div class="fold" v-for="f in experiment.folds" :key="f.start">
              <span>{{f.start}} — {{f.end}}</span><small>训练至 {{f.training_through}}</small><b>{{f.reason || (f.status==='ready'?'核验通过':'待核')}}</b>
            </div>
          </template>
          <div v-else class="protocol study-pad">
            <div v-for="(step,i) in steps" :key="step[0]"><span class="study-pill">0{{i+1}}</span><b>{{step[0]}}</b><small>{{step[1]}}</small></div>
          </div>
          <p v-if="!metrics" class="study-note">{{frozen?'暂不比较收益 · '+(gate.failed.join('、') || gate.blockers.join('、')):experiment?'等待全部窗口通过核验':'尚无预登记实验或可信的配对回执'}}</p>
        </section>
        <section v-if="metrics" class="study-card paired">
          <div class="study-head"><h3>{{experiment?'样本外对照':'历史配对回执'}}</h3><small>{{metrics.start}} — {{metrics.end}}</small></div>
          <nav class="study-actions study-pad">
            <button v-for="(t,k) in breakdowns" :key="k" :aria-pressed="view===k" @click="view=k">{{t}}</button>
          </nav>
          <table class="study-tabular">
            <thead><tr><th>指标</th><th>基线 {{metrics.baseline?.version}}</th><th>对照 {{metrics.candidate?.version}}</th></tr></thead>
            <tbody>
              <tr v-for="[label,x,y] in results" :key="label"><td>{{label}}</td><td>{{x}}</td><td>{{y}}</td></tr>
            </tbody>
          </table>
          <p class="study-note" v-if="['holding','regimes'].includes(view)">交易笔数 / 胜率 / 净额（元）</p>
        </section>
      </template>
    </template>
  </section>
</template>

<script setup>
import {useArchiveRefresh} from './liveArchiveRefresh.js'
import {computed,ref,shallowRef,watch} from 'vue'
import {money,shortDay,stamp,useStudyReport} from './studyViews.js'
import EmptyState from './EmptyState.vue'
import LoadingSkeleton from './LoadingSkeleton.vue'
const props=defineProps({day:{type:String,required:true}})
const {report,busy,error,reload}=useStudyReport('experiment-lab',()=>({day:props.day}))
useArchiveRefresh('experiment-lab',()=>({day:props.day}),{report,busy,error})
const gate=computed(()=>report.value?.gate)
const frozen=computed(()=>report.value?.status==='frozen')
const titles={a:'有行',a2:'更新',b:'候选',c:'全市场',d:'断流',e:'日线'}
const label=c=>c.pass==null?'未计':c.pass?'通过':'未过'
const cell=shallowRef(null)
const chosen=computed(()=>{
  const r=gate.value?.rows.at(-1)
  return cell.value || (r && {day:r.day,item:r.cells.find(c=>c.pass===false)||r.cells[0]})
})
const registered=ref(false),first=ref(''),second=ref(''),list=ref(null),compare=ref(null)
const a=computed(()=>report.value.archives.find(r=>r.id===first.value)||report.value.archives[0])
const b=computed(()=>report.value.archives.find(r=>r.id===second.value && r!==a.value)||report.value.archives.find(r=>r!==a.value))
function focusBlock(el){
  if(el && matchMedia('(max-width:1130px)').matches)el.scrollIntoView({block:'start'})
}
function choose(r){
  if(r===b.value)second.value=a.value.id
  first.value=r.id
  focusBlock(compare.value)
}
const compareRows=computed(()=>{
  const pair=[a.value,b.value]
  const names=new Set(pair.flatMap(r=>r?.parameters.map(p=>p.name)||[]))
  return [
    ['版本',...pair.map(r=>r?.version)],
    ['样本',...pair.map(r=>r && (r.sample_count??'待核')+' '+r.sample_unit)],
    ...Array.from(names,n=>[n,...pair.map(r=>r?.parameters.find(p=>p.name===n)?.value)]),
  ]
})
const steps=[['预登记','锁定策略、样本、成本版本'],['滚动留出','核对收件时间和训练截止日'],['配对对照','同批样本 · 费用与可成交率']]
const experimentId=ref(''),view=ref('summary')
watch(report,(r,prev)=>{
  if(r && prev?.day===r.day){
    if(cell.value){
      const {day,item}=cell.value
      const next=r.gate?.rows.find(row=>row.day===day)?.cells.find(c=>c.key===item.key)
      cell.value=next?{day,item:next}:null
    }
    if(!r.experiments.some(e=>e.id===experimentId.value))experimentId.value=r.experiments[0]?.id || ''
    if(!Object.hasOwn(breakdowns.value,view.value))view.value='summary'
    return
  }
  first.value=second.value=''
  cell.value=null
  view.value='summary'
  experimentId.value=r?.experiments[0]?.id || ''
})
const experiment=computed(()=>report.value?.experiments.find(r=>r.id===experimentId.value))
const metrics=computed(()=>frozen.value?null:experiment.value?experiment.value.metrics:report.value?.comparison.metrics)
watch(experimentId,()=>{view.value='summary'})
const breakdowns=computed(()=>{
  const tabs={summary:'总览'},e=experiment.value
  if(e?.holding.length)tabs.holding='持有期'
  if(e?.regimes.length)tabs.regimes='市场环境'
  if(e?.costs)tabs.costs='成本与成交'
  return tabs
})
const fields={net_return_pct:'净收益 %',max_drawdown_pct:'最大回撤 %',profitable_month_pct:'盈利月 %',trade_count:'交易数',win_rate_pct:'胜率 %',payoff_ratio:'盈亏比',expectancy_yuan:'单笔期望（元）',max_loss_streak:'最长连亏'}
const costs={fees_yuan:'费用（元）',slippage_yuan:'滑点（元）',order_count:'委托数',filled_count:'成交数',fill_rate_pct:'成交率 %'}
const results=computed(()=>{
  const sides=['baseline','candidate']
  if(['holding','regimes'].includes(view.value)){
    return experiment.value[view.value].map(r=>[view.value==='holding'?'T+'+r.label:r.label,...sides.map(k=>r[k]?r[k].trade_count+' / '+money(r[k].win_rate_pct)+'% / '+money(r[k].net_pnl_yuan):'无样本')])
  }
  const cost=view.value==='costs'
  const data=cost?experiment.value.costs:metrics.value
  return Object.entries(cost?costs:fields).map(([k,name])=>[name,...sides.map(side=>data[side]?.[k]??'待核')])
})
</script>

<style scoped>
.lab{--study:var(--violet);--study-wash:var(--violet-soft);grid-template-columns:minmax(0,1fr)}
.lab .study-columns{grid-template-columns:minmax(0,1.15fr) minmax(370px,1fr)}
.lab .study-card{scroll-margin-top:130px}
.checks{display:grid;gap:4px;padding:4px 12px}
.gate-row{display:grid;grid-template-columns:76px repeat(6,1fr);align-items:center;gap:5px;text-align:center;font-size:13px}
.gate-row.keys{color:var(--text-2);height:32px}
.gate-row button{border:1px solid transparent;cursor:pointer;border-radius:6px;min-height:36px;font-size:13px;padding:3px}
.gate-row button[aria-pressed=true],.gate-row button:hover{border-color:currentColor}
.pass{color:var(--teal);background:var(--teal-soft)}
.fail{color:var(--warn);background:var(--warn-soft)}
.na{color:var(--text-3);background:var(--surface-2)}
.archive{display:grid;grid-template-columns:1.2fr .75fr 1.4fr;align-items:center;width:100%;min-height:46px;gap:8px;border-bottom:1px solid var(--line-soft);padding:6px 12px;font-size:13px}
.archive>:last-child{text-align:right}
.archive-picks{display:grid;grid-template-columns:18px 1fr;align-items:center;gap:6px;color:var(--study)}
.archive-picks b{color:var(--text)}
.lab table{table-layout:fixed;overflow-wrap:anywhere}
.different{color:var(--study);font-weight:600}
.protocol,.fold{display:grid;grid-template-columns:repeat(3,1fr);gap:12px}
.protocol>div{display:grid;grid-template-columns:auto 1fr;align-items:center;gap:8px}
.protocol small{grid-column:2}
.fold{padding:10px 12px;border-bottom:1px solid var(--line-soft);align-items:center}
@media(min-width:1131px){.to-grid{display:none}}
@media(max-width:1130px){.lab .study-columns{grid-template-columns:minmax(0,1fr)}}
@media(max-width:700px){
  .archive{grid-template-columns:1fr auto}
  .archive small{grid-column:1/-1;text-align:left!important}
  .protocol,.fold{grid-template-columns:1fr}
  .gate-row{grid-template-columns:46px repeat(6,1fr);gap:2px;font-size:12px}
  .checks{padding-inline:4px}
  .gate-row button{font-size:12px;padding-inline:0}
}
</style>
