export function cadenceText(cadence) {
  const result=cadence?.granularity
  if (!result?.confirmed || !Number.isFinite(result.seconds)) return '更新粒度待核'
  return '实测约 '+result.seconds+' 秒更新'
}
