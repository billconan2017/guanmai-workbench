<template><div class="quote-plot">
  <div v-if="context.series.length || context.events.length" class="minute-evidence">
    <button type="button" v-for="s in context.series" :key="s.id" :title="s.title"
      :class="s.id" :aria-pressed="shown[s.id]" @click="shown[s.id]=!shown[s.id]">{{shown[s.id]?'取消对比':'＋ 对比'}} {{s.label}}</button>
    <span v-for="e in context.events" :key="e.label" :title="'记录时间 · '+(e.detail || e.source)">
      {{e.at.slice(11,19)}} {{e.label}}</span>
  </div>
  <div v-if="overlayPick" class="minute-evidence chart-overlay-pick">
    <button type="button" class="overlay-series" :aria-pressed="overlayOn" :title="overlayTitle" @click="overlayOn=!overlayOn">
      {{overlayOn?'取消叠加':'＋ 叠加'}} {{overlayPick.kind==='index'?'指数':'板块'}} · {{overlayPick.name||overlayPick.code}}
    </button>
    <span v-if="overlayError">{{overlayError}}</span>
    <button type="button" class="overlay-clear" title="清除叠加" @click="clearOverlay">清除</button>
  </div>
  <div v-if="trades.length" class="chart-fill-picker"><span>模拟成交</span>
    <select aria-label="选择历史成交" :value="chosen?.key" @change="focusKey=$event.target.value;locate()">
      <option v-for="t in trades" :key="t.key" :value="t.key">{{t.text}}</option>
    </select><button type="button" :disabled="!chosen || locatedKey===chosen.key" @click="locate">{{chosen && locatedKey===chosen.key?'已定位':'定位'}}</button>
    <span v-if="chosen && locatedKey===chosen.key" role="status" class="chart-located">定位至 {{chosen.text}}</span>
  </div>
  <div class="chart-panels">
   <div ref="el" class="price-canvas" :aria-label="name+'价格和成交量'"></div>
   <small v-if="trend && !hasVolume" class="empty-volume">此段行情暂无分时成交量</small>
  </div>
  <div class="quote-chart-footer">
    <div v-if="period==='trend'" class="trend-range" aria-label="分时显示范围">
      <button v-if="auctionToggle" type="button" @click="auctionOn=true" :aria-pressed="auctionOn">竞价分时</button>
      <button type="button" @click="auctionOn=false" :aria-pressed="!auctionToggle || !auctionOn">全天</button>
    </div>
    <span>{{range}}</span>
    <div><button type="button" v-if="!trend" aria-label="显示全部历史" @click="showAll">全部历史</button><button type="button" aria-label="图表放大" @click="zoom(.6)">＋</button><button type="button" aria-label="图表缩小" @click="zoom(1.6)">−</button><button type="button" aria-label="恢复图表缩放" @click="reset">复位</button></div>
  </div>
</div></template>
<script setup>
import {computed,onMounted,onBeforeUnmount,ref,watch,nextTick} from 'vue'
import axios from 'axios'
import {terminalOverlay} from './terminalEvidence.js'
import * as echarts from 'echarts/core'
import {CandlestickChart,LineChart,BarChart} from 'echarts/charts'
import {GridComponent,TooltipComponent,DataZoomComponent,MarkLineComponent,MarkPointComponent} from 'echarts/components'
import {CanvasRenderer} from 'echarts/renderers'
import {chartFills} from './tradeMarkers.js'
import {useChartLedger} from './chartLedger.js'
import {useChartOverlay} from './workbenchContext.js'
import {minuteOverlay,minuteTip,overlayKey} from './minuteProvenance.js'
import {candleTooltip,chartVolumes,minuteTurnover} from './candleDetails.js'
import {percentageLabel,priceScale,zoomWindow,defaultWindow,axisLabel as axisLabelText} from './chartScale.js'
import {fillAxis,isTrend,periods,priceSeries} from './chartPeriods.js'

echarts.use([CandlestickChart,LineChart,BarChart,GridComponent,TooltipComponent,DataZoomComponent,MarkLineComponent,MarkPointComponent,CanvasRenderer])
const props=defineProps({period:String,model:Object,code:String,day:String,signalDay:String,cutoff:String,preferredAt:String,confirmTime:String})
const name=computed(()=>periods.find(p=>p[0]===props.period)?.[1]||'行情')
const trend=computed(()=>isTrend(props.period))
const model=computed(()=>props.model)
const evidence=ref(null), shown=ref({benchmark:false,industry:false})
const context=computed(()=>terminalOverlay(evidence.value,model.value,props.code,props.day))
const comparisons=computed(()=>context.value.series.filter(s=>shown.value[s.id]))
// 点击指数块 / 板块行后叠加到分时图：独立颜色，涨跌幅按本股昨收折算成价格轴。
const {overlay:overlayPick, toggleOverlay}=useChartOverlay()
// 分时主线只有一条：厂商采样 + 新浪/柚子两条公开补洞腿在本地仓拟合后的单一序列，
// 来源逐点标注在 tooltip（minuteTip），不再前端直拉柚子画第二条叠加线。
const overlayData=ref(null), overlayOn=ref(true), overlayError=ref('')
const overlayTitle=computed(()=>overlayData.value?.note || overlayData.value?.reason || '来自板块/指数分钟序列')
function clearOverlay(){if(overlayPick.value)toggleOverlay(overlayPick.value)}
watch([()=>props.period,()=>props.day,()=>props.code,()=>JSON.stringify(overlayPick.value||null)],async ([period,day,,picked],prev,cleanup)=>{
 overlayData.value=null; overlayError.value=''
 if(period!=='trend'||!day||!overlayPick.value)return
 const item=JSON.parse(picked)
 const controller=new AbortController()
 cleanup(()=>controller.abort())
 const params=item.kind==='index'?{day,kind:'index',code:item.code}:{day,kind:'sector',name:item.name}
 try{
   const {data}=await axios.get('/api/workbench/chart-overlay',{params,signal:controller.signal,timeout:20000})
   if(controller.signal.aborted)return
   if(data?.status==='ready' && data.points && Object.keys(data.points).length){overlayData.value=data;overlayOn.value=true}
   else overlayError.value=data?.reason||'没有可叠加的分钟点位'
 }catch{ if(!controller.signal.aborted)overlayError.value='叠加线读取失败' }
},{immediate:true})
// 集合竞价分时（09:15–09:25）：来自量脉逐笔真实撮合价；当天进入连续竞价后隐藏。
const auction=ref(null),auctionOn=ref(true)
const AUCTION_SLOTS=Array.from({length:11},(_,i)=>'09:'+String(15+i).padStart(2,'0'))
function shClock(){
 const parts=new Intl.DateTimeFormat('en-GB',{timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false}).formatToParts(new Date())
 const get=t=>parts.find(p=>p.type===t)?.value
 return {day:`${get('year')}-${get('month')}-${get('day')}`,hm:`${get('hour')}:${get('minute')}`}
}
const auctionToggle=computed(()=>{
 const a=auction.value
 if(!a || a.status!=='ready' || !a.points?.length || a.code!==props.code || a.day!==props.day)return false
 const now=shClock()
 return !(props.day===now.day && now.hm>='09:30')
})
const auctionView=computed(()=>auctionToggle.value && auctionOn.value && props.period==='trend' ? auction.value : null)
watch([()=>props.period,()=>props.code,()=>props.day],async ([period,code,day],prev,cleanup)=>{
 auction.value=null
 if(period!=='trend'||!code||!day)return
 // 当天进入连续竞价（>=09:30）后竞价段本来就不显示，不再向网关要逐笔。
 const now=shClock()
 if(day===now.day && now.hm>='09:30')return
 const controller=new AbortController()
 cleanup(()=>controller.abort())
 try{
   const {data}=await axios.get('/api/live/auction-curve/'+code,{params:{day},signal:controller.signal,timeout:20000})
   if(!controller.signal.aborted && data?.code===code && data?.day===day){auction.value=data;auctionOn.value=true}
 }catch{ /* 竞价逐笔拿不到就只画连续竞价，不补点 */ }
},{immediate:true})
const lastMinute=()=>props.period==='trend'?model.value.dates.findLast(t=>model.value.bars.has(t)):null
watch([()=>props.period,()=>props.code,()=>props.day,lastMinute],async ([period,code,day],prev,cleanup)=>{
 if(!prev||period!==prev[0]||code!==prev[1]||day!==prev[2])evidence.value=null
 if(period!=='trend'||!code||!day)return
 const controller=new AbortController()
 cleanup(()=>controller.abort())
 try{
   const {data}=await axios.get('/api/workbench/terminal-evidence/'+code,{params:{day},signal:controller.signal,timeout:4500})
   if(!controller.signal.aborted&&Array.isArray(data?.events))evidence.value=data
 }catch{ /* Optional retrospective context cannot block price rendering. */ }
},{immediate:true})
const volumes=computed(()=>chartVolumes(model.value.bars.values()))
const hasVolume=computed(()=>[...volumes.value.values()].some(v=>Number.isFinite(v.value)))
const {fills}=useChartLedger(),focusKey=ref('')
const trades=computed(()=>chartFills(fills.value,props.code,props.day,false,props.cutoff)
  .map(t=>({...t,axis:fillAxis(t,props.period,model.value)})).filter(t=>model.value.bars.has(t.axis)))
const chosen=computed(()=>trades.value.find(t=>t.key===focusKey.value)||trades.value.find(t=>t.at===props.preferredAt)||trades.value.at(-1))
const el=ref(),range=ref(''),locatedKey=ref('')
let chart,observer,start=0,end=100
const money=n=>Number.isFinite(n)?n.toFixed(2):'—'
function locate(){
 const {dates}=model.value,index=dates.indexOf(chosen.value?.axis)
 if(index<0)return
 locatedKey.value=chosen.value.key
 const n=Math.max(1,dates.length-1),w=trend.value?20:12
 start=100*Math.max(0,index-w)/n;end=100*Math.min(n,index+w)/n;draw()
}
function reset(){locatedKey.value='';if(trend.value){start=0;end=100}else{const w=defaultWindow(props.period,model.value.dates.length);start=w.start;end=w.end}draw()}
function showAll(){locatedKey.value='';start=0;end=100;draw()}
function zoom(f){
 locatedKey.value=''
 const w=zoomWindow(start,end,f,model.value.dates.length)
 start=w.start;end=w.end;draw()
}
function hide(){if(!chart)return;chart.dispatchAction({type:'hideTip'});chart.dispatchAction({type:'updateAxisPointer',currTrigger:'leave'})}
function outside(event){if(el.value && !el.value.contains(event.target))hide()}
function draw(){
 if(!chart)return
 // echarts notMerge rebuilds TooltipView, but its dispose() never clears the
 // pending _keepShow timeout. Invalidate the old view's replay coordinates
 // (hideTip -> manuallyHideTip) BEFORE setOption, or zoom/pan revives the old
 // date's tooltip on top of the new one (cross-date overlap).
 hide()
 const theme=getComputedStyle(el.value)
 const token=(key,fallback)=>theme.getPropertyValue(key).trim() || fallback
 const colorUp=token('--up','#d33143'),colorDown=token('--down','#158451')
 const lineColor=token('--line-soft','#e5eaf2'),priceColor=token('--accent','#2563eb')
 const labelStyle={color:token('--text-3','#60718a'),fontSize:12}
 const colors=[token('--warn','#b7791f'),priceColor,token('--violet','#6d4bd8'),token('--teal','#0f8f85')]
 const axisInk=token('--text-2','#495a71'),surface=token('--surface','#ffffff')
 const {bars,base}=model.value,line=trend.value
 const auctionPoints=auctionView.value?.points||[]
 const auctionPrices=new Map(auctionPoints.map(p=>[props.day+' '+p.hm,p.price]))
 let dates=model.value.dates
 let rows=dates.map(t=>bars.get(t))
 if(auctionPrices.size){
   const keys=AUCTION_SLOTS.map(hm=>props.day+' '+hm).filter(k=>auctionPrices.has(k))
   dates=[...keys,...dates]
   rows=[...keys.map(()=>null),...rows]
 }
 const focused=props.period==='trend' && (start>0 || end<100)
 const indexes=[Math.round(start*(dates.length-1)/100),Math.round(end*(dates.length-1)/100)]
 const timeAt=i=>props.period==='trend'?dates[i].slice(11):dates[i]
 range.value=dates.length?(timeAt(indexes[0])+' — '+timeAt(indexes[1])):''
 const values=[]
 for(const b of rows.slice(indexes[0],indexes[1]+1))if(b){values.push(...(line?[b.c,b.live_price,b.avg_price]:[b.h,b.l]))}
 values.push(...auctionPrices.values())
 const guides=[]
 for(const t of context.value.markers.keys())guides.push({xAxis:t,label:{show:false},lineStyle:{color:colors[2],type:'dashed'}})
 if(line&&base>0)guides.push({yAxis:base,label:{show:false},lineStyle:{type:'solid',width:1,opacity:.36}})
 if(props.period==='five')for(let i=1;i<dates.length;i++)if(dates[i].slice(0,10)!==dates[i-1].slice(0,10))guides.push({xAxis:dates[i],label:{show:false}})
 if(props.period==='day'&&bars.has(props.signalDay))guides.push({xAxis:props.signalDay,label:{formatter:'信号日',position:'insideEndTop'}})
 if(props.period==='trend'&&props.confirmTime){
   const t=props.day+' '+props.confirmTime
   if(bars.has(t))guides.push({xAxis:t,label:{formatter:'买点确认',position:'insideEndTop'}})
 }
 const lastObserved=rows.findLastIndex(Boolean)
 const pointSize=(_value,{dataIndex:i})=>!rows[i]?0:i===lastObserved?7:(!rows[i-1] && !rows[i+1])?5:0
 const main={name:line?'价格':name.value,type:line?'line':'candlestick',
   data:priceSeries(rows,line,props.period),barMaxWidth:45,showSymbol:line,showAllSymbol:true,symbol:'circle',symbolSize:line?pointSize:undefined,connectNulls:false,
   lineStyle:{width:line?2:1.7,color:priceColor},itemStyle:{color:line?priceColor:colorUp,color0:colorDown,borderColor:line?surface:colorUp,borderColor0:colorDown},
   markLine:{silent:true,symbol:'none',lineStyle:{type:'dashed',color:axisInk},data:guides},
   markPoint:{symbol:'pin',symbolSize:27,data:trades.value.map(t=>{
     const buy=t.side==='buy',b=bars.get(t.axis),focused=locatedKey.value===t.key
     return {name:t.text,coord:[t.axis,line?t.price:buy?b.l:b.h],symbolRotate:buy?180:0,symbolSize:focused?36:27,itemStyle:{color:buy?colorUp:colors[3],borderWidth:focused?2:0,borderColor:priceColor},
       label:{color:surface,formatter:t.action==='add'?'补':t.action==='reduce'?'减':buy?'买':'卖'},
       tooltip:{formatter:()=>t.text}}
   })}}
 // A dashed bridge is visual only. Never supply a price for a missing observation.
 const gapCounts=new Map()
 if(line){
   let previous=-1
   for(let i=0;i<rows.length;i++)if(rows[i]){
     if(previous>=0 && i>previous+1 && dates[i].slice(0,10)===dates[previous].slice(0,10)){
       const count=(i-previous-1)*model.value.step
       main.markLine.data.push([{coord:[dates[previous],rows[previous].c],lineStyle:{type:'dashed',width:1.6,color:priceColor,opacity:.7}}, {coord:[dates[i],rows[i].live_price??rows[i].c],label:{show:false}}])
       for(let j=previous+1;j<=i;j++)gapCounts.set(dates[j],count)
     }
     previous=i
   }
 }
 const overlay=minuteOverlay(model.value.provenance,props.period==='trend')
 const series=[main]
 for(const run of overlay.runs){
   // 分时轴按逐点 trend_key 对齐（截到分钟与轴 dates 同格式）；5分钟轴按 bucket。
   const points=new Map(run.map(p=>[overlayKey(p,props.period==='trend'),p.price]))
   // Plot only observed carries. Each run is a separate series so recesses and real
   // candles are never joined across a gap; native OHLC and volume stay intact.
   const data=dates.map(t=>points.get(t)??null)
   for(const p of points.values())values.push(p)
   series.push({name:'重复填充',type:'line',data,connectNulls:false,
     showSymbol:points.size===1,symbol:'diamond',symbolSize:5,
     lineStyle:{type:'dashed',width:2.5,color:colors[0]},itemStyle:{color:colors[0]},z:8})
 }
 if(line){
   for(const refLine of comparisons.value){
     const color=refLine.id==='industry'?colors[3]:colors[2]
     values.push(...refLine.data.slice(indexes[0],indexes[1]+1).filter(Number.isFinite))
     series.push({type:'line',name:refLine.label,data:refLine.data,connectNulls:false,
       showSymbol:true,showAllSymbol:true,symbol:'circle',symbolSize:3,itemStyle:{color},lineStyle:{color,width:1.1},z:1})
   }
   const overlayPcts=overlayOn.value && overlayData.value?.status==='ready' ? overlayData.value.points : null
   if(overlayPcts && overlayData.value.day===props.day && base>0){
     const overlayColor=theme.getPropertyValue('--overlay').trim() || '#c026d3'
     const data=dates.map(t=>{const pct=overlayPcts[t.slice(11,16)];return Number.isFinite(pct)?base*(1+pct/100):null})
     values.push(...data.filter(Number.isFinite))
     if(data.some(Number.isFinite))series.push({type:'line',name:overlayData.value.name||'叠加',data,connectNulls:false,
       showSymbol:true,showAllSymbol:true,symbol:'circle',symbolSize:3,itemStyle:{color:overlayColor},lineStyle:{color:overlayColor,width:1.2},z:1})
   }
   if(rows.some(b=>Number.isFinite(b?.avg_price)))series.push({type:'line',name:'分时均价',data:rows.map(b=>b?.avg_price??null),
     showSymbol:false,connectNulls:false,lineStyle:{width:1.2,color:colors[0]}})
 }else{
   for(const [i,n] of [5,10,20,60].entries()){
     const ma=rows.map((_,j)=>{if(j+1<n)return null;const slice=rows.slice(j+1-n,j+1);return slice.every(Boolean)?slice.reduce((sum,b)=>sum+b.c,0)/n:null})
     values.push(...ma.slice(indexes[0],indexes[1]+1))
     series.push({type:'line',name:'MA'+n,data:ma,showSymbol:false,lineStyle:{width:1.15,color:colors[i]}})
   }
 }
 if(auctionPrices.size && line)series.push({name:'集合竞价',type:'line',data:dates.map(t=>auctionPrices.get(t)??null),connectNulls:false,
   showSymbol:true,showAllSymbol:true,symbol:'circle',symbolSize:3,itemStyle:{color:colors[0]},lineStyle:{color:colors[0],width:1.6,type:'dashed'},z:6})
 series.push({type:'bar',name:'成交量',xAxisIndex:1,yAxisIndex:1,data:rows.map(b=>{
   const value=volumes.value.get(b)?.value
   return value!=null?{value,itemStyle:{color:b.c>=b.o?colorUp:colorDown,opacity:.60}}:null
 })})
 const axis={type:'category',data:dates,boundaryGap:!line,axisTick:{show:false},axisLine:{lineStyle:{color:lineColor}}}
 const scale=priceScale(values,base,line && base>0 && !focused,!line)
 const minuteTimes=new Map([['09:25','09:25'],['10:30','10:30'],['11:30','11:30/13:00'],['14:00','14:00'],['15:00','15:00']])
 const formatX=(v,i)=>{
   if(props.period==='trend')return i===0?v.slice(11,16):minuteTimes.get(v.slice(11,16))||v.slice(11,16)
   return axisLabelText(props.period,v)
 }
 const axisLabel={...labelStyle,hideOverlap:true,formatter:formatX}
 if(props.period==='trend'){
   const spacing=Math.max(1,Math.ceil((indexes[1]-indexes[0])/(el.value.clientWidth<500?3:6)))
   axisLabel.interval=focused ? (i,v)=>(dates.indexOf(v)-indexes[0])%spacing===0 :
     (i,v)=>i===0 || minuteTimes.has(v.slice(11,16))
 }
 if(props.period==='five')axisLabel.interval=(i)=>i===0 || dates[i].slice(0,10)!==dates[i-1].slice(0,10)
 chart.setOption({animation:false,grid:[{left:55,right:line?62:18,top:15,height:'54%'},{left:55,right:line?62:18,top:'73%',height:'11%'}],
   tooltip:{trigger:'axis',backgroundColor:surface,borderColor:lineColor,textStyle:{color:token('--text','#152135'),fontSize:12},axisPointer:{type:'cross'},renderMode:'richText',confine:true,hideDelay:0,transitionDuration:0,
    triggerOn:'mousemove|click',formatter:params=>{const key=params?.[0]?.axisValue,b=bars.get(key),trace=minuteTip(overlay.buckets.get(key))
      const auctionPrice=auctionPrices.get(key)
      if(auctionPrice!=null)return [key,'集合竞价 '+money(auctionPrice)+(base>0?'    '+percentageLabel(auctionPrice,base):'')].join('\n')
      const inputs=model.value.missingInputs?.[key]
      if(inputs?.length)return [key,'缺有效 5 分钟线',inputs.map(t=>t.slice(11,16)).join('、')].join('\n')
      const refs=comparisons.value.flatMap(s=>{
        const pct=s.points[key?.slice(11,16)]
        return Number.isFinite(pct)?[s.label+'  '+(pct>0?'+':'')+pct.toFixed(2)+'%']:[]
      })
      const overlayPcts=overlayOn.value && overlayData.value?.status==='ready' ? overlayData.value.points : null
      const overlayPct=overlayPcts?.[key?.slice(11,16)]
      if(Number.isFinite(overlayPct))refs.push((overlayData.value.name||'叠加')+'  '+(overlayPct>0?'+':'')+overlayPct.toFixed(2)+'%')
      for(const e of context.value.markers.get(key)||[])refs.push(e.at.slice(11,19)+' '+e.label+' · '+(e.detail||''))
      if(!b)return [key,trace || (gapCounts.has(key)?'缺 '+gapCounts.get(key)+' 分钟':'无已采价格'),...refs].join('\n')
      const volume=volumes.value.get(b)
      const shownPrice=b.live_price??b.c
      const info=line?[b.live_at||key,'现价 '+money(shownPrice)+'    当日涨跌幅 '+percentageLabel(shownPrice,b.pc), '均价 '+money(b.avg_price),minuteTurnover(b,volume)].join('\n'):candleTooltip(b,volume)+(props.period==='4h' && b.complete===false?'\n进行中 · 截至 '+b.asof?.slice(11,19):(b.partial||b.provisional?'\n'+(props.period==='day'?'暂记行情':'本周期未完整')+(b.asof?' · '+b.asof.slice(11,19):''):''))
      const missing=b.missing_minutes?.length || gapCounts.get(key) || 0
      return [info,...refs,...(b.derived_from?[b.input_count+' × 5 分钟 · '+b.source]:[]),...(trace?[trace]:[]),...(missing?['缺 '+missing+' 分钟']:[]),...trades.value.filter(t=>t.axis===key).map(t=>t.text)].join('\n')}},
   axisPointer:{link:[{xAxisIndex:[0,1]}]},xAxis:[{...axis,axisLabel:{show:false}},{...axis,gridIndex:1,axisLabel}],
   yAxis:[{...scale,type:'value',scale:true,axisPointer:{label:{formatter:p=>money(p.value)}},axisLabel:{...labelStyle,formatter:money},splitLine:{lineStyle:{color:lineColor}}},
    {gridIndex:1,scale:true,axisPointer:{label:{precision:0}},splitNumber:2,splitLine:{show:false},axisLabel:{...labelStyle,formatter:n=>n>=10000?(n/10000).toFixed(0)+'万':n}},
    {...scale,type:'value',position:'right',show:line&&base>0,axisPointer:{show:line&&base>0,label:{formatter:p=>percentageLabel(p.value,base)}},axisLabel:{...labelStyle,formatter:n=>percentageLabel(n,base),color:n=>n>base?colorUp:colorDown},splitLine:{show:false}}],
   dataZoom:[{type:'inside',xAxisIndex:[0,1],start,end,filterMode:'filter'},{type:'slider',xAxisIndex:[0,1],start,end,bottom:2,height:20,showDetail:false,borderColor:lineColor,backgroundColor:surface,fillerColor:token('--accent-soft','#eaf0ff'),handleStyle:{color:priceColor},dataBackground:{lineStyle:{color:axisInk},areaStyle:{color:lineColor}}}],
   series},true)
}
watch([model,trades,comparisons,overlayData,overlayOn,()=>JSON.stringify(overlayPick.value||null)],()=>nextTick(draw))
onMounted(()=>{
 chart=echarts.init(el.value);observer=new ResizeObserver(()=>chart?.resize());observer.observe(el.value)
 chart.getZr().on('globalout',hide)
 chart.on('datazoom',e=>{locatedKey.value='';const d=e.batch?.[0]||e;start=d.start??start;end=d.end??end;draw()})
 document.addEventListener('pointerdown',outside,true);window.addEventListener('scroll',hide,true);window.addEventListener('blur',hide)
 reset()
})
onBeforeUnmount(()=>{document.removeEventListener('pointerdown',outside,true);window.removeEventListener('scroll',hide,true);window.removeEventListener('blur',hide);observer?.disconnect();chart?.dispose();chart=null})
</script>
<style scoped>
.quote-chart-footer{flex-wrap:wrap}
.trend-range{display:inline-flex;gap:2px;padding:2px;border-radius:7px;background:var(--surface-2)}
.trend-range button[aria-pressed=true]{background:var(--accent-soft);font-weight:700;border-radius:6px}
.trend-range button[aria-pressed=false]{color:var(--text-2)}
.minute-evidence{display:flex;align-items:center;gap:4px 10px;flex-wrap:wrap;font-size:12px;color:var(--text-2);font-variant-numeric:tabular-nums}
.minute-evidence button{background:transparent;border:1px solid currentColor;border-radius:6px;font-size:12px;cursor:pointer;padding:3px 7px;min-height:36px}
.minute-evidence .benchmark{color:var(--violet)}
.minute-evidence .industry{color:var(--teal)}
.minute-evidence .overlay-series{color:var(--overlay)}
.minute-evidence .overlay-clear{color:var(--text-3)}
.minute-evidence button[aria-pressed=false]{color:var(--text-2);border-color:var(--line)}
.chart-panels{position:relative}.empty-volume{position:absolute;left:55px;top:74%;color:var(--text-3);font-size:12px;pointer-events:none}.chart-located{color:var(--accent);font-size:13px;overflow-wrap:anywhere}
.price-canvas{height:365px;touch-action:pan-y;width:100%;min-width:0}.chart-fill-picker,.quote-chart-footer{display:flex;align-items:center;gap:8px;color:var(--text-2);font-size:12px}.chart-fill-picker select{max-width:min(76%,380px);font:inherit}.quote-chart-footer{justify-content:space-between;font-variant-numeric:tabular-nums}.quote-chart-footer button,.chart-fill-picker button{border:0;background:transparent;color:var(--accent);cursor:pointer;padding:2px 7px}.quote-plot{min-width:0}@media(max-width:660px){.price-canvas{height:315px}}
</style>
