"""Research relevance and availability are independent, explicit dimensions."""
CORE={
 'basic_stock_list':'确认A股范围与名称', 'basic_trade_calendar':'交易日与T+1顺延',
 'market_snapshot_all':'全市场价格、量比与成交额筛选', 'market_quote_multi':'重点标的盘中报价',
 'market_quote':'单股报价核验','market_five':'盘口与可成交性参考',
 'kline_vip_history':'个股一分钟走势、五日分时和分时均价','kline_history':'分钟K、小时K、日线和长周期走势','market_bj_kline':'北交所分时与历史K线','kline_stop_price_history':'涨跌停价与成交约束',
 'stockpool_limit_up':'热点行业与连板梯队','stockpool_limit_down':'极端风险与亏钱效应',
 'stockpool_broken_board':'炸板分歧与封板占比','stockpool_strong':'强势标的候选范围',
 'auction_morning_grab_amount':'竞价抢筹候选','auction_morning_grab_turnover':'竞价实际成交活跃度',
 'auction_morning_sector_pro':'竞价热点方向','auction_morning_sector_members_pro':'热点与个股联动',
 'lhb_daily':'盘后资金关注与次日备选','sector_of_stock':'个股所属行业概念',
 'sector_members':'板块成分与联动','flow_stock_history':'资金方向旁证，先核验口径',
 'basic_st_list':'ST风险过滤','risk_serious_alert':'严重异动风险检查',
 'market_limit_perf':'个股涨跌停结构：涨停/跌停时间、炸板次数、封成比、几板','auction_limit_perf':'个股每日开盘/收盘集合竞价成交量与竞昨比',
 'lhb_trader_names':'龙虎榜游资名称与操盘风格（席位风格映射）','trade_daily_tips':'当日停牌、退市风险与交易异动提示',
}
# 证监会/概念口径只作交叉核验，不替换同花顺主目录；基础目录每日16:20更新。
CROSS={
 'sector_csrc_industry':'证监会行业行情，与同花顺主目录交叉核验方向与领涨股，不替换主目录',
 'sector_concept_list':'概念板块行情与领涨股旁证，概念口径以同花顺主目录为准',
 'sector_index_list':'概念指数代码目录（每日16:20更新），供板块指数查询传参',
 'sector_primary_list':'全量板块名称目录（申万一/二/三级、概念、地域、GICS及港股名称，实测8640条，每日16:20更新），供后续接口传参',
}
BACKUP={
 'sector_plate_code':'旧板块目录；常用行业概念优先sector_catalog，不混用两套代码',
 'sector_member_list':'旧板块成分入口；常用查询优先sector_members，需使用对应目录代码',
 'indicator_ma_legacy':'与标准MA接口重复，优先indicator_ma',
 'basic_hs_list':'沪深子集，主列表用basic_stock_list覆盖沪深京',
 'basic_bj_stock_list':'北证子集，主列表已覆盖；单独核验时使用',
 'basic_kc_stock_list':'科创板子集，主列表已覆盖；单独核验时使用',
 'market_quote_all':'全市场报价备用源，与snapshot交叉核验时间及覆盖',
 'market_quote_pro':'专业单股报价备用源',
 'auction_morning_sector':'普通板块竞价，增强接口可用时作为对照',
 'auction_morning_sector_members':'普通竞价成分，增强接口可用时作为对照',
 'kline_latest':'仅最新少量K线，不能代替完整历史',
}

def purpose(api,meta):
    category=meta['category']
    if api in CORE:return {'tier':'短线核心','purpose':CORE[api],'policy':'优先核验；具体自动采集以业务采集表为准'}
    if api in CROSS:return {'tier':'交叉核验','purpose':CROSS[api],'policy':'收盘复盘自动采集；不与同花顺主目录叠加当独立信号'}
    if api in BACKUP:return {'tier':'备用重复','purpose':BACKUP[api],'policy':'按需对照，不重复计分'}
    if api.startswith(('fund_','bond_','market_hk_','market_fund_')) or api in {'basic_hk_stock_list','basic_fund_list','basic_etf_list'} or api.startswith(('northbound_hk_','northbound_south_')):
        return {'tier':'非A股常用','purpose':'基金、港股或可转债专项研究','policy':'默认折叠，不进入A股候选与自动采集'}
    if api.startswith('factors_'):
        return {'tier':'个股研究','purpose':'盘后因子比较；需核验源日期、字段、口径与版本','policy':'按需查询，不直接替代早盘量价确认或参与历史入场'}
    if api.startswith(('corp_','finance_','holding_','rank_')):
        return {'tier':'个股研究','purpose':'基本面、财务和机构背景，不是超短入场信号','policy':'低频按需；先检查报告期及披露时间'}
    if api.startswith(('lhb_','stockpool_','sector_','flow_','anomaly_','auction_','risk_','announcement_','trade_','northbound_')):
        return {'tier':'复盘补充','purpose':meta['name']+'，用作方向、资金或风险旁证','policy':'按对应时段核验；同源指标不叠加当独立信号'}
    return {'tier':'个股研究','purpose':meta['name']+'，按图表或研究需求使用','policy':'按需查询，避免全市场高频重复拉取'}

def availability(audit):
    if audit.get('additional_check',{}).get('http_status')==502:return '样本有返回，但补充检查再次502；暂不稳定'
    status=audit.get('status')
    if audit.get('verified_zero') and audit.get('details_verified'):
        return audit['sample_date']+' 已发布：竞价一字板 0 只'
    if status=='local' and audit.get('rows_or_keys',0)>0:return f"本地已核验来源，留存 {audit['rows_or_keys']} 条"
    if status=='historical':
        day=audit['sample_date']
        if audit.get('origin')=='audit_measurement':return day+' 的参数曾实测有数据，已留存核验摘要'
        return day+' 的历史样本核验有数据'
    if status=='error':return '调用异常，待复测；不等于无用途'
    if status=='empty':return '样本为空，需换日期或标的核验'
    if status=='ready':return '样本有返回，字段和时效仍需核验'
    return '尚未实测，暂不作为可靠证据'
