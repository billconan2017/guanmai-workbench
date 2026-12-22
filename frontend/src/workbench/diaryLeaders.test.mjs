import test from 'node:test'
import assert from 'node:assert/strict'
import {industryLadders} from './diaryLeaders.js'

test('industry ties are preserved and a solo first board is not labelled a follower',()=>{
  const group=(industry,levels)=>({
    height:Math.max(...levels),count:levels.length,
    stocks:levels.map((height,i)=>({code:industry+i,industry,height})),
  })
  const source=[group('甲',[1]),group('乙',[1,3,3,2]),group('丙',[1,2])]
  const {leaders,firsts}=industryLadders(source)
  assert.deepEqual(leaders.map(x=>x.code),['乙1','乙2','丙1','甲0'])
  assert.deepEqual(firsts.map(x=>x.code),['乙0','丙0'])
  assert.equal(firsts[0].industryHeight,3)
  assert.equal(firsts[0].industryCount,4)
  assert.equal(source[1].stocks[0].industryHeight,undefined)
})
test('a missing member, unknown height or industry excludes the complete group',()=>{
  const s={industry:'甲',code:'000555',height:2}
  const groups=[{count:1,height:2,stocks:[{...s,industry:null}]},
    {count:2,height:2,stocks:[s]}, {count:2,height:2,stocks:[s,{...s,height:null}]}]
  assert.deepEqual(industryLadders(groups),{leaders:[],firsts:[]})
})
