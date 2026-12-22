<template>
  <section class="holding-rhythm" aria-label="持仓节奏">
    <div v-if="book.notices.length" class="study-note rhythm-warn" role="status">{{book.notices.join(' · ')}}</div>
    <div class="study-columns">
      <section class="study-card" ref="list">
        <div class="study-head">
          <div class="study-actions" aria-label="持仓区间">
            <button type="button" :aria-pressed="weekly" @click="unit='week'">按周</button>
            <button type="button" :aria-pressed="!weekly" @click="unit='day'">按日</button>
          </div>
          <small>{{book.days}} 个账户日 · {{book.fills}} 笔成交</small>
        </div>
        <div v-if="pager.total" class="rhythm-grid rhythm-columns">
          <span>{{weekly?'覆盖区间':'账户日'}}</span><span>持过</span><span>期末</span><span>峰值</span><span>净变化 · 元</span>
        </div>
        <button v-for="r in pager.rows" :key="r.key" class="study-cell rhythm-row rhythm-grid"
          type="button" :data-end="r.end" :aria-pressed="r.key===selected?.key" @click="pick(r)">
          <span>
            <strong>{{weekly?shortDay(r.start)+' – '+shortDay(r.end):r.end}}</strong>
            <small>{{weekly?r.days.length+' 日 · ':''}}{{r.fills}} 笔<span v-if="r.issues.length" class="rhythm-warn"> · 待核</span></small>
          </span>
          <b>{{r.held??'待核'}}</b><span>{{r.ending??'待核'}}</span>
          <b class="rhythm-peak">{{r.peak??'待核'}}</b>
          <strong :class="tone(r.net)">{{signed(r.net)}}</strong>
        </button>
        <PagerBar v-if="pager.pages>1 || pager.total>pager.initial" :pager="pager"/>
        <p v-if="!pager.total" class="study-pad">尚无可核验的账户日</p>
        <details class="study-note">
          <summary>峰值为同一时刻最多持有的股票数 · 查看口径</summary>
          按上海时间逐笔回放，含期初持仓。同股加减仓或再买入只计一只。按周从周一分组，覆盖仅含已存账户日，缺日不补。净变化为区间内账本日净额之和，含浮盈变动。
          <p v-for="g in report.gaps" :key="g" class="rhythm-warn">{{g}}</p>
        </details>
      </section>
      <section v-if="selected" ref="detail" class="study-card" aria-live="polite">
        <div class="study-head">
          <h3>{{weekly?shortDay(selected.start)+' – '+shortDay(selected.end):selected.end}}</h3>
          <span class="study-pill">{{selected.held==null?'持仓待核':'持过 '+selected.held+' 只'}}</span>
          <button class="study-link rhythm-back" type="button" @click="focus(list)">返回 ↑</button>
        </div>
        <p v-if="selected.issues.length" class="study-note rhythm-warn">{{selected.issues.join(' · ')}}</p>
        <p v-if="weekly" class="study-note">{{selected.start.slice(0,4)}} 年 · {{selected.days.map(shortDay).join('、')}}</p>
        <template v-if="members.total">
          <div class="rhythm-member-grid rhythm-columns"><span>标的 · 最后持有日</span><span>买入 / 卖出</span><span>期末股数</span></div>
          <button v-for="s in members.rows" :key="s.code" type="button" :data-code="s.code"
            class="study-cell rhythm-stock rhythm-member-grid" :title="s.name+' · 查看 '+s.day+' 行情'"
            @click="emit('stock',{code:s.code,name:s.name,day:s.day})">
            <span><b>{{s.name}} ↗</b><small>{{s.code}} · {{shortDay(s.day)}}</small></span>
            <span>{{s.buys}} / {{s.sells}}<small>期初 {{s.opening}} 股</small></span>
            <span><b>{{s.shares??'待核'}}</b><small>持过 {{s.days}} 日</small></span>
          </button>
          <PagerBar v-if="members.total>members.initial" :pager="members"/>
        </template>
        <p v-else class="study-pad">{{selected.held===0?'该区间空仓':'持仓明细待核'}}</p>
      </section>
    </div>
  </section>
</template>

<script setup>
import {computed,ref,watch} from 'vue'
import {holdingRhythm} from './holdingRhythm.js'
import {signed,shortDay,tone} from './studyViews.js'
import {usePager} from './pager.js'
import PagerBar from './PagerBar.vue'

const props=defineProps({report:{type:Object,required:true}})
const emit=defineEmits(['stock'])
const unit=ref('week'),chosen=ref(''),list=ref(null),detail=ref(null)
const weekly=computed(()=>unit.value==='week')
const book=computed(()=>holdingRhythm(props.report,unit.value))
const pager=usePager(()=>book.value.rows,10,{resetOn:[unit,()=>props.report.day]})
const selected=computed(()=>pager.rows.find(r=>r.key===chosen.value)||pager.rows[0])
const members=usePager(()=>selected.value?.stocks,10,{resetOn:[unit,()=>selected.value?.key]})
watch(unit,()=>{chosen.value=''})

function focus(el){
  if(el && matchMedia('(max-width:1130px)').matches)el.scrollIntoView({block:'start'})
}
function pick(r){chosen.value=r.key;focus(detail.value)}
</script>

<style scoped>
.holding-rhythm{--study:var(--violet);--study-wash:var(--violet-soft);font-variant-numeric:tabular-nums}
.holding-rhythm .study-columns{grid-template-columns:minmax(0,1.25fr) minmax(320px,1fr)}
.holding-rhythm .study-card{scroll-margin-top:140px}
.rhythm-grid,.rhythm-member-grid{display:grid;gap:6px;align-items:center;padding:8px 14px;width:100%;font-size:14px}
.rhythm-grid{grid-template-columns:minmax(101px,1.4fr) repeat(3,1fr) 1.5fr}
.rhythm-member-grid{grid-template-columns:1.45fr 1fr .85fr}
.rhythm-grid>:not(:first-child),.rhythm-member-grid>:not(:first-child){text-align:right}
.rhythm-columns{background:var(--surface-3);color:var(--text-2);font-size:12px;min-height:40px}
.rhythm-stock,.rhythm-row{min-height:52px;line-height:1.45;overflow-wrap:anywhere}
.rhythm-stock+.rhythm-stock,.rhythm-row+.rhythm-row{border-top:1px solid var(--line-soft)}
.rhythm-row small,.rhythm-stock small{display:block}
.rhythm-warn{color:var(--warn)}
.rhythm-peak{color:var(--study)}
.rhythm-stock span:first-child b{color:var(--accent)}
@media(min-width:1131px){.rhythm-back{display:none}}
@media(max-width:1130px){.holding-rhythm .study-columns{grid-template-columns:minmax(0,1fr)}}
@media(max-width:540px){
  .rhythm-grid,.rhythm-member-grid{padding:7px 10px;gap:4px;font-size:13px}
  .rhythm-columns{font-size:12px}
  .rhythm-grid{grid-template-columns:90px repeat(3,1fr) 80px}
}
@media(max-width:370px){.rhythm-grid{padding:6px;grid-template-columns:82px repeat(3,1fr) 72px;font-size:12px}}
</style>
