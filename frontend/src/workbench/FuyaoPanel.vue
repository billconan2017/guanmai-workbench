<template>
  <section ref="panel" class="fy-panel" aria-label="同花顺独立参考" :aria-busy="busy">
    <div class="fy-head">
      <strong>同花顺</strong>
      <div class="fy-tabs" role="group" aria-label="同花顺独立样本">
        <button v-for="key in tabs" :key="key" type="button" :aria-pressed="kind===key"
          @click="kind=kind===key?'':key">{{ labels[key] }}</button>
      </div>
      <span v-if="!kind" class="fy-note">独立样本 · 分开统计</span>
      <span v-else-if="busy" role="status">读取本地归档…</span>
      <template v-else-if="receipt">
        <span aria-live="polite">{{ scope }} · {{ receipt.count }} 只</span>
        <span v-if="receipt.status==='partial'" class="fy-partial" :title="receipt.missing_codes?.join('、')">部分缺项</span>
        <small>收件 {{ timestamp(receipt.received_at) }}</small>
      </template>
      <template v-else-if="error">
        <span role="status">{{ error }}</span>
        <button class="wb-button small" type="button" @click="reload">重读本地</button>
      </template>
    </div>
    <template v-if="receipt">
      <div class="fy-row fy-labels" aria-hidden="true">
        <span>股票</span><span>涨幅</span><span v-if="kind==='auction'">竞价价格 · 成交额 · 量比 · 未匹配量</span>
        <span v-else-if="kind==='limit_up'">板数 · 涨停时间 · 封单额 · 原因</span>
        <span v-else>短线风向标标签</span>
      </div>
      <button type="button" v-for="r in pager.rows" :key="r.thscode" class="fy-row fy-stock"
        @click="emit('stock',{code:r.code,name:r.name})">
        <span class="fy-name"><b>{{ r.name }}</b><small>{{ r.thscode }}</small></span>
        <b :class="signed(pct(r))">{{ fmt(pct(r),'pct') }}</b>
        <span v-if="kind==='auction'" class="fy-facts">
          <span>{{ fmt(r.auction_price,'num') }} 元</span>
          <span>{{ fmt(r.auction_amount,'money') }}</span>
          <span>量比 {{ fmt(r.auction_volume_ratio,'multiple') }}</span>
          <span>未匹配 {{ fmt(r.auction_unmatched,'num') }}</span>
        </span>
        <span v-else-if="kind==='limit_up'" class="fy-facts">
          <em>{{ r.continue_day_text || '板数未标' }}</em>
          <span>{{ r.limit_up_time }}</span>
          <span>封单 {{ fmt(r.seal_money,'money') }}</span>
          <span class="fy-reason" :title="r.limit_up_reason">{{ r.limit_up_reason || '原因未披露' }}</span>
        </span>
        <span v-else class="fy-facts">{{ r.tags?.join(' · ') || '无标签' }}</span>
      </button>
      <PagerBar v-if="pager.total>pager.initial" :pager="pager"/>
    </template>
  </section>
</template>

<script setup>
import {computed,ref} from 'vue'
import {labels, useFuyaoPanel} from './fuyaoPanel.js'
import {display,signed,timestamp} from './marketPanelModel.js'
import {usePager} from './pager.js'
import PagerBar from './PagerBar.vue'

const props=defineProps({day:{type:String,required:true},page:{type:String,required:true}})
const emit=defineEmits(['stock'])
const tabs=computed(()=>props.page==='auction'?['auction','benchmark','limit_up']:['limit_up','benchmark','auction'])
const {kind,receipt,busy,error,reload}=useFuyaoPanel(()=>props.day)
const scope=computed(()=>({auction:'候选池 · 非全市场',benchmark:'短线风向标 · 非全市场',limit_up:'含北交所 · 独立统计'})[kind.value])
const panel=ref(null)
defineExpose({open(key){
  if(!tabs.value.includes(key))return
  if(kind.value===key && !busy.value)reload()
  else kind.value=key
  panel.value?.scrollIntoView({block:'nearest'})
}})
const pager=usePager(()=>receipt.value?.items,10,{resetOn:[kind,()=>props.day]})
const fmt=(v,type)=>display(v,type,'未披露')
const pct=r=>kind.value==='limit_up'?r.price_change_ratio_pct:r.auction_pct
</script>

<style scoped>
.fy-panel{grid-column:1/-1;container-type:inline-size;min-width:0;border:1px solid var(--line);border-radius:var(--corner);background:var(--surface);overflow:hidden;font-size:13px}
.fy-head,.fy-tabs,.fy-name,.fy-facts{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.fy-head{padding:6px 12px;gap:6px 12px;color:var(--text-2);background:var(--surface-2)}
.fy-head strong{font-size:14px;color:var(--text)}
.fy-head small,.fy-name small{color:var(--text-2);font-size:12px}
.fy-head small,.fy-note{margin-left:auto}
.fy-tabs{gap:4px}
.fy-tabs button,.fy-stock{color:var(--text);font:inherit;background:transparent;border:0;min-height:36px}
.fy-tabs button{padding:4px 10px;border-radius:7px}
.fy-tabs button[aria-pressed=true],.fy-tabs button:hover{background:var(--accent-soft);color:var(--accent)}
.fy-row{width:100%;display:grid;grid-template-columns:minmax(156px,20%) 84px minmax(0,1fr);padding:6px 12px;align-items:center;gap:16px;text-align:left}
.fy-row>:nth-child(2){text-align:right;font-variant-numeric:tabular-nums}
.fy-labels{color:var(--text-2);font-size:12px;min-height:36px}
.fy-stock{min-height:42px;border-top:1px solid var(--line-soft);border-radius:0}
.fy-stock:hover,.fy-stock:focus-visible{background:var(--accent-soft)}
.fy-name{justify-content:space-between}
.fy-facts{gap:6px 18px;color:var(--text-2)}
.fy-facts em{color:var(--up);font-style:normal}
.fy-reason{flex:1;min-width:120px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.fy-partial{color:var(--warn)}
.fy-panel :deep(.wb-pager){box-sizing:border-box;padding:0 12px}
@container (max-width:700px){
  .fy-row{grid-template-columns:minmax(0,1fr) 76px;gap:5px 12px;padding:8px 10px}
  .fy-labels,.fy-note{display:none}
  .fy-name{justify-content:flex-start}
  .fy-facts{grid-column:1/-1;gap:4px 12px}
  .fy-head{padding:4px 8px;gap:4px}
  .fy-head small{margin-left:0}
  .fy-tabs button{padding:4px 6px}
  .fy-reason{flex-basis:100%;white-space:normal}
}
</style>
