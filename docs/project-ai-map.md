# AliECS AI 项目地图（代码位置版）

> 功能名 → 代码位置 → 输入/输出 → 验证方式。只读本次任务对应服务节；开发及测试约束见 [development](development.md)，设备职责与运行位置只查 [fleet](fleet.md)。独立克隆从 [AGENTS](../AGENTS.md) 进入即可；工作区人类功能地图是可选的跨仓导航。历史片段见 [治理归档](migrations/2026-09-13-guidance-history.md)。

## services/backend-api

FastAPI 总后端。`app/main.py` 只做装配，业务在 `app/core.py` + `app/routers/`（拆域见 `docs/backend-api-domains.md`）：
<!-- nav-check: services/backend-api/app/main.py -->
<!-- nav-check-python: services/backend-api/app/main.py:app -->

| router | 功能 |
|---|---|
| `recipes.py` | formula 配方查询、按子件反查、成本核算、团队共享手动价格 `/v1/recipes/manual-prices`（坑见 `docs/runbooks/formula.md`） |
| `formula_colors.py` | 标准型号色彩空间只读数据（企微「标准型号0117」+ T+ 当前有效 BOM 父件名称） |
| `exports.py` | 对比表导出（真 xlsx，`compare_export.py`）以及 `/v1/inventory/current-stock` 现存量查询（对接最新 `current_stock_*.xlsx`，支持 raw/finished 范围、仓库过滤、模糊搜索） |
| `tplus_bom.py` | BOM builder（写回 T+ 经独立 write-worker） |
| `auth_admin.py` / `auth_oidc.py` | 本地登录 + SSO(Authelia OIDC) |
| `miniapp_accounts.py` | 微信小程序账号 |
| `webhooks/` | 集成 webhook 网关（chanjet、wecom、飞书） |
| `wecom_assistant.py` | 企微统一助手 |
| `system_config.py` | 同步调度等系统配置（DB 生效面） |
| `ops.py` | /v1/ops/*（T+ timeline、sync-config） |
| `app/routers/sync.py` | `/v1/sync/*` 统一同步中心，查询层为 `app/sync_read.py`，控制层为 `app/sync_control.py`；`app/document_locator.py` 统一资产下载、副本幂等登记与 docid 修复，响应不返回外部文档 ID |
| `versions.py` | 版本看板 |
| `backups.py` | 企微结构备份看板、镜像清理策略看板 |
| `clash_profile.py` | Clash 配置合成器：订阅源 CRUD、配置下载；渲染在 `app/clash_profile/render.py`，自建节点由 env 注入。mobile 嵌入启用源的最新快照，可选 `tailscale=true` 内置 Tailscale 与设备名映射；配置及错误行为见 [backend-api](../services/backend-api/README.md)。desktop 提供客户端分组和 listener；跨仓接线查 infra 代理文档。验证：`python -m pytest tests/test_clash_profile_render.py tests/test_clash_profile_router.py tests/test_admin_frontend.py` |
| `couple.py` | Couple 私密情侣空间：回忆、地图、纪念日、愿望清单，以及按用户 Immich API key 的个人库选片/家庭相册归档；AdventureLog 保持独立入口 |
| `market_snapshot.py` | V6 市场审阅：只读增量行情、交易事件、双账仓位、历史游标和人工标注；基础迁移 `0055`–`0057`；用户已读、观察投影、事件缺序投影和在线投影写放大修复分别见 `db/migrations/0058_market_review_alert_reads.sql`、`0059_market_review_observations.sql`、`0060_market_review_event_gaps.sql`、`0062_market_review_projection_write_amplification.sql`。相关迁移的原子执行、备份与回读见 `docs/runbooks/deploy.md` 的 V6 迁移节 |

输入：Postgres、runtime env、T+ worker 只读输出（`/app/tplus-output`）。
验证：`python -m pytest tests`（CI 同一条）；相关单测 patch 目标=函数所在文件（已拆域）。
全量 runner 与跨服务 app 包隔离见 [测试与隔离](development.md#测试与隔离)。

### app/notify/

所有出站通知的唯一出口（飞书 / 企微群机器人 / 企微自建应用）。生产者只产
`Notification`（标题、段落、图及可选渠道载荷），鉴权、路由、重试和渠道投递由中枢处理。
<!-- nav-check-python: services/backend-api/app/notify/models.py:Notification -->

汇聚点是 `notify_outbox` 表而不是 HTTP：doc-sync-worker 是另一个镜像、构建上下文
互不可见，它只写库（`app/notify_client.py`），投递代码只在 backend-api 这一份。
坑与判据见 `docs/runbooks/notify.md`；飞书那套上传与卡片移植自 `deploy/openclaw-bridge`。
个人微信候选渠道的文本、PNG、来源权限、目标别名和回执见[接入手册](runbooks/notify.md#个人微信出站渠道)。
`app/routers/gold_spread_alerts.py` 是黄金价差的业务适配器：校验错单/复盘字段后构造统一
`Notification`，不直接发送飞书；复盘进度使用结构化 `fields` 展示分区分母、运行时间、
预计剩余时间和正式报告指标。重复 `dedup_key` 必须从既有 `notify_deliveries` 回读当前状态；
通用 `GET /v1/internal/notify/deliveries/{outbox_id}` 按来源隔离返回实际投递凭证。
一条路由都没命中的 outbox 行会被写一条墓碑投递记录（`channel='none'`、`status='dead'`），
否则它永远满足「有 outbox 无 deliveries」的孤儿判据、被 flush 无限重领养。
<!-- nav-check-python: services/backend-api/app/notify/models.py:display_title -->
标题图标只在 `Notification.display_title()` 一处决定，飞书卡片头 / 企微 markdown 首行 /
纯文本兜底三处共用；生产者自带图标时不再叠加级别图标。
决策按钮：`Notification.decision`（问题＋2–5 选项）由 `dispatch.deliver` 落库并追加链接按钮，
公网 `GET/POST /v1/notify/decisions/{id}` 确认页（GET 只读、POST 记录、可改选），生产者用
`/v1/internal/notify/decisions/by-key` 按来源查询；令牌每次发卡一个、只存 sha256。契约与排障见
`docs/runbooks/notify.md` 的“决策按钮”节，真实库回归 `tests/test_notify_decision_integration.py`。
微信和 Telegram 登录恢复使用 `decision_realtime.py` 与 `recovery_cards.py`。迁移 `0067_notify_recovery_card_receipts.sql` 为飞书卡片和同群带图送达保存回执。

## services/doc-sync-worker

企微智能表格 + 飞书多维表 → Postgres 的独立 worker。约束必读：`docs/constraints/doc-sync.md`。
输出表：`external_sources/fields/records`、`sync_runs`、`sync_requests`、`sync_jobs/runs/steps`。
统一同步作业双写入口：`app/storage/sync_job_platform.py`。
`app/pipelines/sync_alert_notifier.py` 是 P3 告警事实源：轮询 `sync_jobs` 与 `sync_job_runs`，以
`sync_job_alerts` 的 partial unique open claim 去重；行锁只保护投递和恢复，resolved 后由 partial unique 允许重开，步骤清理由独立 DELETE 按 30/90 天执行。
调度候选内核在 `app/pipelines/sync_scheduler.py`；`sync_jobs.schedule` 是候选配置面，legacy `integration_sync_config` 仍驱动 shadow 期的真实执行并作为回滚面。shadow 证据只合并到已有真实 `trigger='schedule'` run 的 `detail_json.shadow`，不创建伪 run。
文档定位档案在 `document_locator_registry/events/mirror_jobs/copy_requests`；导入为 `app/pipelines/document_locator_import.py`，源同步后对账为 `document_locator.py`，企微人工镜像为 `document_locator_mirror.py`，它在备份文档里维护三张表：「文档定位档案」（文档级）、「定位档案变更历史」、「同步表格清单」（表级身份，含子表 ID 与来源 ID，随全量同步整表刷新）；三张表都写完即回读校验，写不进就失败重试。真实 docid、分享标识、管理员与凭据引用只落生产私有库/企微镜像，不进公开仓。
`app/pipelines/tplus_parent_match.py` 负责 T+ 物料清单核对与产品标准目录维护：提取 BOM 资产数据对比企微标准型号，将父件总数、版本总数、启用/停用数及缺失默认 BOM 告警渲染为飞书 2x2 指标看板卡片推送到消息中枢；T+ 变动事件由 `run_backfill_if_bom_synced` 水位监听自动触发。
验证：`python -m unittest tests/test_tplus_parent_match.py`。
验证：`SYNC_ALERT_INTEGRATION_DATABASE_URL=<postgres-url> python -m unittest discover -s tests -p "test_sync_alert_notifier_integration.py" -v`。

## services/tplus-sync-worker

畅捷通 T+ 只读拉取（BOM/存货/价格/现存量）。排障：`docs/runbooks/tplus.md`。
- 模块入口：`src/tplus_datahub/modules/`（`bom/`、`inventory/`、`current_stock/` 等）；
- 现存量由 `modules/current_stock/sync_current_stock.py` 经官方报表引擎 `ST_CurrentStockRpt` 拉取，集成生产待发与销售订单锁定量，导出脚本 `export_current_stock.py` 自带空数据防清空保护；
- 独立现存量同步作业：`src/tplus_datahub/jobs/job_sync_current_stock.py`，全量作业 `job_sync_all.py`；
统一同步作业双写入口：`src/tplus_datahub/jobs/sync_job_platform.py`。
调度候选内核在 `src/tplus_datahub/jobs/sync_scheduler.py`，与 doc-sync 副本字节相同；候选配置、legacy 回滚和真实 scheduled run 上的 shadow 证据语义与上节一致。
在本服务目录用 `PYTHONPATH=src:. python -m unittest discover -s tests`（Linux；Windows 路径分隔符用分号）；根 CI 同时运行该子项目测试。

## services/public-web

公网首页（纯 nginx 静态）：功能卡片、登录、formula 入口、库存查询（`/inventory/raw-materials/` 与 `/inventory/finished-goods/`）、工具分区（灰分计算器）。
- `/inventory/raw-materials/` 与 `/inventory/finished-goods/`：原材料与成品库存查询，按 T+ 现存量报表动态展示存货、规格、单位、现存量、可用量及生产/销售锁定量，首列提供 `#` 序号及总数统计；成品/原材由服务端自动按仓库和特征分类。
`services/public-web/market/index.html` 与 `market/market.js` 是保留的 V6 旧市场人工审阅页；1 秒刷新循环带 `document.hidden` 守卫，后台标签页不再打市场接口；页面只读交易证据，读取 `/v1/market/latest|series|events|positions|annotations`，历史请求使用运行编号和复合游标，标注独立写入。验证：市场 API/认证测试、Chromium 浏览器 smoke、`node --check services/public-web/market/market.js`。
`market/realtime/index.html` + `realtime.js` 是轻量实时页，只读 `/v1/market/realtime` 的 5/10/15 分钟窗口（默认 5 分钟），按旧观察台的目标合约卡片并列展示秒内最高/最低、成交价、模型 I 价格带和有效挂单，同时保留对冲候选与数据时刻。窗口右端按请求时刻重算，**每轮是独立请求、不带游标**：`next_cursor` 恒为 null，带 `after` 会因窗口已变被本机归档源判 422、经后端统一翻成 `503 source_unavailable`。稳态轮询带服务端 `next_since` 与已消费 `revision`；来源修订变化时服务端回 `revision_reset=true`，页面清缓存并整窗重取。Gold 源 packet sequence 跳号会作为 `sequence_gap_alerts` 原样透传并显示在状态栏；补齐所有缺失 packet 后 Gold 返回 `sequence_gap_resolutions`，页面只在没有活动缺口时显示“已补齐”，整窗重取不等于源缺口已经修复。服务端按窗口做秒级降采样并只回图表/卡片用到的列，稳态每轮约 19KB，轮询节拍 500ms（与 Gold 快照的 0.5s 一致）。秒内最高/最低取 `quotes[].ohlc.high|low`，挂单取 `quotes[].orders[]`，对冲候选按 `hedge_ranking[].target_contract` 归到目标合约卡片（`contract` 是对冲腿）——`market-review.v1` 没有 `buy_order`/`sell_order`/顶层 `hedge_ranking` 字段。`market/today/index.html` 与 `market/history/index.html` 通过 `review-detail.js` 首屏只读事件索引，选择一笔后才读详情并画目标/对冲曲线。三页公用 `page-common.js` 处理 OIDC 浏览器绑定交接、token 过期和 403｜无权限。详情响应只含图表所需价格/I 价格带字段、最多 200 条生命周期和账本摘要；原始观测证据留在数据库。验收、生产版本 SHA-256、负载证据和剩余浏览器验收见 `docs/superpowers/plans/2026-09-10-market-three-page-acceptance.md`。
实时页消息流（2026-09-28 接线）：`realtime.js` 先调 `GET /v1/market/stream-token`（`app/routers/market_stream.py`，仅对仍有 `market.read` 的用户签发 60 秒 Centrifugo JWT，服务端订阅 `gold:market`，audience `gold-market-stream`、issuer `aliecs-market`，密钥 `GSM_CENTRIFUGO_TOKEN_SECRET` 与登录密钥分开，缺失回 503），经同源 `/connection/websocket` 连 WSL broker，订阅后再取 `GET /v1/market/bootstrap?window_minutes=5|10|15` 原子快照（`market_snapshot.py` 转发 Gold `/display/bootstrap`），`realtime-state.js` 按 `stream_epoch`+`source_sequence` 去重/判缺口，epoch 变化或缺口即重取快照；`realtime-stream.js` 是传输层，SDK 为 `vendor/centrifuge-5.7.4.js`。尚无首条观测时，空窗口只进入等待状态并停止 HTTP 窗口轮询，状态摘要继续更新；第一条发布到来才重新取快照，不能把无运行身份的空窗口误报为连续行情。消息流不可用时退回 `since` 增量 HTTP 轮询（2 秒），状态栏 `#stream-status` 显示当前模式。验证：`node --test tests/realtime-*.test.cjs`、`tests/test_market_stream_auth.py`、`tests/test_market_frontend.py`。
2026-09-20 认证验收工具：人工登录后使用仓外、权限 `0600` 的 Playwright storageState；`scripts/market_auth_acceptance.py --storage-state <仓外路径>` 只输出路径、权限、origin/cookie 数和 Authorization 键是否出现，不输出 cookie/token、不连接 CDP、不驱动登录。线上登录与真实八合约数据仍待人工会话。
`market/observation.js` 与 `observation.css` 提供观察时刻图层。提醒经 `/v1/market/alerts` 读取用户已读状态；首次事件响应的最高事件序号划定历史/新增边界，历史未读保留但不触发实时卡片标红。验证：`tests/test_market_review_browser.py` 的历史未读、新增成交和分页回归，以及 `tests/test_market_review_e2e.py` 的本地合成跨仓链路。
`services/public-web/sync/index.html` 对应 `/sync/` 管理员统一同步中心，按 T+ ERP、企微 A、企微 B、飞书与「系统任务」分类展示资产，统一提供下载、复制、docid 修复、调度、立即运行、时间线、步骤详情与告警。2026-08-20 起**按文档展示**（同步粒度本就是整簿），原「作业总览」区块已并入「同步资产」：表级作业按 `doc_source_id` 聚合到文档行，表级明细只在该文档有 failed/partial 或未解决告警时自动展开；不挂任何文档的作业进「系统任务」。判据见 `docs/constraints/doc-sync.md`。`/exports/` 相对 301 到 `/sync/?view=assets`，`/tplus-sync/` 相对 301 到 `/sync/?group=tplus`。
`formula/index.html` 是系统配方页（查询 → 版本对比 → 成本核算），纯前端渲染 + `compare-core.js`（对比矩阵/行序/列序/视图开关）
+ `cost-core.js`（利润口径）。「查询方式」可切**按配方**或**按子件反查**（两段式：候选罗列 → 勾选确认 → 反查）。
配方历史范围由 `0068_tplus_bom_history_lifecycle.sql` 整理既有修订，`0069_formula_history_rbac.sql` 注册历史读取权限。查询和导出入口见 [系统配方](runbooks/formula.md)。
坑与判据全在 `docs/runbooks/formula.md`，改这三个文件之前先读；接口契约见 `docs/recipe-query.md`。
⚠️ `compare-core.js` 是微信小程序共享模块的权威源，改完要在 weapp 仓跑 `sync-shared.mjs`。
`formula/colors/` 是标准型号色彩空间（three.js + camera-controls，数据走 `/v1/formula/colors`，
需登录且有 `formula.read`）；`mock-data.js` 是默认隐藏的参考示例，惰性加载。视图设置已从画布浮层移到顶部 `#settingsPanel`；色点标签由 `rebuildLabels()` / `syncLabels()` 的 DOM 层渲染，偏好存 `localStorage['aliecs_formula_colors_view_prefs']`。
已集成图片取色工作台（`#pickerModal`，支持拍照/上传、防手指遮挡放大镜、1:1 双拼大色块对比、4 种实物材料滤波算法与近邻三维查找联动，设计详见 [`docs/superpowers/specs/2026-09-23-formula-colors-image-picker-design.md`](superpowers/specs/2026-09-23-formula-colors-image-picker-design.md)）。
「刷新数据」按钮走 `POST /v1/formula/colors/refresh` 入队 `sync_requests` 后轮询 `meta.last_sync_at`（死线 180s）——
它**只重拉企微表**，页面上的父件名称/匹配状态来自 T+ 两张表，不在这条链路上。页内所有请求都经 `api(path, options)`，
第二个参数会展开进 `fetch` 的 init；漏掉它会把 POST 悄悄降级成 GET。
生产热更新可 `docker cp`；HTML 已加 no-cache 头。验证：`python -m unittest tests/test_formula_color_space_frontend.py` + 浏览器 smoke。

⚠️ `exports/` 与 `sync/` 引用共享资产 `common/admin.css` + `common/admin-auth.js`；旧 `tplus-sync/` 仅保留重定向兜底页
（后者导出 `window.AliECSAdmin`，页面内联脚本第一条语句就解构它）。**热更新必须成对拷贝**：
只 `docker cp` 一个 `index.html` 而不带 `common/`，会让内联脚本在第一行抛 `ReferenceError` 中止，
整页 onclick 全不绑定、登录闸门失效。镜像整体部署是原子的，只有 `docker cp` 这条路径有此风险。

## services/admin-ui

管理后台（`index.html` 内联脚本）。改后必须做前端可执行性验证（语法/作用域错误 + 核心入口点击触发网络请求）。

## services/coding-executor / services/mcp-coding-server

MCP 编程路线；OAuth 与执行器入口分别见 [mcp-coding-server](../services/mcp-coding-server/README.md) 和 [coding-executor](../services/coding-executor/README.md)。生产入口接线通过部署文档核对运行态。

## deploy/openclaw-bridge

飞书 ↔ OpenClaw 的 bridge（`openclaw_bridge.py`）。当前运行位置只查 `docs/fleet.md` 并实测；排障见 `docs/runbooks/feishu.md`。
单测 `tests/test_openclaw_bridge.py`；合入 main 后仅在 bridge 内容树变化时自动 cutover，回滚、重切和非 main ref 仍走手工 `workflow_dispatch`。

## deploy/ecs

生产 Compose 与部署脚本。操作见 [deploy](runbooks/deploy.md)，设备职责、源码位置、配置位置和数据库连接命令只从 [fleet](fleet.md) 查阅并只读复核。运行 env 是 SOPS 渲染产物，勿在主机长期直改。
验证：`docker compose --env-file deploy/ecs/runtime.env.example -f deploy/ecs/compose.prod.yml config`。

入口脚本与工作流：

| 动作 | 入口 |
|---|---|
| 生产角色部署 | `deploy/ecs/deploy-role.sh` |
| 数据迁移 | `deploy/ecs/migrate.sh` |
| 健康检查 | `deploy/ecs/healthcheck.sh` |
| 回滚 | `deploy/ecs/rollback.sh`、`deploy/ecs/emergency-rollback.sh` |
| 构建与目标选择 | `.github/workflows/release-deploy.yml` |
| bridge 切换 | `.github/workflows/bridge-cutover.yml` |
| txecs DERP 中继构建与部署 | `.github/workflows/derp-deploy.yml`（清单 `deploy/ecs/derp-release.env`） |

语法检查：`bash -n deploy/ecs/{deploy-role,migrate,healthcheck,rollback}.sh`。

## db/migrations

迁移 SQL。写成幂等；`0061_txecs_traffic_notify.sql` 为 txecs 流量看护注册独立通知来源并
复用 txecs-disk 的飞书目标路由（不复制明文 token）；`0062_market_review_projection_write_amplification.sql`
将市场观察当前投影改为每个包内键只写一次，保留原始观察历史。`0064_notify_decisions.sql`
新增决策按钮三表（决策、令牌、选择事件）。`0070_tplus_price_tables.sql` 新增采购/销售价格历史流水表 `tplus_price_history`、最新兜底价表 `tplus_latest_prices` 与配方共享手动价表 `formula_manual_prices`。数据库操作与授权、备份及回读见 [deploy](runbooks/deploy.md)。

## local

本地验证专用：`docker-compose.local.yml` + `.env.local`（只放本地测试值）。smoke：`scripts/local-smoke-test.ps1|sh`。

## 各目录禁提交

真实 env/token/密钥、生成的 Excel/下载物、logs、业务数据导出、含凭证截图。
