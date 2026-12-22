# 观脉 · Guanmai Workbench

一套可以运行在自己电脑上的 A 股研究工作台。把盘前候选、盘中行情、公告核验、模拟成交和盘后复盘放在一起，方便回答一个具体问题——在当时能看到的信息下，一条信号为什么触发、为什么没有成交，后来又发生了什么？

**Vue 3 · FastAPI · PostgreSQL · Python 3.12 · 本地部署**

[安装与数据源](docs/SETUP.md) · [策略、回测与影子账户](docs/RESEARCH.md) · [代码与测试](docs/DEVELOPMENT.md) · [数据与隐私](SECURITY.md)

> 本项目只做研究和纸面模拟，没有券商下单入口。公开包不附送行情订阅、历史数据、账户记录或密钥。网页没有内置登录保护，默认只在本机访问。

## 一天怎么用

| 时段 | 在工作台查看 | 需要核对的细节 |
| --- | --- | --- |
| 盘前 | 竞价复盘、观察名单、发行人公告 | 候选冻结时间、公告是否已收到、限价是否有依据 |
| 盘中 | 今日总览、行业热力、涨跌停池、主力资金 | 区分报价时间与采集时间，先看覆盖率和缺口 |
| 信号出现时 | 标的工作台、模拟账户、五档与分钟图 | 查看触发条件、被拒原因、可用仓位和交易成本 |
| 盘后 | 复盘报告、涨停日记、资金流向、历史回溯 | 按日期还原证据，区分实时观察与盘后补齐 |
| 策略调整前 | 策略研究、独立影子账本 | 比较相同信号下的成交差异、回撤、样本量和费用 |

### 新闻和行情分开配置

- **今日总览**展示最近 3 条财经快讯，**盘中情绪**展示最近 10 条。点「查看全部」可进入多渠道快讯列表。
- **实时要闻**提供自建 NAS 财经快讯和全网热榜。浏览器仅读工作台本地快照。采集失败时保留最近成功的数据，页面提示滞后。
- **历史复盘**保留按日期读取的东方财富日归档。最新快照不能用作旧交易日的判断依据。
- 柚子行情可以独立使用。实盘新闻不调用柚子要闻接口。NAS 不可用时也不会自动切换到柚子新闻。

## 五步启动

以下命令适用于已安装 Python 3.12、Node.js 22 或 24、npm、Git 和 PostgreSQL 16 工具的 Ubuntu 用户。使用普通用户运行。首次启动需要自己的量脉访问凭证。只验证代码时可以直接运行[离线测试](docs/DEVELOPMENT.md)。

**1. 克隆到用户目录**

~~~bash
cd "$HOME"
git clone https://github.com/billconan2017/guanmai-workbench.git
cd guanmai-workbench
~~~

**2. 安装依赖并构建页面**

~~~bash
python3 -m venv .venv
.venv/bin/python -m pip install -r backend/requirements.txt
npm --prefix frontend ci
npm --prefix frontend run build
~~~

**3. 创建本机配置**

~~~bash
install -d -m 700 "$HOME/.config/guanmai"
cfg="$HOME/.config/guanmai/runtime.env"
test -e "$cfg" || install -m 600 deploy/runtime.env.example "$cfg"
nano "$cfg"
~~~

在编辑器中填写 LIANGMAI_TOKEN，保存后关闭。已有配置不会被上述命令覆盖。其他数据源按需接入。

**4. 启动服务**

~~~bash
.venv/bin/python deploy/serve.py
~~~

启动器在用户目录初始化 PostgreSQL、执行 Alembic 迁移，然后启动 API 和前端。初次运行可能需要等待数据库就绪。

**5. 确认可用**

另开终端运行以下命令，然后访问 [本机工作台](http://127.0.0.1:8899/)。

~~~bash
curl -fsS http://127.0.0.1:8899/api/health
~~~

健康接口正常代表服务和数据库可用。实时行情仍需要有效订阅，自动采集与 NAS 快讯需要另外开启[用户级定时任务](docs/SETUP.md)。空库初次运行不会自动拥有过去交易日的行情和持仓。

## 数据如何流动

~~~mermaid
flowchart LR
    A[行情与交易日历] --> B[采集、时间戳与质量检查]
    B --> C[(本地 PostgreSQL 和行情归档)]
    C --> D[候选筛选与准入核验]
    D --> E[纸面交易账本]
    C --> F[复盘与回测]
    E --> F
    C --> G[独立影子研究]
    G --> H[(独立 SQLite)]
    I[自建财经与热点 API] --> J[服务端定时采集]
    J --> K[快讯与热榜快照]
    K --> L[Vue 工作台]
    C --> L
    F --> L
    J --> M[按日期归档的要闻]
    M --> D
~~~

行情、公告、模拟交易和快讯使用不同的时间口径。实时快讯服务于阅读。进入风控核验的日归档需要对应日期与可追溯的收件时间。影子试验使用独立账本，不会自动更改模拟主账户。

## 从哪里开始读代码

| 路径 | 适合查找 |
| --- | --- |
| [frontend/src/workbench](frontend/src/workbench) | 页面、图表、实盘与复盘导航、数据刷新 |
| [backend/app](backend/app) | API、模拟交易、行情处理、任务和缓存 |
| [backend/alembic](backend/alembic) | PostgreSQL 结构和版本迁移 |
| [scripts/nas_news.py](scripts/nas_news.py) | 财经与热点采集、去重、时间校验、失败退避 |
| [research/shadow](research/shadow) | 暂停后的恢复条件、板块和资金量能、独立账本对照 |
| [deploy](deploy) | 启动器、配置示例、可选 systemd 模板 |
| [backend/tests](backend/tests) | 行情质量、时间边界、账户一致性等自动测试 |

## 研究时特别注意

不同板块成分、供应商的主力资金定义、分钟线标签和复权方式会影响结果。请同时报告触发次数、未成交原因、持仓时间、费用、回撤和样本外结果。单段高收益或几笔成功交易不足以支持策略切换。历史模拟不能保证未来表现。

数据与接口的使用范围以各提供方授予的权限为准。请自行准备合法可用的数据，只提交不含个人信息的最小测试样本。
