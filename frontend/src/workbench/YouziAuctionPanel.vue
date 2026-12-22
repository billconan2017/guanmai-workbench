<template>
  <section class="wb-panel youzi-auction" aria-label="全市场竞价快照">
    <div class="wb-panel-title">
      <div>
        <h3>全市场 09:25 竞价</h3>
        <span v-if="summary">柚子 · {{ clock(summary.as_of || summary.uptime) }} · {{ summary.count }} 只</span>
        <span v-else>柚子 · 本地归档</span>
      </div>
      <button type="button" class="wb-button small" :disabled="busy" @click="load()">{{ busy ? '读取中…' : '刷新本地' }}</button>
    </div>
    <p v-if="error" class="wb-footnote" role="status">{{ error }}</p>
    <div v-else-if="!summary && !busy && reference" class="yq-reference" role="status">
      <span>{{ reference.reason }} · 无全市场竞价</span>
      <button v-for="link in reference.links" :key="link.key" type="button" class="wb-button small"
        @click="emit('reference',link.key)">同花顺{{ link.label }} · {{ link.count }} 只</button>
    </div>
    <p v-else-if="!summary" class="wb-footnote" role="status">{{ busy ? '读取竞价归档…' : data?.reason || '该日暂无竞价记录' }}</p>
    <template v-if="summary">
      <div class="yq-metrics">
        <span><small>上涨 / 下跌 / 平盘<HelpTip label="竞价家数口径">含北交所，剔除无有效价格、涨幅的股票，平盘单列。有效样本 {{ summary.pool_total }} 只。</HelpTip></small><b><em class="wb-up">{{ summary.up ?? '—' }}</em> / <em class="wb-down">{{ summary.down ?? '—' }}</em> / <em>{{ summary.flat ?? '—' }}</em></b></span>
        <span><small>中位涨幅</small><b :class="tone(summary.median_pct)">{{ pct(summary.median_pct) }}</b></span>
        <span><small>涨幅 ≥9.8%</small><b>{{ summary.strong }}</b></span>
        <span><small>跌幅 ≤-9.8%</small><b>{{ summary.weak }}</b></span>
        <span><small>竞价成交额</small><b>{{ money(summary.amount_total) }}</b></span>
      </div>
      <div class="yq-columns">
        <div>
          <div class="yq-head">
            <h4>行业竞价涨幅 <small>前 8</small></h4>
            <small>分类 {{ clock(summary.industry_as_of) }}<HelpTip label="分类来源和时间">同花顺二级行业优先。{{ composition(summary.industry_counts) }}。分类时间是最近一次参考资料时间，后补行业仅供展示。</HelpTip></small>
          </div>
          <table class="mp-table yq-table">
            <thead><tr><th>行业</th><th>中位涨幅</th><th>上涨占比</th><th>家数</th></tr></thead>
            <tbody>
              <tr v-for="r in summary.industries.slice(0,8)" :key="r.name">
                <td :title="composition(r.source_counts)"><span>{{ r.name }}</span><small>{{ composition(r.source_counts) }}</small></td>
                <td :class="tone(r.median_pct)">{{ pct(r.median_pct) }}</td>
                <td>{{ r.up_pct == null ? '—' : r.up_pct + '%' }}</td>
                <td>{{ r.count }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <div>
          <div class="yq-head">
            <h4>个股竞价 <small>前 8</small></h4>
            <div role="group" aria-label="竞价排行依据" class="yq-sort">
              <button v-for="(label,key) in rankings" :key="key" type="button" :aria-pressed="ranking===key" @click="ranking=key">{{ label }}</button>
            </div>
          </div>
          <table class="mp-table yq-table yq-stocks">
            <thead><tr><th>股票</th><th>行业</th><th>涨幅</th><th>成交额</th><th>量比</th></tr></thead>
            <tbody>
              <tr v-for="r in topRows" :key="r.code">
                <td><button type="button" class="mp-stock-link" :title="r.name+' '+r.code" @click="emit('stock',{code:r.code,name:r.name})"><span>{{ r.name }}</span><small>{{ r.code }}</small></button></td>
                <td :title="[r.board,source(r.board_src),clock(r.board_as_of)].join(' · ')">
                  <span>{{ r.board || '未分类' }}</span><small :class="{supplement:r.board_src==='fuyao'}">{{ source(r.board_src) }}</small>
                </td>
                <td :class="tone(r.pct)">{{ pct(r.pct) }}</td>
                <td>{{ money(r.amount) }}</td>
                <td>{{ num(r.volume_ratio) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </template>
  </section>
</template>

<script setup>
import { computed, onUnmounted, ref, watch } from 'vue'
import axios from 'axios'
import { useWorkbenchContext } from './workbenchContext.js'
import { independentReferences } from './fuyaoPanel.js'
import HelpTip from './HelpTip.vue'

const props = defineProps({ day: { type: String, required: true } })
const emit = defineEmits(['stock','reference'])
const ctx = useWorkbenchContext()
const readOnly = computed(() => Boolean(ctx.readOnly?.value))
const data = ref(null), busy = ref(false), error = ref('')
let seq = 0, controller

const summary = computed(() => (data.value?.status === 'ready' ? data.value.summary : null))
const reference = computed(() => independentReferences(data.value,props.day))
const rankings = {top_change:'涨幅',top_amount:'成交额',top_ratio:'量比'}
const ranking = ref('top_change')
const topRows = computed(() => (summary.value?.[ranking.value] || []).slice(0,8))
const sources = {fuyao:'同花顺补录',ths_local:'本地成分',override:'人工补录',pool_evidence:'当日股池',youzi:'柚子二级',local_fit:'本地拟合',exchange_rule:'交易所',unclassified:'未分类'}
function source(key) { return sources[key] || '待核验' }
function clock(value) { return value ? String(value).replace('T',' ').slice(0,19) : '时间待核' }
function composition(counts) {
  return Object.entries(counts || {}).map(([key,n])=>source(key)+' '+n).join(' · ') || '来源待核'
}

function pct(v) { return v == null || !Number.isFinite(Number(v)) ? '—' : (Number(v) > 0 ? '+' : '') + Number(v).toFixed(2) + '%' }
function tone(v) { const n = Number(v); return Number.isFinite(n) && n > 0 ? 'wb-up' : Number.isFinite(n) && n < 0 ? 'wb-down' : '' }
function money(v) { return v == null || !Number.isFinite(Number(v)) ? '—' : (Number(v) / 1e8).toFixed(2) + ' 亿' }
function num(v) { return v == null || !Number.isFinite(Number(v)) ? '—' : Number(v).toFixed(2) }

async function load() {
  const id = ++seq, day = props.day
  controller?.abort()
  controller = new AbortController()
  const base = readOnly.value ? '/api/review/youzi' : '/api/live/youzi'
  busy.value = true; error.value = ''
  try {
    const { data: body } = await axios.get(base + '/auction-snapshot', { params: { day, limit: 10 }, timeout: 8000, signal: controller.signal })
    if (id !== seq) return
    if (body?.day !== day) throw new Error('日期不一致')
    data.value = body
    if (body?.status === 'error') error.value = body.reason || '竞价归档暂不可用'
  } catch (e) {
    if (id === seq) error.value = summary.value ? '刷新失败，保留上次读取的归档' : '全市场竞价快照读取失败'
  } finally { if (id === seq) busy.value = false }
}

watch(() => [props.day, readOnly.value], () => { data.value = null; load() }, { immediate: true })
onUnmounted(()=>{++seq; controller?.abort()})
</script>

<style scoped>
.youzi-auction{margin-bottom:12px;min-width:0;container-type:inline-size}
.yq-reference{display:flex;align-items:center;flex-wrap:wrap;gap:8px;color:var(--text-2);font-size:13px}
.yq-metrics{display:flex;flex-wrap:wrap;gap:8px 24px;font-variant-numeric:tabular-nums}
.yq-metrics span{display:flex;flex-direction:column;gap:2px}
.yq-metrics small{color:var(--text-3);font-size:12px}
.yq-metrics b{font-size:16px}
.yq-metrics em{font-style:normal}
.yq-columns{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;margin-top:10px}
.yq-columns>div{min-width:0}
.yq-head{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:4px;min-height:40px;margin-bottom:4px}
.yq-head h4{margin:0;font-size:14px;color:var(--text);font-weight:600}
.yq-head small,.yq-table small{color:var(--text-2);font-size:12px}
.yq-sort{display:flex;gap:4px}
.yq-sort button{min-height:36px;padding:0 8px;background:var(--surface-2);color:var(--text-2);border:1px solid var(--line);border-radius:6px;font-size:13px;cursor:pointer}
.yq-sort button[aria-pressed=true]{color:var(--accent);border-color:var(--accent);background:var(--accent-soft)}
.youzi-auction .yq-table{table-layout:fixed;font-variant-numeric:tabular-nums}
.youzi-auction .yq-table :is(th,td){padding:2px 5px;text-align:right;font-size:13px;overflow:hidden;text-overflow:ellipsis}
.youzi-auction .yq-table :is(th,td):first-child{width:37%;text-align:left}
.youzi-auction .yq-stocks :is(th,td):first-child{width:22%}
.youzi-auction .yq-stocks :is(th,td):nth-child(2){width:24%;text-align:left}
.youzi-auction .yq-stocks :is(th,td):last-child{width:14%}
.yq-table :is(td span,td small){display:block;text-overflow:ellipsis;white-space:nowrap;overflow:hidden;max-width:100%}
.yq-stocks .mp-stock-link{display:block;text-align:left;max-width:100%;min-height:36px;padding:0}
.yq-stocks small.supplement{color:var(--teal)}
@container (max-width:920px){.yq-columns{grid-template-columns:minmax(0,1fr)}}
@container (max-width:470px){
  .youzi-auction .yq-table :is(th,td){padding:2px;font-size:12px}
  .youzi-auction .yq-stocks :is(th,td):first-child{width:25%}
  .youzi-auction .yq-stocks :is(th,td):nth-child(2){width:26%}
  .youzi-auction .yq-stocks :is(th,td):nth-child(4){width:19%}
}
</style>
