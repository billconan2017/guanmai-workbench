import {ref, shallowRef, watch} from 'vue'
import axios from 'axios'

export const labels = {auction:'候选终态', benchmark:'竞价基准', limit_up:'涨停池'}

export function independentReferences(body, day, daily=false) {
  const ref = body?.independent_reference
  if (!ref || body.day !== day || ref.day !== day || ref.source !== 'fuyao' || body.status === 'ready') return null
  const kinds = daily ? ['limit_up'] : ['auction','benchmark']
  const links = kinds.filter(k => Number.isInteger(ref.available?.[k]) && ref.available[k]>0)
    .map(key => ({key, label:labels[key], count:ref.available[key]}))
  const reason = {not_configured:'柚子未配置', invalid_key:'柚子授权失效', expired:'柚子订阅到期',
    access_denied:'柚子接口未授权'}[body.source_access] || '柚子当日未归档'
  return {links, reason, end:daily ? ref.daily_archive_end : null}
}

// Separate reference pools. Nothing here is merged with the market breadth or trading feed.
export function useFuyaoPanel(day, get = axios.get) {
  const kind = ref(''), receipt = shallowRef(null), busy = ref(false), error = ref('')
  const retry = ref(0)
  watch([day, kind, retry], async ([selected, key], _, onCleanup) => {
    error.value = ''
    receipt.value = null
    busy.value = false
    if (!selected || !key) return
    const controller = new AbortController()
    onCleanup(() => controller.abort())
    busy.value = true
    try {
      const {data} = await get('/api/workbench/fuyao/' + key, {
        params:{day:selected}, signal:controller.signal, timeout:4000,
      })
      if (controller.signal.aborted) return
      if (data?.day !== selected || data.kind !== key || data.source !== 'fuyao') {
        error.value = '日期或来源不符，已隐藏'
      } else if (data.status === 'missing') {
        error.value = data.reason === 'invalid_snapshot' ? '本地归档校验失败' :
          key === 'auction' ? '当日未留存候选终态，可另查竞价基准' : '当日暂无同花顺归档'
      } else if (['ready','partial'].includes(data.status) && data.items?.length && data.items.length === data.count) {
        receipt.value = data
      } else {
        error.value = '本地记录不完整'
      }
    } catch {
      if (!controller.signal.aborted) error.value = '本地读取失败'
    } finally {
      if (!controller.signal.aborted) busy.value = false
    }
  }, {flush:'sync'})
  return {kind, receipt, busy, error, reload:() => retry.value++}
}
