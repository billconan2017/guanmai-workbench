import axios from 'axios'
import {computed, ref, watch} from 'vue'
import {resolveMoodFields} from './moodFields.js'

export function useMoodFields(day, mode, page, get = axios.get, ready = null) {
  const mood = ref(null), snapshot = ref(null), errors = ref({}), loading = ref(false)
  const fields = computed(()=>resolveMoodFields(day.value, mood.value, snapshot.value, Object.values(errors.value)))
  const visible = computed(()=>['overview','mood'].includes(page.value))
  const pending = new Map()

  function read(path, destination) {
    const key = [day.value, mode.value, path].join('/')
    if (pending.has(key)) return pending.get(key).promise
    const controller = new AbortController(), selected = day.value, context = mode.value
    const current = ()=>!controller.signal.aborted && selected === day.value && context === mode.value
    const promise = Promise.resolve().then(()=>current() && get('/api/workbench/'+path, {
      params:{day:selected}, signal:controller.signal, timeout:10000
    })).then(({data})=>{
      if (!current()) return
      if (data?.day !== selected) throw Error('来源日期不匹配')
      destination.value = data
      delete errors.value[path]
    }).catch(()=>{
      if (current()) errors.value[path] = path+'：本地读取失败，请重新读取'
    }).finally(()=>{
      if (pending.get(key)?.controller === controller) pending.delete(key)
      loading.value = pending.size > 0
    })
    pending.set(key,{controller,promise})
    loading.value = true
    return promise
  }

  function refresh() {
    // 交易日历未就绪时，不发带日期的行情读请求，避免用自然日抢跑（休市日会先用今天发一次）。
    if (ready && !ready.value) return Promise.resolve()
    const work = [read('market-mood',mood)]
    if (visible.value) work.push(read('mood-snapshot',snapshot))
    return Promise.all(work)
  }
  function clear() {
    for (const {controller} of pending.values()) controller.abort()
    pending.clear()
    mood.value = snapshot.value = null
    errors.value = {}
    loading.value = false
  }
  function refreshMissing() {
    if (!visible.value || mode.value !== 'live' || (ready && !ready.value)) return
    const {sample,up,down,limit,broken} = fields.value
    if (!(sample.value>0) || up.value==null || down.value==null) read('market-mood',mood)
    if (limit.value==null || broken.value==null) read('mood-snapshot',snapshot)
  }
  watch([visible, ready], ([active, rdy])=>{ if (active && (!ready || rdy)) refresh() })
  return {mood, snapshot, fields, errors, loading, refresh, refreshMissing, clear}
}
