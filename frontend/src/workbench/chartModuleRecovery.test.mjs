import {test} from 'node:test'
import assert from 'node:assert/strict'
import {newChartRelease} from './chartModuleRecovery.js'

function doc(src) {
  return {querySelector: () => src ? {getAttribute: () => src} : null}
}
function fixture(current, next) {
  const storage = new Map()
  return {
    document: doc(current), location: {href:'http://localhost:8899/?page=capital'},
    fetch: async (_url,options) => {
      assert.equal(options.cache,'no-store')
      return {ok:true,text:async()=>next}
    },
    DOMParser:class { parseFromString(src) { return doc(src) } },
    sessionStorage:{getItem:k=>storage.get(k),setItem:(k,v)=>storage.set(k,v)},
  }
}
test('changed entry triggers only one automatic reload, same build never loops', async () => {
  const browser = fixture('/assets/index-old.js','/assets/index-new.js')
  assert.equal(await newChartRelease(browser),true)
  assert.equal(await newChartRelease(browser),false)
  assert.equal(await newChartRelease(fixture('/assets/index-new.js','/assets/index-new.js')),false)
})
test('offline, invalid HTML and blocked storage all leave manual retry available', async () => {
  const browser = fixture('/assets/index-old.js','/assets/index-new.js')
  browser.sessionStorage.setItem=()=>{throw Error('disabled')}
  assert.equal(await newChartRelease(browser),false)
  browser.fetch=async()=>{throw Error('offline')}
  assert.equal(await newChartRelease(browser),false)
  assert.equal(await newChartRelease(fixture('/assets/index-old.js',null)),false)
})
