# 安装、数据源与日常运行

## 1. 准备环境

在 Ubuntu 上用普通账号操作。需要 Python 3.12 和 venv、Node.js 与 npm、Git、curl、PostgreSQL 16 的 initdb 和 pg_ctl。开发测试也需要 PostgreSQL 服务端工具。Node.js 24 和 PostgreSQL 16 是本次验证使用的环境。

~~~bash
python3 --version
node --version
npm --version
/usr/lib/postgresql/16/bin/pg_ctl --version
~~~

按[首页](../README.md)安装。若系统的 PostgreSQL 位于其他路径，在本机 runtime.env 中设置 PG_BIN。默认配置不依赖另一个正在运行的系统数据库。使用已有数据时，请先离线备份并验证恢复方式，避免让两个进程同时使用同一个数据目录。

## 2. 配置文件和数据位置

| 本机位置 | 目的 |
| --- | --- |
| ~/.config/guanmai/runtime.env | [主配置模板](../deploy/runtime.env.example)，含量脉凭证、可选行情服务、端口 |
| ~/.config/guanmai/nas-news.env | [资讯服务配置模板](../deploy/nas-news.env.example)，含两个 HTTPS 地址和两个独立密钥 |
| ~/.config/guanmai/fuyao.env | 可选同花顺参考数据，通过 HITHINK_FINANCE_API_KEY 提供凭证 |
| ~/.local/share/guanmai/postgres | 默认的本地 PostgreSQL 集群和专用 socket |
| ~/.local/share/guanmai/warehouse | 本地行情、日线、分类、分钟与衍生档案 |
| ~/.local/share/guanmai/research | 影子研究账本和独立统计 |
| frontend/dist/assets | 前端构建产物和新闻采集器生成的快照，整个 dist 目录不提交 |
| data/research | 可选离线报告和衍生文件，不提交 |

主配置由 deploy/serve.py 加载。修改配置后重启对应进程。独立命令和 systemd 任务各自读取配置，运行前应核对配置文件和环境变量是否与目的数据库相符。

| 设置 | 作用 |
| --- | --- |
| LIANGMAI_TOKEN | 启动器要求设置，用于量脉数据服务 |
| YOUZI_BASE、YOUZI_KEY | 可选柚子行情网关和密钥，请使用自己获授权的可信地址，模板中的空值不提供行情 |
| GUANMAI_HOST、GUANMAI_PORT | 默认监听 127.0.0.1，网页端口 8899 |
| GUANMAI_STATE、PG_PORT | 默认用户级数据库目录和 socket 端口 55440 |
| GUANMAI_MINUTE_SOURCE | 示例采用 snapshot，切换前先核实本地分钟行情覆盖 |
| GUANMAI_DAILY_CSV_ROOT、GUANMAI_LISTING_CSV、GUANMAI_LIMIT_ROOT | 可选历史日线、上市日期、涨跌停价数据位置 |
| GUANMAI_INDUSTRY_DB | 构建时可读取本机行业库。缺少时页面提示无可用索引 |
| LEGACY_MARKET_DB、LEGACY_HISTORY_ARCHIVES | 可选旧 SQLite 只读参考。多个历史库用竖线分隔，不混拼复权序列 |

部分离线研究脚本按 /srv/guanmai/market 下的约定目录读取用户自备数据。它们不是首页启动所必需的。新用户可先完成基础安装，再按目标研究补数据。

## 3. 用 systemd 按需运行

下文假设项目位于 ~/guanmai-workbench。模板里的 %h 是当前用户主目录。改过安装目录、端口或数据库位置时，先统一修改对应模板。请从前台启动和 systemd 两种方式中选一种，避免同端口重复启动。以下命令从项目根目录运行。

~~~bash
unitdir="$HOME/.config/systemd/user"
install -d -m 700 "$unitdir"
install -m 600 deploy/guanmai-workbench.service deploy/guanmai-collect.service deploy/guanmai-collect.timer "$unitdir/"
systemctl --user daemon-reload
systemctl --user enable --now guanmai-workbench.service
curl -fsS http://127.0.0.1:8899/api/health
~~~

等待健康检查通过，并确认凭证、调用频率和费用预算后再启用采集。采集定时器每 15 秒触发一次调度检查，各数据源有自己的交易时段和调用间隔。启用后可能写入本地模拟账户和采集记录。

~~~bash
systemctl --user enable --now guanmai-collect.timer
systemctl --user list-timers guanmai-collect.timer
journalctl --user -u guanmai-workbench.service -n 40 --no-pager
~~~

其他 service 和 timer 为按需选用的工具模板。请逐个审阅，尤其是补历史、批量请求、修复、模型实验和迁移类任务。不要整目录启动。关闭工作台页面不会停掉后台任务。

## 4. 接入自建财经快讯和热榜

工作台通过 HTTPS 接口读取新闻。可以在运行 Docker 的主机上部署 [Sunrain News](https://github.com/billconan2017/sunrain-news)，也可以接入提供下列接口的兼容服务。地址使用 HTTPS 源站，带上实际端口，不带路径、查询参数、账号或口令。采集器通过 X-API-Key 请求头分别使用 FINANCE_TOKEN、HOT_TOKEN。

| 地址变量 | 请求 | 内容 |
| --- | --- | --- |
| FINANCE_BASE | GET /v1/finance?sort=published&limit=120 | 多渠道财经快讯，过滤无效链接、未来时间和重复标题 |
| FINANCE_BASE | GET /api_ywjh_news_dc/?date=YYYY-MM-DD | 东方财富自然日归档，保留内容标识和收件时间 |
| HOT_BASE | GET /v1/boards?limit=8 | 全网热榜，每榜请求最多 8 条 |

返回体的最小样例在 [采集器测试用例](../backend/tests/test_nas_news.py)。旧日归档的兼容目录名可能含 youzi，请同时检查 provider 和 src_chain。实时快讯只读本地新闻快照，日归档和公告核验按各自规则处理。

~~~bash
cfg="$HOME/.config/guanmai/nas-news.env"
test -e "$cfg" || install -m 600 deploy/nas-news.env.example "$cfg"
nano "$cfg"
unitdir="$HOME/.config/systemd/user"
install -d -m 700 "$unitdir"
install -m 600 deploy/guanmai-nas-news.service deploy/guanmai-nas-news.timer "$unitdir/"
systemctl --user daemon-reload
systemctl --user start guanmai-nas-news.service
journalctl --user -u guanmai-nas-news.service -n 15 --no-pager
systemctl --user enable --now guanmai-nas-news.timer
~~~

正常时每分钟采集一次。实盘页面每 15 秒检查本地快照，关闭自动刷新会暂停页面轮询。429 响应会对相应密钥至少退避 120 秒。采集器关闭重定向并保留上次成功的快照。部署在不同机器时需要检查证书、路由和端口，不能将密钥放进浏览器或 URL。

## 5. 常见问题

| 看到的现象 | 排查顺序 |
| --- | --- |
| 首页提示 Build frontend | 先构建前端，再启动后端，让静态资源目录正确挂载 |
| 报错找不到 initdb | 确认服务端工具路径和 PG_BIN，使用非 root 用户 |
| 行情为空 | 检查交易日历、订阅和最新收件时间，再检查采集定时器 |
| 新闻提示读取失败 | 核对本机密钥、域名、端口与采集日志，检查 dist/assets 下的快照 |
| 有信号却没成交 | 查看确认时点、公告风险、涨跌停价、新鲜度、资金和最小成交单位 |
| 回测和实盘差异大 | 对齐交易日、分钟时间标签、收到时刻、行业成分与费用假设 |
