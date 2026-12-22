import {test} from 'node:test'
import assert from 'node:assert/strict'
import {decodeBars, archivePeriod} from './localBars.js'
test('stock and index packets retain nullable amounts, origin and actual zero volume',()=>{
  for(const k of ['items','bars']){
    const p={columns:['t','o','h','l','c','v'],extra_columns:['src','a'],[k]:[['09:35',1,2,1,2,0]],extras:[['sina',null]]}
    assert.deepEqual(decodeBars(p,k)[k],[{t:'09:35',o:1,h:2,l:1,c:2,v:0,a:null,src:'sina'}])
  }
})
test('objects and unbuilt archives pass through, 1h and day map to the expected basis',()=>{
 const obj={rows:[],status:'warming'}
 assert.equal(decodeBars(obj,'rows'),obj)
 assert.equal(archivePeriod('day'),'1d')
 assert.equal(archivePeriod('1h'),'60m')
 assert.equal(archivePeriod('trend'),undefined)
})
