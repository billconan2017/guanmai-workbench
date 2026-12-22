import test from 'node:test'
import assert from 'node:assert/strict'
import {screenView,unpackScreen} from './screenViews.js'

test('market rows are requested only by the active short screener',()=>{
  assert.equal(screenView('screen','short','filters'),'table')
  for(const [page,style,section] of [['overview','short'],['capital','short'],['screen','trend','filters'],['screen','short','decisions']])
    assert.equal(screenView(page,style,section),null)
  for(const page of ['review','data'])assert.equal(screenView(page,'short'),'summary')
})

test('unchanged full universe retains rows; changed and empty universes replace them',()=>{
  const header={rows_version:'1',columns:['code','pct_chg']}
  const initial=unpackScreen({...header,rows:[['000001',0],['600410',null]]})
  assert.deepEqual(initial.rows,[{code:'000001',pct_chg:0},{code:'600410',pct_chg:null}])
  assert.equal(unpackScreen({...header,phase:'stale'},initial).rows, initial.rows)
  assert.throws(()=>unpackScreen({...header,rows_version:'2'},initial))
  assert.deepEqual(unpackScreen({...header,rows_version:'3',rows:[]},initial).rows,[])
})
