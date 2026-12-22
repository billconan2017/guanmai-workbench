<template>
  <section class="wb-panel">
    <div class="wb-panel-title">
      <div>
        <h3>要闻资讯 <small v-if="data?.count">最近 {{ data.count }} 条</small></h3>
        <span>{{ data?.provider==='nas_finance' ? '自建 NAS · 东方财富' : data?.ok ? '柚子 · 东方财富' : '东方财富' }} · {{ data?.stale ? '更新滞后' : '本地归档' }} · {{ data?.fetched_at?.replace('T',' ').slice(0,19) || day }}</span>
      </div>
      <div class="nw-tools">
        <label class="nw-date">日期 <input type="date" :max="today" :value="day" @change="chooseDay" aria-label="要闻日期" /></label>
        <button type="button" class="wb-button small" :disabled="busy" @click="load()">{{ busy ? '读取中…' : '刷新本地' }}</button>
      </div>
    </div>
    <p v-if="error" class="wb-footnote" role="status">{{ error }}</p>
    <p v-if="!data?.rows?.length && !error" class="wb-footnote" role="status">{{ busy ? '读取要闻归档…' : data?.reason || '该日暂无要闻' }}</p>
    <div v-if="data?.rows?.length" class="nw-cols">
      <ol class="nw-list">
        <li v-for="n in data.rows" :key="n.id" class="nw-item">
          <div class="nw-meta"><time>{{ n.show_time.slice(5, 16) }}</time><small>{{ n.media }}</small></div>
          <div class="nw-body">
            <a v-if="n.url" :href="n.url" target="_blank" rel="noopener noreferrer">{{ n.title }}</a>
            <span v-else>{{ n.title }}</span>
            <p v-if="n.summary" class="nw-summary">{{ n.summary }}</p>
          </div>
        </li>
      </ol>
    </div>
  </section>
</template>

<script setup>
import { onMounted, onUnmounted, ref, watch } from 'vue'
import axios from 'axios'

const props = defineProps({ day: { type: String, required: true } })
const emit = defineEmits(['date'])
const today = new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Shanghai' }).format(new Date())
const data = ref(null), busy = ref(false), error = ref('')
let seq = 0, controller

function chooseDay(event) {
  const value = event.target.value
  if (!/^\d{4}-\d{2}-\d{2}$/.test(value) || value > today) return
  emit('date', value)
}

async function load() {
  const day = props.day, id = ++seq
  controller?.abort()
  controller = new AbortController()
  busy.value = true; error.value = ''
  try {
    const { data: body } = await axios.get('/api/review/youzi/news', { params: { day, limit: 120 }, timeout: 8000, signal:controller.signal })
    if (id !== seq) return
    data.value = body
  } catch (e) {
    if (id === seq) error.value = typeof e.response?.data?.detail === 'string' ? e.response.data.detail : '要闻读取失败'
  } finally { if (id === seq) busy.value = false }
}

watch(() => props.day, () => {
  data.value = null
  load()
}, { immediate: true })
let timer
onMounted(() => {
  timer = setInterval(() => {
    if (props.day === today && !busy.value && !document.hidden) load()
  }, 60000)
})
onUnmounted(()=>{clearInterval(timer);++seq;controller?.abort()})
</script>

<style scoped>
.nw-tools{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.nw-date{display:flex;align-items:center;gap:6px;font-size:12px;color:var(--text-2)}
.nw-date input{border:1px solid var(--line);border-radius:6px;padding:5px 8px;font-size:12px;background:var(--surface);color:var(--text)}
.nw-list{list-style:none;margin:0;padding:0;display:grid;gap:0}
.nw-item{display:grid;grid-template-columns:104px minmax(0,1fr);gap:12px;padding:10px 0;border-bottom:1px solid var(--line-soft)}
.nw-item:last-child{border-bottom:0}
.nw-meta{display:flex;flex-direction:column;gap:2px;font-size:12px;color:var(--text-3);font-variant-numeric:tabular-nums}
.nw-meta time{white-space:nowrap}
.nw-body{min-width:0}
.nw-body a,.nw-body span{display:block;color:var(--text);font-size:14px;line-height:1.45;text-decoration:none}
.nw-body a:hover{color:var(--accent)}
.nw-summary{margin:4px 0 0;color:var(--text-2);font-size:12px;line-height:1.6;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
@media(max-width:760px){.nw-item{grid-template-columns:minmax(0,1fr);gap:3px}.nw-meta{flex-direction:row;gap:8px}}
</style>
