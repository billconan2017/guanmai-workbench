<template>
  <section class="wb-panel youzi-market" :aria-label="readOnly ? '全市场日K与历史要闻' : '全市场日K'">
    <div class="wb-panel-title">
      <div>
        <h3>全市场日K{{ readOnly ? '与历史要闻' : '' }}</h3>
        <span>柚子 · {{ daily?.as_of || day }} · 本地归档</span>
      </div>
      <button type="button" class="wb-button small" :disabled="busy" @click="load()">{{ busy ? '读取中…' : '刷新本地' }}</button>
    </div>
    <p v-if="error" class="wb-footnote" role="status">{{ error }}</p>
    <div v-if="!summary && !busy && reference" class="ym-reference" role="status">
      <span>{{ reference.reason }} · 无当日停牌、ST 与涨跌停价核验</span>
      <span v-if="reference.end">个股日线 → 同花顺十年 · 归档至 {{ reference.end }}</span>
      <button v-for="link in reference.links" :key="link.key" type="button" class="wb-button small"
        @click="emit('reference',link.key)">同花顺{{ link.label }} · {{ link.count }} 只</button>
    </div>
    <p v-else-if="!summary && emptyReason" class="wb-footnote">{{ emptyReason }}</p>
    <template v-if="summary">
      <div class="ym-metrics">
        <span><small>上涨 / 下跌 · {{ summary.breadth_source==='breadth'?'全站':'柚子' }}样本 {{ summary.pool_total }}</small><b><em class="wb-up">{{ summary.up ?? '—' }}</em> / <em class="wb-down">{{ summary.down ?? '—' }}</em></b></span>
        <span><small>柚子日K涨停 / 跌停</small><b>{{ summary.limit_up }} / {{ summary.limit_down }}</b></span>
        <span><small>停牌 / ST</small><b>{{ summary.paused }} / {{ summary.st }}</b></span>
        <span><small>成交额</small><b>{{ money(summary.amount_total) }}</b></span>
        <span><small>含涨跌停价</small><b>{{ summary.with_limit_prices }} 只</b></span>
      </div>
    </template>
    <template v-if="readOnly && news.length">
      <h4 class="ym-heading">历史要闻 <small>{{ newsStamp }} · {{ news.length }} 条</small></h4>
      <ul class="ym-news">
        <li v-for="n in news" :key="n.id">
          <time>{{ n.show_time.slice(5, 16) }}</time>
          <a v-if="n.url" :href="n.url" target="_blank" rel="noopener">{{ n.title }}</a>
          <span v-else>{{ n.title }}</span>
          <small>{{ n.media }}</small>
        </li>
      </ul>
    </template>
    <p v-else-if="readOnly && !busy && !error" class="wb-footnote">该日暂无已核验要闻</p>
  </section>
</template>

<script setup>
import { computed, onUnmounted, ref, watch } from 'vue'
import axios from 'axios'
import { useWorkbenchContext } from './workbenchContext.js'
import { independentReferences } from './fuyaoPanel.js'

const props = defineProps({ day: { type: String, required: true } })
const emit = defineEmits(['reference'])
const ctx = useWorkbenchContext()
const readOnly = computed(() => Boolean(ctx.readOnly?.value))
const daily = ref(null), news = ref([]), busy = ref(false), error = ref('')
const newsStamp = ref('')
let seq = 0, controller

const summary = computed(() => (daily.value?.status === 'ready' ? { ...daily.value.summary, day: daily.value.day } : null))
const reference = computed(() => independentReferences(daily.value,props.day,true))
const emptyReason = computed(() => daily.value?.reason || (daily.value?.status === 'empty' ? '该日柚子全市场日K尚未发布' : ''))

function money(v) { return v == null || !Number.isFinite(Number(v)) ? '—' : (Number(v) / 1e8).toFixed(2) + ' 亿' }

async function load() {
  const id = ++seq, day = props.day
  controller?.abort()
  controller = new AbortController()
  const base = readOnly.value ? '/api/review/youzi' : '/api/live/youzi'
  busy.value = true; error.value = ''
  try {
    const requests = [axios.get(base + '/market-daily', { params: { day, limit: 1 }, timeout: 8000, signal:controller.signal })]
    if (readOnly.value) {
      requests.push(axios.get('/api/review/youzi/news', { params: { day, limit: 10 }, timeout: 8000, signal:controller.signal }))
    }
    const [d, n] = await Promise.allSettled(requests)
    if (id !== seq) return
    if (d.status==='fulfilled' && d.value.data?.day===day) daily.value=d.value.data
    if (n?.status==='fulfilled' && n.value.data?.day===day) {
      const body=n.value.data
      news.value=(body.rows||[]).slice(0,10)
      newsStamp.value=(body.provider==='nas_finance'?'自建 NAS · ':'柚子 · ')+(body.stale?'更新滞后 · ':'')+(body.as_of?.replace('T',' ').slice(0,19)||'时间待核')
    }
    if (d.status==='rejected' || n?.status==='rejected') error.value='部分归档无法读取，请稍后刷新'
  } catch (e) {
    if (id === seq) error.value = typeof e.response?.data?.detail === 'string' ? e.response.data.detail : '柚子辅助数据读取失败'
  } finally { if (id === seq) busy.value = false }
}

watch(() => [props.day, readOnly.value], () => { daily.value = null; news.value = []; load() }, { immediate: true })
onUnmounted(()=>{++seq;controller?.abort()})
</script>

<style scoped>
.youzi-market{min-width:0;margin-bottom:0}
.ym-reference{display:flex;align-items:center;flex-wrap:wrap;gap:8px 16px;color:var(--text-2);font-size:13px}
.ym-metrics{display:flex;flex-wrap:wrap;gap:8px 24px;font-variant-numeric:tabular-nums}
.ym-metrics span{display:flex;flex-direction:column;gap:2px}
.ym-metrics small{color:var(--text-3);font-size:12px}
.ym-metrics b{font-size:16px}
.ym-metrics em{font-style:normal}
.ym-heading{margin:12px 0 4px;font-size:13px;color:var(--text-2);font-weight:600}
.ym-heading small{color:var(--text-3);font-weight:400;margin-left:6px}
.ym-news{list-style:none;margin:0;padding:0;display:grid;gap:4px;font-size:13px}
.ym-news li{display:flex;gap:8px;align-items:baseline;min-width:0}
.ym-news time{color:var(--text-3);font-size:12px;white-space:nowrap;font-variant-numeric:tabular-nums}
.ym-news a,.ym-news span{color:var(--text);text-decoration:none;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.ym-news a:hover{color:var(--accent)}
.ym-news small{color:var(--text-3);font-size:12px;white-space:nowrap}
</style>
