import {onScopeDispose, ref, watch} from 'vue'
import axios from 'axios'

// Track the actual transport lifetime. Axios can reject an aborted request
// without returning error.config, or with a cloned config. Neither case can
// leave a pending read on the current page.
export function usePageLoading(route, client=axios) {
  const slow = ref(false)
  let accepting, timer
  function reset() {
    const current = new Set()
    accepting = current
    slow.value = false
    clearTimeout(timer)
    timer = setTimeout(() => {
      accepting = null
      slow.value = current.size > 0
    }, 300)
    return current
  }
  let page
  watch(route, () => { page = reset() }, {immediate:true, flush:'sync'})
  const enter = client.interceptors.request.use(config => {
    if (!accepting || config.method !== 'get' || !config.url?.startsWith('/')) return config
    const reads = accepting
    const transport = axios.getAdapter(config.adapter || client.defaults.adapter, config)
    config.adapter = async req => {
      const id = Symbol()
      reads.add(id)
      const finish = () => {
        reads.delete(id)
        if (reads === page && !reads.size) slow.value = false
      }
      req.signal?.addEventListener('abort', finish, {once:true})
      try {
        return await transport(req)
      } finally {
        req.signal?.removeEventListener('abort', finish)
        finish()
      }
    }
    return config
  }, undefined, {synchronous:true})
  onScopeDispose(() => {
    clearTimeout(timer)
    client.interceptors.request.eject(enter)
    accepting = page = null
  })
  return slow
}
