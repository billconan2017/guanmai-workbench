# 开发与验证

## 只验证源码

要求 Python 3.12、Node.js 22 或 24、npm、PostgreSQL 16 服务端工具。项目目录中的示例不含密钥。以下测试不依赖个人账户、已有行情仓库或付费订阅。使用普通用户运行，以便在临时目录中初始化数据库。

~~~bash
python3 -m venv .venv
.venv/bin/python -m pip install -r backend/requirements-dev.txt
npm --prefix frontend ci
.venv/bin/python scripts/check_isolated_pipeline.py
PYTHONPATH=.:backend .venv/bin/python -m pytest -q research/shadow
node --test frontend/src/workbench/*.test.mjs frontend/tools/*.test.mjs
npm --prefix frontend run build
~~~

- [隔离测试入口](../scripts/check_isolated_pipeline.py) 创建临时 PostgreSQL 和专用 Unix socket，迁移到最新版本并运行后端测试，退出时停止临时实例。请使用该入口开启数据库测试。不要将测试开关指向已在使用的数据库。
- 影子测试覆盖因子缺失、确认时点、持仓约束、试仓、对照账本等，样例为合成数据。
- 浏览器开发可另开终端运行 npm --prefix frontend run dev。开发服务器默认将 API 代理给本机 8899，请将它接到专用开发实例。
- 部分 tools 下的独立分析程序还需要 Playwright、Pillow、pandas、matplotlib 或外部模型环境。基础工作台不需要安装这些模型。运行前检查脚本读写路径和数据依赖。

## 模块边界

| 模块 | 主要职责 |
| --- | --- |
| [app/main.py](../backend/app/main.py) | 启动检查、生命周期、路由和静态资产 |
| [chart_feed](../backend/app/chart_feed) | 分钟数据、K 线、采集调度和本地档案 |
| [services](../backend/app/services) | 交易日历、证据、筛选、模拟、复盘和策略研究 |
| [app/shadow](../backend/app/shadow) | 工作台自带影子观察，与额外的恢复实验分开 |
| [NewsPage.vue](../frontend/src/workbench/NewsPage.vue) | 实盘和复盘的资讯标签与路由 |
| [NasFeed.vue](../frontend/src/workbench/NasFeed.vue) | 财经快讯和热榜、暂停刷新、失效提示 |
| [YouziNewsPage.vue](../frontend/src/workbench/YouziNewsPage.vue) | 按日期读取要闻归档，仅在复盘日归档标签使用 |
| [research/shadow](../research/shadow) | 额外的恢复试验、只读对照和合成测试 |

## 修改后的最小验收

1. 在隔离目录和临时数据库测试。保留运行环境与数据版本说明。
2. 检查今日总览、盘中情绪、实时要闻和历史日期。直接打开旧的 ?page=wire&feed=daily，应回到财经快讯。检查浏览器网络请求中没有实盘柚子新闻调用。
3. 模拟 NAS 中断和恢复。核对上次可用快照、滞后提示、刷新开关和重试。
4. 涉及账本时，保留交易前后快照，核实订单唯一性、资金链、持仓、费用与准入条件。先等盘后评估完成，再开始跨表快照比对，避免把正常的评估更新误判成发布写入。
5. 发布前从空目录检查打包清单、Git 历史和构建结果。部署端的本地数据库、回测输出、凭证和日志不应出现在发布包中。

## 仓库范围

发布包包括核心工作台、采集模板、新闻客户端、迁移、研究代码和测试。自建 NAS 服务端、第三方模型权重、行情订阅及历史数据需要另行准备。仓库中的定时器是示例，不会因为下载代码而自动启用。
