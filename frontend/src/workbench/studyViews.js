import {computed, onScopeDispose, ref, shallowRef, watch} from 'vue'
import axios from 'axios'
import {useWorkbenchContext} from './workbenchContext.js'

export const diaryPages = {cycle:'情绪周期',ladder:'涨停梯队',hotspots:'热点演化',leaders:'龙头追踪',validation:'历史验证'}
const panels = {
  diary: Object.keys(diaryPages),
  mood: ['summary','breadth','up','broken','strong'],
  sector: ['evolution'],
  execution: ['holdings','shadow','trades','decisions','process','ledger','attribution'],
  strategy: ['basis','lab','execution','morning','coverage'],
}

export function validPanel(page, raw) {
  if(page==='diary' && (!raw || raw==='diary'))return 'cycle'
  return Object.hasOwn(panels,page) && panels[page].includes(raw) ? raw : ''
}

// The workbench owns history and the selected day. A study never mutates either
// just because the user selected another security or an earlier chart point.
export function usePanel(fallback) {
  const {studyPanel, setStudyPanel} = useWorkbenchContext()
  const local = ref(fallback)
  return computed({
    get: () => studyPanel ? studyPanel.value || fallback : local.value,
    set: v => setStudyPanel ? setStudyPanel(v) : local.value = v,
  })
}

export function useStudyReport(path, parameters, get=axios.get) {
  const report=shallowRef(null), busy=ref(false), error=ref('')
  let request
  async function reload() {
    const params=parameters()
    request?.abort()
    if(!params){request=null; busy.value=false; error.value=''; return}
    const current=request=new AbortController()
    busy.value=true
    error.value=''
    try {
      const {data}=await get('/api/workbench/'+path,{params,signal:current.signal,timeout:14000})
      if(current.signal.aborted)return
      if(!data || data.day!==params.day) throw new Error('date')
      report.value=data
    } catch(e) {
      if(current.signal.aborted)return
      error.value=e?.message==='date' ? '返回日期不一致，已停止展示' :
        (typeof e?.response?.data?.detail==='string'?e.response.data.detail:'本地记录暂时不可读')
      report.value=null
    } finally {
      if(request===current)busy.value=false
    }
  }
  watch(parameters,()=>{report.value=null;reload()}, {immediate:true,flush:'pre'})
  onScopeDispose(()=>request?.abort())
  return {report,busy,error,reload}
}

const decimal=new Intl.NumberFormat('zh-CN',{minimumFractionDigits:2,maximumFractionDigits:2})
export const money=v=>Number.isFinite(v)?decimal.format(v):'待核'
export const signed=(v,suffix='')=>Number.isFinite(v)?(v>0?'+':'')+money(v)+suffix:'待核'
export const tone=v=>!Number.isFinite(v)?'study-muted':v>0?'study-up':v<0?'study-down':''
export const shortDay=v=>v?.slice(5,10) || '待核'
export const stamp=v=>v?shortDay(v)+' '+v.slice(11,16):'待核'
export function amount(v,signedValue=false) {
  if (!Number.isFinite(v))return '待核'
  const [scale,unit]=Math.abs(v)>=1e8?[1e8,'亿']:Math.abs(v)>=1e4?[1e4,'万']:[1,'元']
  return (signedValue?signed(v/scale):money(v/scale))+unit
}

export function rankTone(rank) {
  if(!Number.isInteger(rank)||rank<=0)return 'rank-absent'
  return rank===1?'rank-first':rank<=3?'rank-leading':rank<=5?'rank-high':rank<=10?'rank-top':'rank-rest'
}

// Use finite amounts only. Zero is a recorded value, null is unknown.
export function maxAbs(rows,key) {
  return rows.reduce((max,r)=>Number.isFinite(r[key])?Math.max(max,Math.abs(r[key])):max,0)
}
export const relativeWidth=(value,base)=>Number.isFinite(value)&&base>0?Math.min(100,Math.abs(value)/base*100)+'%':'0%'

// 48 scheduled five-minute closes. A missing close breaks the trace.
export function indexPath(points) {
  const scale=Math.max(.1,...Object.values(points).filter(Number.isFinite).map(Math.abs))
  let path='',pen='M'
  for(let i=0;i<48;i++){
    const minute=(i<24?570:780)+(i%24+1)*5
    const hm=[Math.floor(minute/60),minute%60].map(n=>String(n).padStart(2,'0')).join(':')
    if(!Number.isFinite(points[hm])){pen='M';continue}
    path+=pen+(i*2+1)+' '+(17-15*points[hm]/scale).toFixed(1)
    pen='L'
  }
  return path
}

// 241 session minutes (09:30–11:30, 13:01–15:00). Missing minutes break the
// trace: an interpolated segment would pretend the feed never paused.
export const SESSION_MINUTES=(()=>{
  const list=[]
  for(let m=570;m<=690;m++)list.push(m)
  for(let m=781;m<=900;m++)list.push(m)
  return list.map(m=>[Math.floor(m/60),m%60].map(n=>String(n).padStart(2,'0')).join(':'))
})()
export function indexMinutePath(points) {
  const values=SESSION_MINUTES.map(hm=>points[hm]).filter(Number.isFinite)
  if(!values.length)return ''
  const scale=Math.max(.1,...values.map(Math.abs))
  let path='',pen='M'
  SESSION_MINUTES.forEach((hm,i)=>{
    const v=points[hm]
    if(!Number.isFinite(v)){pen='M';return}
    path+=pen+(i*(96/240)).toFixed(2)+' '+(17-15*v/scale).toFixed(1)
    pen='L'
  })
  return path
}

// Full-session index chart on the same 241-minute axis, zero line centred.
// Missing minutes break the pen exactly like the tile: no interpolation.
export function indexSessionPath(points, width=960, height=220, pad=10) {
  const values=SESSION_MINUTES.map(hm=>points[hm]).filter(Number.isFinite)
  if(!values.length)return ''
  const scale=Math.max(.1,...values.map(Math.abs))
  let path='',pen='M'
  SESSION_MINUTES.forEach((hm,i)=>{
    const v=points[hm]
    if(!Number.isFinite(v)){pen='M';return}
    path+=pen+(i*(width/240)).toFixed(2)+' '+(height/2-(height/2-pad)*v/scale).toFixed(2)
    pen='L'
  })
  return path
}
