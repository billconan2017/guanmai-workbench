const marker = 'guanmai.chart-page-reload'

function entryUrl(doc, base) {
  const script = doc.querySelector('script[type="module"][src]')
  return script ? new URL(script.getAttribute('src'), base).href : null
}

// Reload only when the server actually advertises a different app. A bad
// current release, an offline tab, or blocked storage must allow manual retry.
export async function newChartRelease(browser = window) {
  try {
    const url = browser.location.href
    const current = entryUrl(browser.document, url)
    if (!current) return false
    const response = await browser.fetch(url, {
      cache: 'no-store',
      headers: {Accept: 'text/html'},
      signal: AbortSignal.timeout(3500),
    })
    if (!response.ok) return false
    const doc = new browser.DOMParser().parseFromString(await response.text(), 'text/html')
    const next = entryUrl(doc, response.url || url)
    if (!next || next === current || browser.sessionStorage.getItem(marker) === next) return false
    browser.sessionStorage.setItem(marker, next)
    return true
  } catch {
    return false
  }
}
