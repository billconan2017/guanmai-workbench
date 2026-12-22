<template>
  <section v-if="compact" class="live-headlines" aria-label="实时要闻">
    <header>
      <strong>实时要闻</strong>
      <small :class="{late:failed || overdue || data?.delayed?.length}" role="status">{{ status }}</small>
    </header>
    <ol v-if="data">
      <li v-for="row in data.items.slice(0,3)" :key="row.url">
        <div><time :datetime="row.time">{{ headlineTime(row.time) }}</time>
          <span :class="{late:row.stale}">{{ row.media }}{{ row.stale?' · 滞后':'' }}</span>
        </div>
        <a :href="row.url" :title="row.title" target="_blank" rel="noopener noreferrer">{{ row.title }}</a>
      </li>
    </ol>
    <button v-else-if="failed" class="wb-button small" @click="load">重试</button>
    <button class="wire-more" type="button" @click="$emit('more')">查看全部 →</button>
  </section>
  <section v-else class="wb-panel nas-panel" :class="{'nas-preview':previewCount}" :aria-label="previewCount ? '实时要闻' : undefined">
    <div class="wb-panel-title">
      <div>
        <h3>{{ previewCount ? '实时要闻' : boards ? '全网热榜' : '财经快讯' }}
          <small v-if="data">{{ boards ? data.boards.length + ' 个榜单' : data.total + ' 个渠道' }}</small>
        </h3>
        <span>自建 NAS · {{ live ? (auto ? '每分钟采集' : '页面自动刷新已暂停') : '当前快照，独立于复盘日期' }}<span v-if="data"> · {{ stamp(data.fetched) }} 采集</span></span>
      </div>
      <div class="nas-actions">
        <button type="button" class="wb-button small" :disabled="busy" @click="load">{{ busy ? '读取中…' : '刷新本地' }}</button>
        <button v-if="previewCount" type="button" class="wb-text-button" @click="$emit('more')">查看全部 →</button>
      </div>
    </div>
    <p v-if="failed || overdue" role="status" class="wb-footnote nas-warn">
      {{ data ? '采集滞后，仍显示上次快照。' : '暂时无法读取快照，请稍后刷新。' }}
    </p>
    <p v-if="previewCount && !data && !failed" role="status" class="wb-footnote">正在读取实时要闻…</p>
    <div v-if="boards && data" class="nas-grid">
      <section v-for="board in data.boards" :key="board.id" class="nas-board">
        <header><strong>{{ board.title }}</strong>
          <small :class="{'nas-warn': board.stale || old(board.updated, 30)}">
            {{ board.stale || old(board.updated, 30) ? '更新滞后 · ' : '' }}{{ stamp(board.updated) }}
          </small>
        </header>
        <ol>
          <li v-for="(row,i) in board.items" :key="row.url">
            <b>{{ i+1 }}</b><a :href="row.url" target="_blank" rel="noopener noreferrer">{{ row.title }}</a>
          </li>
        </ol>
        <p v-if="!board.items.length" class="wb-footnote">暂无可用条目</p>
      </section>
    </div>
    <template v-else-if="data">
      <p v-if="data.delayed.length" class="wb-footnote nas-warn">更新滞后 · {{ data.delayed.join('、') }}</p>
      <p v-if="!data.items.length" class="wb-footnote" role="status">暂无财经快讯</p>
      <ol v-else class="nas-feed">
        <li v-for="row in headlines" :key="row.url">
          <time :datetime="row.time">{{ live ? headlineTime(row.time) : stamp(row.time) }}</time>
          <small :class="{'nas-warn':row.stale}" :title="row.media">{{ row.media }}</small>
          <a :href="row.url" :title="row.title" target="_blank" rel="noopener noreferrer">{{ row.title }}</a>
        </li>
      </ol>
    </template>
  </section>
</template>

<script setup>
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import axios from 'axios'

defineEmits(['more'])
const props = defineProps({
  feed: { type:String, required:true },
  previewCount: { type:Number, default:0 },
  compact: Boolean, live: Boolean, auto: { type:Boolean, default:true }
})
const boards = computed(() => props.feed === 'boards')
const data = ref(null), busy = ref(false), failed = ref(false), now = ref(Date.now())
const headlines = computed(() => {
  const items = data.value?.items || []
  return props.previewCount ? items.slice(0, props.previewCount) : items
})
const overdue = computed(() => data.value && old(data.value.fetched, 4))
const status = computed(() => {
  if (failed.value || overdue.value) return data.value ? '更新滞后' : '读取失败'
  if (!data.value) return '读取中…'
  if (!props.auto) return '刷新已暂停'
  if (data.value.delayed?.length) return '部分渠道滞后'
  return data.value.fetched.slice(11,16) + ' 采集'
})
function headlineTime(t) {
  return t.slice(0,10) === data.value.fetched.slice(0,10) && !overdue.value ? t.slice(11,19) : stamp(t)
}
const controller = new AbortController()
let timer
function old(t, minutes) {
  return !t || !Number.isFinite(Date.parse(t)) || now.value - Date.parse(t) > minutes * 60000
}
function stamp(t) { return t ? t.slice(5,16).replace('T',' ') : '时间待核' }
async function load() {
  if (busy.value) return
  busy.value = true
  try {
    const {data:body} = await axios.get('/assets/nas-' + props.feed + '.json', {
      timeout:8000, signal:controller.signal, headers:{'Cache-Control':'no-cache'}
    })
    if (!body?.fetched || !Array.isArray(boards.value ? body.boards : body.items)) throw new Error()
    data.value = body
    failed.value = false
  } catch {
    failed.value = true
  } finally {
    now.value = Date.now()
    busy.value = false
  }
}
function refresh() {
  now.value = Date.now()
  if (!document.hidden && (!props.live || props.auto)) load()
}
watch(() => props.auto, enabled => { if (enabled && props.live) refresh() })
onMounted(() => {
  load()
  timer = setInterval(refresh, props.live ? 15000 : 60000)
  document.addEventListener('visibilitychange', refresh)
})
onUnmounted(() => {
  clearInterval(timer)
  document.removeEventListener('visibilitychange', refresh)
  controller.abort()
})
</script>

<style scoped>
.live-headlines{display:grid;grid-template-columns:auto minmax(0,1fr) auto;align-items:center;gap:16px;padding:12px 16px;background:var(--surface);border:1px solid var(--line);border-radius:var(--corner,8px);min-width:0}
.live-headlines header{display:grid;gap:4px;white-space:nowrap}
.live-headlines strong{font-size:15px;color:var(--text)}
.live-headlines :is(small,li div){color:var(--text-3);font-size:12px;font-variant-numeric:tabular-nums}
.live-headlines ol{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));margin:0;padding:0;list-style:none}
.live-headlines li{min-width:0;padding:0 14px;border-left:1px solid var(--line)}
.live-headlines li div{display:flex;align-items:center;gap:8px;margin-bottom:4px}
.live-headlines time{color:var(--accent);white-space:nowrap}
.live-headlines a,.live-headlines li span{display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.live-headlines ol li a[href]{display:-webkit-box;-webkit-box-orient:vertical;-webkit-line-clamp:2;min-height:0;white-space:normal;overflow-wrap:anywhere;max-width:100%;min-width:0;color:var(--text);font-size:14px;text-decoration:none;line-height:1.5}
.live-headlines a:hover{text-decoration:underline;color:var(--accent)}
.live-headlines .late{color:#b65a0b}
.live-headlines .wire-more{grid-column:3;cursor:pointer;border:0;background:transparent;color:var(--accent);padding:6px 0;font-size:13px;white-space:nowrap}
@media(max-width:1100px){
  .live-headlines{grid-template-columns:minmax(0,1fr) auto;gap:8px;padding:10px 12px}
  .live-headlines header{display:flex;align-items:baseline;gap:10px}
  .live-headlines .wire-more{grid-column:2;grid-row:1}
  .live-headlines ol{grid-column:1/-1}
  .live-headlines li:first-child{padding-left:0;border:0}
}
@media(max-width:760px){
  .live-headlines ol{grid-template-columns:minmax(0,1fr);gap:8px}
  .live-headlines li{border:0;padding:0;display:grid;grid-template-columns:76px minmax(0,1fr);align-items:start;gap:6px}
  .live-headlines li div{display:grid;gap:1px;margin:0;line-height:1.55}
  .live-headlines li span{font-size:11px}
  .live-headlines time{font-size:11px;font-variant-numeric:tabular-nums}
}

.nas-actions{display:flex;align-items:center;gap:12px;flex-wrap:wrap}
.nas-preview{min-width:0}
.nas-preview .wb-panel-title{flex-wrap:wrap}
.nas-preview .nas-feed li{padding:5px 0}
@media(min-width:761px){
  .nas-preview .nas-feed li a[href]{display:block;min-height:0}
}
.nas-preview .nas-feed li:last-child{padding-bottom:0;border-bottom:0}
.nas-preview .nas-feed time{color:var(--accent)}
.nas-preview .nas-feed :is(a,small){white-space:nowrap;text-overflow:ellipsis;overflow:hidden}
@media(max-width:760px){
  .nas-preview .nas-feed li a[href]{min-height:0;white-space:normal;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical}
}
.nas-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,330px),1fr));gap:14px;margin-top:12px}
.nas-board{border:1px solid var(--line);border-radius:8px;padding:14px;min-width:0}
.nas-board header{display:flex;align-items:baseline;justify-content:space-between;gap:8px;flex-wrap:wrap;padding-bottom:10px;border-bottom:1px solid var(--line-soft)}
.nas-panel ol{padding:0;margin:0;list-style:none}
.nas-panel li{display:grid;align-items:baseline;gap:8px;font-size:14px;line-height:1.5}
.nas-board li{grid-template-columns:20px minmax(0,1fr);margin-top:10px}
.nas-panel :is(time,small,b){font-size:12px;color:var(--text-3);font-variant-numeric:tabular-nums}
.nas-board li:nth-child(-n+3) b,.nas-panel .nas-warn{color:#bb5c12}
.nas-panel a{color:var(--text);text-decoration:none;overflow-wrap:anywhere}
.nas-panel a:hover{color:var(--accent);text-decoration:underline}
.nas-feed li{grid-template-columns:96px 120px minmax(0,1fr);padding:11px 0;border-bottom:1px solid var(--line-soft)}
.nas-feed time{white-space:nowrap}
@media(max-width:760px){.nas-feed li{grid-template-columns:96px 1fr;gap:4px}.nas-feed a{grid-column:1/-1}}
</style>
