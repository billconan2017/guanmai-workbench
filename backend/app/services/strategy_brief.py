"""Summarize frozen research and execution boundaries without promoting a strategy."""
import json
from pathlib import Path


def build(path=None):
    path=path or Path(__file__).resolve().parents[3]/'data/research/short_monthly_v5.json'
    result={'version':'strategy-brief-v1','mode':'research','automatic_activation':False,'research':None,
      'stages':[
       {'name':'盘后定方向','time':'收盘后','check':'市场情绪与活跃度 → 板块涨停延续 → 梯队与龙虎榜 → 当日复盘观点','stop':'缺行情或板块证据时等待；观点提及不能代替实际资金数据。','page':'review'},
       {'name':'次晨竞价','time':'09:26—09:30','check':'在前晚冻结观察池内检查竞价、成交金额及数据时间，不临时按热榜补位。','stop':'竞价缺失标为待核验，弱势与数据缺失分别记录。','page':'research'},
       {'name':'开盘承接','time':'首5分钟后，10点前','check':'先核验实时市场与板块，再核验个股承接与参考入场价；过时行情不补记入场。','stop':'无当时有效证据不记录模拟买入；参考成交价不代表实际成交。','page':'overview'},
       {'name':'持仓复盘','time':'每日盘后，T+1起','check':'每日跟踪主线延续和风险变化；研究对照1/2/3/5日退出，不事后选择最高价。','stop':'当前两日退出仅为研究候选；未改变实时退出规则，受阻退出保留未决仓位。','page':'replay'}],
      'evidence':[{'name':'行情、情绪、板块与龙虎榜','role':'现有量化证据，逐日检查日期、字段和覆盖'}, {'name':'淘股吧复盘','role':'公开正文关键词与版本时点可查；未做图片OCR，不作为直接加分'}, {'name':'基金持仓、国内外事件','role':'尚未完成独立来源联动；须区分报告期、披露日及发生时间，不能按实时资金处理'}],
      'research_rules':['使用历史涨停候选；前晚涨停家数相对前日≥80%，题材涨停≥3只且未收缩。','开盘跳空−2%至4%；首5分钟收阳、涨幅0.2%至2.5%，收盘位于区间上半部。','参考买价偏离首5分钟收盘不超过±1%；历史按承接和追价幅度排序，每日最多3只、同题材2只，同股冷却5交易日。','组合模型10万元、最多5个持仓、每只不超过2万元或净值20%；含费用、滑点与整手约束。'],
      'limitations':['上述数值是历史研究条件，并非当前线上主策略规则；原实时规则在下方单独展示。','数据已多轮研究，不能称作新的独立样本外。月度亏损不能事后全部归因为市场不活跃。','下一步验证假设：用当时可知的成交活跃度、板块延续和事件证据判定减少出手；先冻结规则再前瞻观察，不因回测亏损回头删交易。']}
    if not path.exists():return result
    raw=json.loads(path.read_text());chosen=raw.get('training_selection')
    row=next((r for r in raw.get('rows',[]) if r['key']==chosen),None)
    if not row:return result
    a=row['normal'];ms=row['months'];loss_streak=best=0
    for m in ms:
        loss_streak=loss_streak+1 if m['return_pct']<0 else 0;best=max(best,loss_streak)
    result['research']={'key':chosen,'name':row['label'],'hold':row['hold'],'generated_at':raw['generated_at'],'period':f"{ms[0]['month']} — {ms[-1]['month']}" if ms else None,'closed':a['closed'],'return_pct':a['return_pct'],'drawdown_pct':a['max_drawdown_pct'],'win_rate':a['win_rate'],'positive_months':row['positive_months'],'months':len(ms),'stress_return_pct':row['stress']['return_pct'],'complete':a['complete'] and row['stress']['complete'],'max_losing_months':best,'recent_months':ms[-3:]}
    return result
