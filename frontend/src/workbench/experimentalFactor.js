import {ref, watch} from 'vue'
import axios from 'axios'

export function describeFactor(data, code) {
  const missing = data?.missing?.[code]
  if (missing) return missing.includes('不足400') ? '不足400根' : '日线待核'
  const v = data?.items?.[code]
  if (Number.isFinite(v)) return (v > 0 ? '+' : '') + (100 * v).toFixed(2) + '%'
  return ({loading:'读取中', error:'读取失败', missing:'未发布'})[data?.status] || '未覆盖'
}

export function useExperimentalFactor(selectedDay, get = axios.get) {
  const data = ref(null)
  const refresh = ref(0)
  watch([selectedDay, refresh], async ([day], _, onCleanup) => {
    const controller = new AbortController()
    onCleanup(() => controller.abort())
    const keep = data.value?.day===day && !!data.value?.items && ['ready','partial'].includes(data.value.status)
    if(!keep)data.value = {status:'loading'}
    if (!day) return
    try {
      const response = await get('/api/workbench/research-factor', {params:{day},signal:controller.signal,timeout:5000})
      if (controller.signal.aborted) return
      if (response.data?.day !== day) throw new Error('因子日期不匹配')
      if(!keep || ['ready','partial'].includes(response.data.status))data.value = response.data
    } catch {
      if (!controller.signal.aborted && !keep) data.value = {status:'error'}
    }
  }, {immediate:true})
  const factor = code => describeFactor(data.value, code)
  factor.snapshot = () => data.value
  factor.refresh = () => {refresh.value++}
  factor.title = code => data.value?.missing?.[code] || data.value?.reason ||
    (data.value?.kind === 'retrospective' ? '历史离线研究' : 'Kronos 模型预测') +
    ' · 截止 '+ selectedDay() + (data.value?.target ? ' → ' + data.value.target : '') + ' · 不参与交易'
  return factor
}
