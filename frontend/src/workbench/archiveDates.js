const isoDay=/^\d{4}-\d{2}-\d{2}$/

export function partitionDates(index,api,selectedDay) {
  const dates=new Set((index?.panels?.[api]||[]).filter(d=>isoDay.test(d)))
  dates.delete(selectedDay)
  return [...dates].sort().reverse()
}

export function retryClock(job,zone='Asia/Shanghai') {
  const epoch=Number(job?.next_at)
  if(!Number.isFinite(epoch)||epoch<=0||!['retrying','queued'].includes(job?.state))return ''
  return new Intl.DateTimeFormat('en-GB',{timeZone:zone,hour:'2-digit',minute:'2-digit',hourCycle:'h23'}).format(new Date(epoch*1000))
}


// On-demand jobs report a relative delay, while the closing queue reports an epoch.
export function retryNote(feed,receivedAt){
  const jobs=[feed.backfill,feed.archive_job].filter(Boolean)
  const scheduled=jobs.filter(j=>['queued','retrying'].includes(j.state))
    .map(j=>j.next_at || (j.retry_after>0 && receivedAt ? receivedAt/1000+j.retry_after : 0))
    .filter(t=>Number.isFinite(t)&&t>0)
  if(scheduled.length)return '后台重试于 '+retryClock({state:'retrying',next_at:Math.min(...scheduled)})
  if(jobs.some(j=>j.state==='running'))return '后台正在补齐'
  if(jobs.some(j=>['queued','retrying'].includes(j.state)))return '后台已排队'
  if(feed.reason?.includes('15:35'))return ''
  return '后台未安排重试'
}
