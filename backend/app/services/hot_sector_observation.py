"""Research-only close-time observation decision, executable no earlier than next session."""
import math
VERSION='hot-sector-observation-v1'

def decide(*,entry,close,peak_close,sector_count,peak_sector_count,market_count,initial_market_count,core_strong,held):
    # Individual risk takes precedence; market strength cannot cancel an exit condition.
    if close<=entry*.95:return {'state':'stock_risk','reason':'个股收盘较参考买价回撤至少5%'}
    if close<=peak_close*.94:return {'state':'stock_risk','reason':'个股收盘较持仓最高收盘回撤至少6%'}
    if held>=4:return {'state':'time_limit','reason':'达到最长5交易日参考退出安排'}
    if any(v is None for v in (sector_count,peak_sector_count,market_count,initial_market_count,core_strong)) or initial_market_count<=0:
        return {'state':'unknown','reason':'热点、市场或事先确定的核心股证据不足'}
    if market_count<initial_market_count*.6:return {'state':'market_cooling','reason':'市场涨停家数低于信号日60%'}
    if sector_count<max(2,math.ceil(peak_sector_count*.5)):
        return {'state':'sector_cooling','reason':'板块涨停不足2只或不足观察期峰值一半'}
    if not core_strong:return {'state':'core_weak','reason':'信号日确定的核心股全部收弱'}
    return {'state':'observe','reason':'板块热度仍在且核心股有承接，延长观察；不等于追加买入'}
