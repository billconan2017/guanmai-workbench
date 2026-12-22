import {computed, inject, onUnmounted, ref, watch} from 'vue'

export function useWorkbenchContext() {
  const context = inject('workbenchContext', null)
  return context || {readOnly: ref(false), autoRefresh: ref(true)}
}

// 分时叠加选择：点指数块或板块行后写入 {kind:'index'|'sector', code?, name}，
// 打开任意个股分时图都会以独立颜色叠加这条线；再点一次同一项取消。
export function useChartOverlay() {
  const context = inject('workbenchContext', null)
  return {
    overlay: context?.chartOverlay || ref(null),
    toggleOverlay: context?.toggleChartOverlay || (() => {}),
  }
}

export function toggledOverlay(current, item) {
  if (!item) return null
  const same = current && current.kind === item.kind &&
    (item.kind === 'index' ? String(current.code) === String(item.code) : current.name === item.name)
  return same ? null : item
}

export function useLiveInterval(action, ms) {
  const {readOnly, autoRefresh} = useWorkbenchContext()
  let timer
  const enabled = computed(() => !readOnly.value && autoRefresh.value)
  watch(enabled, active => {
    clearInterval(timer)
    if (active) timer = setInterval(() => {
      if (!document.hidden) action()
    }, ms)
  }, {immediate: true})
  onUnmounted(() => clearInterval(timer))
}
