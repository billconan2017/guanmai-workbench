<template>
  <LeaderEvidence :session="report" @stock="emit('stock',$event)"/>
  <div class="study-columns leader-layout">
    <section class="study-card">
      <div class="study-head"><h3>市场最高板轨迹</h3><small>只看高度 · 点日期复盘</small></div>
      <div v-for="d in days.rows" :key="d.day" class="leader-date-row" :class="{chosen:d.day===report.day}">
        <button class="study-cell leader-date" :data-day="d.day" :aria-pressed="d.day===report.day"
          :title="d.day+' · '+(d.final?'收盘':'收盘待核')" @click="emit('date',d.day)">
          <span>{{shortDay(d.day)}}</span>
          <b>{{d.height?d.height+' 板':'待核'}}</b>
          <i :style="{width:relativeWidth(d.height,maximum)}"/>
        </button>
        <div class="leader-names">
          <button v-for="s in d.leaders" :key="s.code" class="study-cell leader-name" :data-code="s.code"
            @click="emit('stock',{...s,day:d.day})">
            <strong>{{s.name}}</strong><small>{{s.code}}</small>
            <small>{{s.industry||'行业待核'}}</small>
          </button>
          <small v-if="!d.leaders?.length">无已核验最高板</small>
        </div>
      </div>
      <PagerBar v-if="days.pages>1" :pager="days"/>
    </section>
    <section class="study-card leader-today">
      <div class="study-head">
        <h3>{{shortDay(report.day)}} 涨停高度</h3>
        <div class="study-actions" aria-label="涨停高度分组">
          <button v-for="(title,key) in tabs" :key="key" :aria-pressed="group===key" @click="group=key">
            {{title}} {{groups[key].length}}
          </button>
        </div>
      </div>
      <p class="study-note">{{captions[group]}}</p>
      <div v-if="stocks.total" class="leader-data columns">
        <span>股票 / 行业</span><span>连板</span><span>首封</span><span>成交额</span><span>行业涨停</span>
      </div>
      <button class="study-cell leader-data" v-for="s in stocks.rows" :key="s.code" :data-code="s.code" @click="emit('stock',s)">
        <span><b>{{s.name}}</b> <small>{{s.code}}</small><small class="sector">{{s.industry||'行业待核'}}</small></span>
        <b class="board">{{s.height}} 板</b>
        <span>{{s.first_at?.slice(0,5)||'待核'}}</span>
        <span>{{amount(s.turnover)}}</span>
        <span>{{s.industryCount!=null?s.industryCount+' 只':'待核'}}<small class="sector" v-if="s.industryHeight">最高 {{s.industryHeight}} 板</small></span>
      </button>
      <PagerBar v-if="stocks.pages>1" :pager="stocks"/>
      <p v-if="!stocks.total" class="study-pad">当前分组暂无可核实的样本</p>
    </section>
  </div>
</template>
<script setup>
import {computed,ref} from 'vue'
import {amount,maxAbs,relativeWidth,shortDay} from './studyViews.js'
import {usePager} from './pager.js'
import {industryLadders} from './diaryLeaders.js'
import PagerBar from './PagerBar.vue'
import LeaderEvidence from './LeaderEvidence.vue'

const props=defineProps({report:{type:Object,required:true}})
const emit=defineEmits(['stock','date'])
const group=ref('leaders')
const tabs={market:'市场最高',leaders:'行业最高',firsts:'同业首板'}
const captions={
  market:'仅按市场连板高度并列展示，龙头身份见上方核验。',
  leaders:'行业最高板可并列，龙头身份见上方核验。',
  firsts:'同行业已有二板及以上个股，以下为同时封住首板的股票。'
}
const timeline=computed(()=>[...(props.report.leader_history||[{
  ...props.report.today,leaders:props.report.leaders
}])].sort((a,b)=>b.day.localeCompare(a.day)))
const maximum=computed(()=>maxAbs(timeline.value,'height'))
const days=usePager(timeline,10)
const groups=computed(()=>{
  const split=industryLadders(props.report.sectors)
  const byCode=new Map(split.leaders.map(s=>[s.code,s]))
  return {...split,market:props.report.leaders.map(x=>byCode.get(x.code)||x)}
})
const stocks=usePager(()=>groups.value[group.value],8,{resetOn:[group]})
</script>
<style scoped>
.study-view .leader-layout{grid-template-columns:minmax(0,1fr) minmax(0,1.6fr)}
.leader-date-row{display:grid;grid-template-columns:106px minmax(0,1fr);border-bottom:1px solid var(--line-soft);align-items:stretch}
.leader-date-row.chosen{background:var(--study-wash)}
.leader-date{display:grid;grid-template-columns:1fr auto;align-content:center;gap:6px;padding:8px 12px;font-size:13px}
.leader-date b{color:var(--violet)}
.leader-date i{grid-column:1/-1;border-radius:6px;height:4px;background:var(--violet)}
.leader-names{display:grid;align-items:center;max-height:154px;overflow-y:auto;scrollbar-width:thin}
.leader-names>small{padding-left:12px}
.leader-name{display:flex;flex-wrap:wrap;align-items:center;gap:5px 8px;min-height:50px;font-size:13px;padding:6px 12px}
.leader-name>small:last-child{margin-left:auto}
.leader-today .study-note{padding-block:10px}
.leader-today .leader-data{display:grid;grid-template-columns:1.6fr .56fr .75fr 1fr 1fr;align-items:center;gap:6px;width:100%;min-height:56px;font-size:13px;text-align:right;padding:7px 12px;border-bottom:1px solid var(--line-soft)}
.leader-today .columns{min-height:36px;color:var(--text-2);background:var(--surface-3);font-size:12px}
.leader-data>span:first-child{text-align:left}
.leader-data .board{color:var(--violet)}
.leader-data:not(.columns)>span:nth-child(4){color:var(--teal);overflow-wrap:anywhere}
.sector{display:block}
@media(max-width:1050px){
 .study-view .leader-layout{grid-template-columns:minmax(0,1fr)}
 .leader-today{grid-row:1}
}
@media(max-width:570px){
 .leader-today .leader-data{grid-template-columns:1.5fr .64fr .8fr 1.18fr 1fr;gap:3px;font-size:12px;padding:6px}
 .leader-data>span:first-child{overflow-wrap:anywhere}
 .leader-data b{display:block}
 .leader-name{padding-inline:8px}
 .leader-date-row{grid-template-columns:94px minmax(0,1fr)}
 .leader-date{padding-inline:8px}
}
@media(max-width:365px){
 .leader-today .leader-data{grid-template-columns:minmax(60px,1fr) 29px 37px 68px 54px}
}
</style>
