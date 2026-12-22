const maxRetries = 6
const windowMs = 30000

export function retryWindowLabel(intervalSeconds) {
  const estimate = Math.min(windowMs / 1000, Math.ceil(intervalSeconds * maxRetries) + 1)
  return `约 ${estimate} 秒内重试`
}

// One request owner per displayed chart. A late completion cannot release its successor.
export function createPeriodReadWindow({visible, retry, expired}) {
  let owner = null, deadline = 0, due = 0, attempts = 0, exhausted = false
  let deadlineTimer, retryTimer

  function finish() {
    clearTimeout(deadlineTimer)
    clearTimeout(retryTimer)
    deadline = due = attempts = 0
  }

  function reset() {
    finish()
    const previous = owner
    owner = null
    exhausted = false
    previous?.abort()
  }

  function expire() {
    reset()
    exhausted = true
    expired()
  }

  function begin() {
    if (exhausted || owner || due) return null
    if (deadline && Date.now() >= deadline) { expire(); return null }
    if (!deadline) {
      deadline = Date.now() + windowMs
      deadlineTimer = setTimeout(expire, windowMs)
    }
    owner = new AbortController()
    return owner
  }

  function schedule() {
    clearTimeout(retryTimer)
    if (!due || !visible() || due >= deadline) return
    retryTimer = setTimeout(() => {
      if (!visible()) return
      if (Date.now() >= deadline) { expire(); return }
      due = 0
      retry(++attempts)
    }, Math.max(0, due - Date.now()))
  }

  function wait(ms) {
    if (attempts >= maxRetries || Date.now() >= deadline) { expire(); return }
    due = Date.now() + ms
    schedule()
  }

  function release(controller) {
    if (controller !== owner) return false
    owner = null
    return true
  }

  return {begin, release, wait, schedule, reset, finish, owns: controller => controller === owner}
}
