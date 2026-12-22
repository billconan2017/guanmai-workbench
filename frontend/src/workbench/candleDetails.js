// Daily changes use the provider's same-bar previous close, never a visible-range anchor.
export function numeric(value){return value==null||value===''||typeof value==='boolean'?null:Number.isFinite(Number(value))?Number(value):null}
const unknownVolume={value:null,unit:null,reason:'单位未核实'}
const noVolume={value:null,unit:null,reason:null}
const sampledSources=new Set(['wb_market_minute','market_snapshot_all','sampled_calibrated_1m'])
function nativeMinuteLots(bar,volume){
 if(!/^量脉原生(?:1|5|15|30|60)分钟$/.test(bar.source) || bar.complete!==true ||
    bar.native_lots_verified===false || bar.volume_unit || volume<=0)return false
 const [open,high,low,close,amount]=['o','h','l','c','a'].map(key=>numeric(bar[key]))
 if([open,high,low,close,amount].includes(null) || low<=0 || amount<=0 ||
    low>Math.min(open,close) || high<Math.max(open,close))return false
 // Whole lots may round by 0.5 lots, quote prices by half a cent and turnover by half a yuan.
 // Alternative scales must fail the same bounds before the amount identifies a lot of 100 shares.
 const rounding=Number.isInteger(volume)?.5:0
 const fits=shares=>(low-.005)*Math.max(0,volume-rounding)*shares<=amount+.5 &&
                    (high+.005)*(volume+rounding)*shares>=amount-.5
 return fits(100) && ![1,1000,10000,1000000].some(fits)
}
function chartVolume(bar){
 if(!bar)return noVolume
 const known=numeric(bar.native_volume)
 // A matching, independently verified native bar can supply lots directly.
 // The snapshot counter itself has no fixed scale across the provider's payloads.
 if(bar.volume_basis==='mixed_unverified')return unknownVolume
 if(bar.native_lots_verified===true && bar.native_evidence_id && bar.native_volume_source && known!==null && known>=0){
   return {value:known,unit:'手'}
 }
 const value=numeric(bar.v)
 if(value===null || value<0)return noVolume
 // A snapshot counter difference is shown only when the backend identified the
 // counter's scale and expressed the difference in lots; it stays marked estimated.
 if(bar.volume_basis==='sampled_counter_lots')return {value,unit:'手',estimated:true}
 if(bar.volume_basis==='sampled_counter' || sampledSources.has(bar.source) ||
    sampledSources.has(bar.source_api) || bar.price_kind==='sampled_quote_ohlc')return unknownVolume
 if(bar.volume_basis==='native_lots' || bar.volume_unit==='手' || bar.native_lots_verified===true || nativeMinuteLots(bar,value)){
   return {value,unit:'手'}
 }
 return {value,unit:bar.volume_unit||'源单位',source:bar.source_api||bar.source||'legacy'}
}

// A single legacy series can keep its own scale. On mixed charts an unidentified
// scale cannot share an axis with verified lots, or a different provider's units.
export function chartVolumes(bars){
 const volumes=new Map()
 const scales=new Set()
 for(const bar of bars){
   if(!bar)continue
   const volume=chartVolume(bar)
   volumes.set(bar,volume)
   if(volume.value!==null)scales.add(volume.source ? volume.unit+'@'+volume.source : volume.unit)
 }
 if(scales.size>1){
   for(const [bar,volume] of volumes)if(volume.source)volumes.set(bar,unknownVolume)
 }
 return volumes
}

export function candleDetails(bar={},volume=chartVolume(bar)){
 const get=k=>numeric(bar[k]),close=get('c'),previous=get('pc'),high=get('h'),low=get('l')
 const change=close!=null&&previous>0?close-previous:null
 return {open:get('o'),close,high,low,change,pct:change==null?null:change/previous*100,
  volume:volume.value,amount:get('a'),amplitude:previous>0&&high!=null&&low!=null?(high-low)/previous*100:null,
  turnover:numeric(bar.turnover_rate ?? bar.turnover)}
}
const fixed=(v,suffix='',signed=false)=>v==null?'—':`${signed&&v>0?'+':''}${v.toFixed(2)}${suffix}`
const magnitude=(v,unit='')=>v==null?'—':Math.abs(v)>=1e8?(v/1e8).toFixed(2)+'亿'+unit:Math.abs(v)>=1e4?(v/1e4).toFixed(2)+'万'+unit:v.toFixed(2)+unit
export function volumeText(volume){
 if(!volume || volume.value===null)return volume?.reason?'—（'+volume.reason+'）':'—'
 if(volume.unit==='源单位')return magnitude(volume.value)+'（源单位）'
 return magnitude(volume.value,volume.unit)+(volume.estimated?'（快照差分）':'')
}
export function candleTooltip(bar,volume=chartVolume(bar)){
 const d=candleDetails(bar,volume)
 return [String(bar.t||bar.time||''),`开盘  ${fixed(d.open)}    收盘  ${fixed(d.close)}`,
 `最高  ${fixed(d.high)}    最低  ${fixed(d.low)}`,
 `涨跌幅  ${fixed(d.pct,'%',true)}    涨跌额  ${fixed(d.change,'',true)}`,
 `成交量  ${volumeText(volume)}`, `成交额  ${magnitude(d.amount,'元')}`,
 `振幅  ${fixed(d.amplitude,'%')}    换手率  ${fixed(d.turnover,'%')}`].join('\n')
}

// The amount can be verified even if the vendor rounds sub-lot volume to zero.
export function minuteTurnover(bar,volume=chartVolume(bar)){
 const amount=numeric(bar.a)
 const text=amount==null?'':'成交额 '+magnitude(amount,'元')
 if(bar.turnover_evidence==='rounded_lots'){
   return [text,'原报 0 手 · 成交股数未核实'].filter(Boolean).join('\n')
 }
 const check={day:'日线核对',bucket:'五分钟核对',zero_pair:'量额均为零'}[bar.turnover_evidence]
 return ['成交量 '+volumeText(volume),text,check].filter(Boolean).join('    ')
}
