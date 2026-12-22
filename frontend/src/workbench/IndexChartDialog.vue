<template>
  <dialog ref="dlg" class="idx-chart-dialog" :aria-label="title+' 图表'" @cancel.prevent="close" @click.self="backdrop">
    <article class="idx-card">
      <header class="idx-head">
        <div>
          <small>指数 · {{ code }} <span v-if="tab==='day' && bars.length"> · 截至 {{ bars.at(-1).t }}</span></small>
          <h2>{{ title }}</h2>
        </div>
        <nav class="idx-tabs" aria-label="指数图表周期">
          <button type="button" :aria-pressed="tab==='trend'" :class="{selected:tab==='trend'}" @click="tab='trend'">分时</button>
          <button type="button" :aria-pressed="tab==='day'" :class="{selected:tab==='day'}" @click="tab='day'">日K</button>
        </nav>
        <button type="button" class="idx-close" aria-label="关闭指数图表" @click="close">×</button>
      </header>

      <p v-if="error" class="idx-note" role="status">{{ error }}</p>
      <p v-else-if="loading" class="idx-note" role="status">正在读取指数{{ tab==='trend' ? '分时' : '日K' }}…</p>

      <template v-if="tab==='trend'">
        <div v-if="trend && hasTrend" class="idx-body">
          <div class="idx-quote">
            <strong>{{ fmtPrice(trend.last) }}</strong>
            <span :class="tone(trendPct)">{{ signed(trendPct,'%') }}</span>
            <small>昨收 {{ fmtPrice(trend.base) }} · 至 {{ trend.at || '—' }}</small>
          </div>
          <svg :viewBox="`0 0 ${CW} ${CH}`" class="idx-svg" :class="tone(trendPct)" role="img"
            :aria-label="title+' 当日分时'" @mousemove="hoverTrend" @mouseleave="hover=null">
            <line :x1="0" :x2="CW" :y1="CH/2" :y2="CH/2" stroke="var(--line)" stroke-dasharray="4 4"/>
            <line v-for="t in ticks" :key="t.hm" :x1="t.x" :x2="t.x" :y1="0" :y2="CH" stroke="var(--line)" stroke-width=".5" opacity=".5"/>
            <path :d="trendPath" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"/>
            <circle v-if="hover" :cx="hover.x" :cy="hover.y" r="3.5" fill="currentColor"/>
            <line v-if="hover" :x1="hover.x" :x2="hover.x" :y1="0" :y2="CH" stroke="currentColor" stroke-width=".6" opacity=".5"/>
          </svg>
          <footer class="idx-axis"><span v-for="t in ticks" :key="t.hm">{{ t.hm }}</span></footer>
          <p v-if="hover" class="idx-hover">{{ hover.hm }} · {{ fmtPrice(hover.price) }} · {{ signed(hover.pct,'%') }}</p>
          <p v-if="trendGaps" class="idx-note">缺口 {{ trendGaps }} 分钟未采集，断笔显示，不插值。</p>
          <p class="idx-note">来源 {{ trendSource }} · 只读本地指数分钟序列{{ trend.prior ? ' · 昨收日 '+trend.prior : '' }}</p>
        </div>
        <p v-else-if="!loading && !error" class="idx-note">该日暂无指数分时点位</p>
      </template>

      <template v-else>
        <div v-if="day && bars.length" class="idx-body">
          <div class="idx-quote">
            <strong>{{ fmtPrice(lastBar.c) }}</strong>
            <span :class="tone(dayPct)">{{ signed(dayPct,'%') }}</span>
            <small>{{ lastBar.t }} · 共 {{ bars.length }} 个交易日</small>
          </div>
          <svg :viewBox="`0 0 ${CW} ${CH}`" class="idx-svg kline" role="img" :aria-label="title+' 日K'">
            <line v-for="g in gridLines" :key="g.v" :x1="0" :x2="CW" :y1="g.y" :y2="g.y" stroke="var(--line)" stroke-width=".5" opacity=".6"/>
            <template v-for="(b,i) in candles" :key="b.t">
              <line :x1="b.x" :x2="b.x" :y1="b.hi" :y2="b.lo" :stroke="b.up?'var(--up)':'var(--down)'" stroke-width="1"/>
              <rect :x="b.x-b.w/2" :y="b.top" :width="b.w" :height="b.body" :fill="b.up?'var(--up)':'var(--down)'" opacity=".85"/>
              <title>{{ b.t }} 开{{ fmtPrice(b.o) }} 高{{ fmtPrice(b.h) }} 低{{ fmtPrice(b.l) }} 收{{ fmtPrice(b.c) }}</title>
            </template>
          </svg>
          <footer class="idx-axis"><span v-for="t in dayTicks" :key="t.t">{{ t.t }}</span></footer>
          <p class="idx-note">{{ daySourceLabel }} · 最近 {{ bars.length }} 个交易日</p>
        </div>
        <p v-else-if="!loading && !error" class="idx-note">本地指数日线仓库尚无该指数</p>
      </template>

      <footer class="idx-foot">
        <button type="button" class="wb-button small" @click="toggleOverlay({kind:'index', code, name:title})">
          {{ picked ? '取消叠加到个股分时' : '叠加到个股分时图' }}
        </button>
        <span v-if="picked" class="idx-note">已在个股分时图上叠加该指数</span>
      </footer>
    </article>
  </dialog>
</template>

<script setup>
import {decodeBars} from './localBars.js'
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import axios from 'axios'
import { SESSION_MINUTES, indexSessionPath, money as fmtMoney } from './studyViews.js'
import { useChartOverlay } from './workbenchContext.js'

const props = defineProps({ code: { type: String, required: true }, name: { type: String, default: '' }, day: { type: String, required: true } })
const emit = defineEmits(['close'])
const dlg = ref(null)
const { overlay, toggleOverlay } = useChartOverlay()
const picked = computed(() => overlay.value?.kind === 'index' && String(overlay.value.code) === String(props.code))

const tab = ref('trend')
const CW = 960, CH = 240, PAD = 12
const trend = ref(null), bars = ref([]), loading = ref(false), error = ref('')
const hover = ref(null)
let seq = 0, opener = null

const title = computed(() => trend.value?.name || props.name || props.code)
const hasTrend = computed(() => trend.value && Object.keys(trend.value.points || {}).length > 0)
const trendPath = computed(() => hasTrend.value ? indexSessionPath(trend.value.points, CW, CH, PAD) : '')
const trendPct = computed(() => trend.value?.points?.[trend.value.at] ?? null)
const trendGaps = computed(() => {
  if (!hasTrend.value) return 0
  const t = trend.value, present = Object.keys(t.points || {}).length
  return Math.max(0, SESSION_MINUTES.filter(hm => t.at ? hm <= t.at : true).length - present)
})
const trendSource = computed(() => trend.value?.source === 'index_bars_5m' ? '本地 5 分钟指数收盘' : 'terminal_evidence 指数分钟')
const ticks = computed(() => ['09:30', '10:30', '11:30', '13:30', '14:30', '15:00'].map(hm => ({
  hm, x: SESSION_MINUTES.indexOf(hm) * (CW / 240) })))

function signed(v, unit = '') { if (v == null || !Number.isFinite(Number(v))) return '—'; const n = Number(v); return (n > 0 ? '+' : '') + n.toFixed(2) + unit }
function fmtPrice(v) { return v == null || !Number.isFinite(Number(v)) ? '—' : Number(v).toFixed(2) }
function tone(v) { const n = Number(v); return Number.isFinite(n) && n > 0 ? 'up' : Number.isFinite(n) && n < 0 ? 'down' : '' }

function hoverTrend(event) {
  const t = trend.value
  if (!t) return
  const box = event.currentTarget.getBoundingClientRect()
  const i = Math.round((event.clientX - box.left) / box.width * 240)
  let best = null
  for (let d = 0; d <= 6 && !best; d++) {
    for (const j of (d ? [i - d, i + d] : [i])) {
      const hm = SESSION_MINUTES[j]
      if (hm && Number.isFinite(t.points[hm])) { best = { hm, j }; break }
    }
  }
  if (!best) { hover.value = null; return }
  const pct = t.points[best.hm]
  const scale = Math.max(.1, ...Object.values(t.points).filter(Number.isFinite).map(Math.abs))
  const base = t.base
  hover.value = { hm: best.hm, pct, price: base ? base * (1 + pct / 100) : t.last,
    x: best.j * (CW / 240), y: CH / 2 - (CH / 2 - PAD) * pct / scale }
}

const lastBar = computed(() => bars.value[bars.value.length - 1] || null)
// 日K来源按根如实标注：本地仓库 + 柚子指数日线（历史）补齐，不混说成"本地"
const daySourceLabel = computed(() => {
  if(bars.value.some(b=>b.cached))return '本地归档 · 柚子指数日线补齐'
  const local = bars.value.filter(b => b.src === 'local').length
  const remote = bars.value.length - local
  if (!remote) return '本地指数日K仓库（index_bars 1d）'
  if (!local) return '柚子指数日线（a0256 · ty=指数）· 本地仓库尚未入库'
  return `本地指数日K仓库 ${local} 根 + 柚子指数日线 ${remote} 根（历史补齐，来源已逐根标记）`
})
const dayPct = computed(() => {
  const b = lastBar.value
  if (!b) return null
  const prev = b.prev_close || (bars.value.length > 1 ? bars.value[bars.value.length - 2].c : null)
  return prev ? (b.c / prev - 1) * 100 : null
})
const candles = computed(() => {
  const list = bars.value
  if (!list.length) return []
  const hi = Math.max(...list.map(b => b.h)), lo = Math.min(...list.map(b => b.l))
  const span = (hi - lo) || 1
  const w = Math.max(1.5, Math.min(10, (CW - 20) / list.length * .62))
  return list.map((b, i) => {
    const x = 10 + (i + .5) * ((CW - 20) / list.length)
    const y = v => (CH - 12) - (v - lo) / span * (CH - 24)
    const top = y(Math.max(b.o, b.c)), bot = y(Math.min(b.o, b.c))
    return { t: b.t, o: b.o, h: b.h, l: b.l, c: b.c, x, w, up: b.c >= b.o,
      hi: y(b.h), lo: y(b.l), top, body: Math.max(1, bot - top) }
  })
})
const gridLines = computed(() => {
  const list = bars.value
  if (!list.length) return []
  const hi = Math.max(...list.map(b => b.h)), lo = Math.min(...list.map(b => b.l))
  return [0, .25, .5, .75, 1].map(f => ({ v: lo + (hi - lo) * f, y: 12 + (CH - 24) * (1 - f) }))
})
const dayTicks = computed(() => {
  const list = bars.value
  if (!list.length) return []
  const idx = [0, Math.floor(list.length / 2), list.length - 1]
  return idx.filter((v, i, a) => a.indexOf(v) === i).map(i => ({ t: list[i].t }))
})

async function load() {
  const id = ++seq, code = props.code, day = props.day
  loading.value = true; error.value = ''
  const base = '/api/workbench/index-chart'
  try {
    const [t, d] = await Promise.all([
      axios.get(base, { params: { code, period: 'trend', day }, timeout: 15000 }),
      axios.get(base, { params: { code, period: 'day', day, limit: 120, format:'compact' }, timeout: 15000 }),
    ])
    if (id !== seq) return
    trend.value = t.data?.code === code ? t.data : null
    bars.value = d.data?.code === code ? (decodeBars(d.data,'bars').bars || []) : []
    if (!trend.value && !bars.value.length) error.value = '该指数暂无可读数据'
  } catch (e) {
    if (id === seq) error.value = '指数图表读取失败，请稍后重试'
  } finally { if (id === seq) loading.value = false }
}

function close() { emit('close') }
function backdrop(event) {
  const rect = dlg.value?.getBoundingClientRect()
  if (!rect) return
  if (event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom) close()
}

watch(() => [props.code, props.day], () => { trend.value = null; bars.value = []; hover.value = null; load() })

onMounted(() => {
  opener = document.activeElement
  if (dlg.value && !dlg.value.open) dlg.value.showModal()
  load()
  window.addEventListener('keydown', esc)
})
function esc(e) { if (e.key === 'Escape') close() }
onBeforeUnmount(() => { window.removeEventListener('keydown', esc); if (opener?.isConnected) opener.focus({ preventScroll: true }) })
</script>

<style scoped>
.idx-chart-dialog{border:0;padding:0;background:transparent;max-width:min(96vw,1080px);width:100%;color:var(--text)}
.idx-chart-dialog::backdrop{background:rgba(10,18,32,.55)}
.idx-card{background:var(--surface);border:1px solid var(--line);border-radius:12px;padding:14px 16px;box-shadow:0 12px 40px rgba(10,20,40,.28)}
.idx-head{display:flex;align-items:center;gap:12px}
.idx-head>div{flex:1;min-width:0}
.idx-head small{color:var(--text-3);font-size:12px}
.idx-head h2{margin:2px 0 0;font-size:18px}
.idx-tabs{display:inline-flex;border:1px solid var(--line);border-radius:8px;overflow:hidden}
.idx-tabs button{border:0;background:transparent;padding:5px 12px;font:inherit;font-size:13px;color:var(--text-2);cursor:pointer}
.idx-tabs button.selected{background:var(--accent-soft);color:var(--accent);font-weight:700}
.idx-close{border:0;background:transparent;font-size:22px;line-height:1;color:var(--text-2);cursor:pointer;padding:0 4px}
.idx-body{margin-top:8px}
.idx-quote{display:flex;align-items:baseline;gap:10px;flex-wrap:wrap;font-variant-numeric:tabular-nums;margin-bottom:4px}
.idx-quote strong{font-size:20px}
.idx-quote span{font-size:14px;font-weight:600}
.idx-quote small{color:var(--text-3);font-size:12px}
.idx-quote .up,.idx-svg.up{color:var(--up)}
.idx-quote .down,.idx-svg.down{color:var(--down)}
.idx-svg{width:100%;height:auto;display:block}
.idx-axis{display:flex;justify-content:space-between;color:var(--text-3);font-size:12px;padding:2px 0 0}
.idx-hover{margin:2px 0;font-size:12px;color:var(--text-2);font-variant-numeric:tabular-nums}
.idx-note{margin:4px 0 0;font-size:12px;color:var(--text-2)}
.idx-foot{display:flex;align-items:center;gap:10px;margin-top:10px;flex-wrap:wrap}
</style>
