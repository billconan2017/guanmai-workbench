// Concise visible labels; full evidence remains available alongside the label.
export function shortReason(value='') {
 const mappings = [
  ['当前5分钟未转强或拉升过急','待转强 · 继续观察'],
  ['等待新鲜的完整5分钟线','分时待更新'],
  ['等待早盘转强形态','等待形态触发'],
  ['当前价偏离确认K线超过1%','价格偏离买点'],
  ['09:35收盘未站上首根开盘价','首5分钟走弱'],
  ['竞价排行未覆盖','竞价未覆盖'],['竞价评分低于60','评分不足60'],
  ['竞价涨幅不在','竞价涨幅不符'],['竞价通过，等待开盘承接','进入开盘确认'],
  ['全市场快照获取失败','市场行情异常 · 暂停新增'],['全市场新鲜行情不足','市场行情不足 · 暂停新增'],
  ['当前价偏离首5分钟收盘超过1%','价格偏离买点'],['首5分钟确认窗口已错过','错过承接确认'],
  ['首5分钟线','首5分钟线待确认'],['当日涨跌停价待核验','涨跌停价待核验'],
  ['这条为研究对照信号','研究对照 · 不参与买入'],['账户启动前信号不补记买入','账户启用前信号'],
  ['入场窗口已结束，未记录买入','入场窗口已结束'],
 ];
 return mappings.find(([prefix])=>value.startsWith(prefix))?.[1] || value;
}


// Numeric percentages in the API are already in percentage points.
export function pctPoint(value) {
  return Number.isFinite(value) ? value.toFixed(1) + '%' : '—'
}
