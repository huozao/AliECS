# Runbook：T+ 同步排障（BOM / 存货 / 价格）

## 链路图

```
畅捷通 T+ OpenAPI
  → tplus-sync-worker（txecs 容器 business-cn-tplus-sync-worker-1，只读拉取）
  → Postgres（tplus_bom_records / tplus_price_history + tplus_latest_prices 等）
  → backend-api assemble（WHERE missing_since IS NULL；价格优先读 tplus_latest_prices 并合并最新 Excel）
  → /formula/ 配方查询与成本核算、/tplus-sync/ 时间线页
写回方向（BOM builder）：
  backend-api → business-cn-tplus-write-worker-1（独立写消费者）→ T+
```

- 定时同步配置在 DB：`integration_sync_config(provider='chanjet')`，页面 `/tplus-sync/` 顶部可改，
  worker 每轮热读，**睡眠中途也热读**（2026-08-11 起，见下方「改调度何时生效」）。
- 调度语义：`interval_seconds` 是周期，`anchor_time` 是执行时刻（**北京时间 HH:MM**，容器内是 UTC）。
  - `anchor_time` 留空 = 跑完睡一个周期，触发时刻逐日漂移（每轮漂几十秒），是旧的默认行为。
  - 设了锚点 = 相位对齐到 `{锚点 + k*周期}`，并且**容器重建后不会在白天补跑全量**——
    worker 启动时从 `integration_sync_runs` 读上次 `scheduled_full` 的时刻判断是否到期。
  - 与 doc-sync 共用同一套语义（`next_scheduled_full_due` / `next_full_sync_due`），两个 worker 行为一致。
  - **睡眠时长也必须按锚点算**（`_seconds_until_next_due`）。PR#267 只在醒来后判断到期、
    却仍睡固定一个周期，结果睡眠期内的锚点被整轮跳过、醒来时刻又成了新相位，锚点永远收敛不了
    （2026-08-05 实测：08-04 18:38 跑完睡 86400 秒，08-05 02:00 那次直接没跑）。
  - **改调度何时生效**（2026-08-11 修，PR#290）：睡眠总长在进睡那一刻算定，分片循环里只递减。
    改配置若不在睡眠中热读，「下一轮生效」在 24h 周期下就等于**最长等一整天**。现在每个轮询片
    （`TPLUS_SYNC_POLL_SECONDS`，默认 30s）重算一次目标时刻，发现被改早了就退出睡眠、由主循环
    按新配置重新规划——所以改完执行时刻，到点即跑，不必重启容器。
    判据是**「目标时刻提前了」而不是「到期时刻已过」**：全量自己跑过了锚点才结束时，
    到期时刻同样是过去式，按后者会当场空转重跑（`test_overrunning_full_sync_does_not_busy_loop` 守这条）。
    关掉定时不算改早，不会把 worker 叫醒。
    ⚠️ **doc-sync-worker 的 `worker_loop.py` 仍是老结构**（`remaining` 进睡前算定，中途不重算），
    改 `/exports/` 那条线的执行时刻依旧要等一整个周期或重启容器。
- 每次全量快照有变化就写一条 `integration_reconciliation_diffs` 明细，`status` 只区分
  `needs_review`/`informational`；`/tplus-sync/` 的「详情」因此总能回看本次变化。
  `/health/` 的告警计数只数 `needs_review`，不受 informational 影响。
- 当前 business-cn 写入开关唯一持久源 = infra SOPS 的
  `txecs-production.enc.env`（目标机 runtime env 是渲染产物）。迁移到其他角色时先从
  fleet 和 workflow 确认对应 profile，禁止沿用历史文件名猜测。

## 症状表

| 症状 | 先查 | 处置/根因史 |
|---|---|---|
| 配方里冒出 T+ 没有的 BOM | 僵尸记录 SQL（下方） | missing_since 剪枝只在全量模式做；跑一次全量同步自动剪除（PR#136） |
| 数据像被截断/少了 | 各模块是否走 `paginate_query` | 翻页不变量：全量必须翻页取完，不可依赖服务端默认上限（PR#110） |
| 价格好几天没更新 | `/tplus-sync/` 时间线 + 定时开关是否被关 | 价格走 reportQuery 两报表（翻页用 TaskSessionID，停在 PageIndex>=Pages） |
| 关了开关后重启 worker，之后不同步 | — | 已知行为：disabled 后重启会 sleep 一整轮；等下轮或重建 worker |
| 同步跑在白天 / 时刻逐日漂移 | `/tplus-sync/` 的「执行时刻」是否留空 | 留空=相对间隔会漂；填北京时间 HH:MM 即锚定（如 02:00） |
| 设了执行时刻，那个点却没跑 | `integration_sync_runs` 里最后一条 `scheduled_full` 的 `started_at`，再对 worker 日志的 `sleeping: seconds=` | 睡眠时长没按锚点算就会整轮跳过（已修，见上）。确认修复是否生效：日志里跑完后的 `seconds=` 应是"到下一个锚点"的秒数，不是 86400 |
| 刚改完执行时刻，当晚那个点**一条记录都没有**（不是 failed，是根本没有） | worker 日志里 `T+ sync run started: run=1 anchor=` 那行显示的是**改之前**的锚点；此后到现在无任何日志 | worker 还在按旧配置睡。2026-08-11 实测：08-10 17:51 那轮按旧锚点 15:00 算出睡到 08-11 15:00，19:28 改成 01:00 后它没醒，08-11 01:00 整轮没跑。**PR#290 已修**（睡眠中热读）；若跑的是旧镜像，重启 worker 容器可立即按新配置重算 |
| timeline 页 500 | tz-aware vs naive 比较 | 已修 36b032a；同类改动注意时区 |
| BOM builder 保存报错 | T+ 报错透传（PR#186） | 委外=IsMadeRequest / 虚拟件=IsPhantom；T+ 请求 body 须 `{"request":{}}` |
| BOM builder 搜父件/子件/原材料，规格型号一栏永远空白，用规格也搜不到 | 最新 `inventory_*.xlsx` 的 `Specification` 列是不是整列空 | **T+ 只回 `SelectFields` 点名的字段；没点名的仍出现在返回结构里、值为 null**，扁平化导出后就是「列在、整列空」，看起来像 T+ 里没填。2026-09-07 实测：导出 619 行 Specification 非空 0 条，而直接调 `inventory/Query` 带上 `Specification` 时前 1000 条里 250 条有值。白名单在 `services/tplus-sync-worker/src/tplus_datahub/modules/inventory/sync_stock.py`；后端搜索与前端下拉早就支持规格，缺的只是数据。**改完必须跑一轮全量同步才进 Excel**，改代码不改变已导出的文件 |
| BOM builder 搜索框逐字输入很卡 | 单次 `/v1/tplus/inventories` 的耗时 | 该接口原先每个请求都重新解析一次存货档案 Excel（2026-09-07 实测 0.58~0.73s/次，`iterrows` 只占 0.024s），编码查重走的还是同一个接口。已按 (路径, mtime, 大小) 缓存解析结果，档案每天换新文件名会自然失效 |
| BOM builder 读分类/单位 502、worker `openToken已失效`(403 code=50107) | openToken 续期链路（下方） | 迁移/停机把畅捷通消息地址打成「不再发送」，token 6 天后到期（2026-08-04） |
| 定时全量里只有 bom 模块挂、报 `status=None body=`，其他模块全正常 | worker 日志 `API error detail:` 那行的 message；BOM 的 PageSize | **服务端慢查询撞读超时**。`bom/QueryPage` 每行要展开整棵子件树，耗时随 PageSize 超线性（2026-08-09 实测 219 行：5→2.1s / 20→3.4s / 100→14.6s / **500→38.5s**），而 `REQUEST_TIMEOUT_READ=30`。已拆出 BOM 专用 `TPLUS_BOM_PAGE_SIZE`（默认 50，单页 7~11s）。**不要调大读超时或加重试**——前者数据再长还会撞，后者对确定性超时只是每轮多耗几十秒 |
| 定时全量**每天同一时刻**失败、`error_json` 里 bom/inventory 都是 `status=999 EXERROR0001 网络异常`，白天手动跑却全通 | 失败时刻的分布：`SELECT to_char(started_at AT TIME ZONE 'Asia/Shanghai','MM-DD HH24:MI'), status FROM integration_sync_runs WHERE module='all' ORDER BY id DESC LIMIT 20;` | **T+ 服务端那侧在该时段不可用**，不是我们的链路。`EXERROR0001` 是畅捷通云网关转发不到 T+ 服务器时返回的。`inventory`（扁平档案，正常 9s）也一起挂就能排除慢查询超时。2026-08-06~08-10 连续 5 天 02:01 全挂、08-01~08-03 连续 3 天 23:30 全挂，而 12:22 / 18:38 / 07:3x 全部成功；08-10 09:08 白天只读探测三接口全 200。**处置是把执行时刻挪到 T+ 可用的时段**，不是改代码。凌晨不可用的具体原因与窗口边界至今未取证。2026-08-30 同族复发一次（详见下一行 10107） |
| 同步中心 T+ ERP 页 19 个资产**各挂一条**「需要处理的表」，看起来像 19 个故障 | `SELECT seq,name,status,message FROM sync_job_steps WHERE run_id=<该次 run>;` | **是一次运行里的一条级联，不是 19 个独立故障**——19 个资产共用 `chanjet.full` 一个作业，页面按资产逐行展示同一条告警。2026-08-30 01:02 CST 实测形态：步骤 1 `bom` 耗时 30s 读超时，其后 18 个步骤在 6 秒内全部返回 `{"code":"10107","messages":"T+ Server is not found."}`（10107 与上一行的 `EXERROR0001` 同源，都是畅捷通云网关转发不到 T+ 服务器）。判别「是不是我们这侧的问题」用白天只读探测，不落库：`docker exec business-cn-tplus-sync-worker-1 sh -c 'cd /app && PYTHONPATH=/app:/app/src python -c "…ChanjetClient().post(\"/tplus/api/v2/inventory/QueryPage\", {\"param\":{\"PageIndex\":1,\"PageSize\":1}})"'`——2026-08-30 08:56 CST 实测 inventory 2.31s / bom 0.66s 全 200，openToken 有效。前 6 天（08-23~08-28）连续成功、08-22 同一时刻出过同样的 10107，可据此排除「本次部署引入」 |
| `/formula/colors/` 冒出一批「编码失联」，但父件在 T+ 里确实存在 | worker 日志 `Module failed, continuing with the rest: module=inventory`；`integration_sync_runs` 最后一条 `scheduled_full` 的 `detail_json.failed_modules` | 存货档案**只在定时全量里落库**（`job_sync_all` → `persist_inventory_records`）。纯存货父件（无 BOM）全靠它匹配；那一轮没跑成，页面就误判失联（2026-08-07 实测 41 条） |
| `/inventory/` 原材库/成品库查不到现存量或返回 0 条 | 查看现存量数据源是否仍走废弃的 `/tplus/api/v2/currentStock/Query` | **专有接口在未核算基础库时恒返 0 条**。已升级为官方报表引擎 `ST_CurrentStockRpt`（`/tplus/api/v2/reportQuery/GetReportData`，2026-11-20）；带空数据保护：行数为 0 时拒绝覆盖已有 Excel |
| `/inventory/raw-materials/` 原材可用量全是 0 | 原材是否有大量未领料的生产加工单 | **T+ 底层可用量公式**：可用量 = 现存量 − 锁定量（生产待发 + 销售待发）+ 预计入库。排产已将现存原料全部分配锁死为 `producefordispatchbasequantity`（生产锁定），故自由可用量为 0，物理在库正常 |
| `/inventory/finished-goods/` 搜特定成品（如 1755）无结果 | 该存货是否挂在销售订单待发且报表未标仓库 | 报表行未带 `WarehouseCode` 时，若挂有销售待发（`forsaleorderBaseQuantity` / `saleDeliveryBaseQuantity`）或编码为产成品（4/301/HYD-），必须自动路由到 `002 成品库`，否则会被原材过滤器误排除（2026-11-20 修） |
| `/formula/` 配方来源一直显示旧编号（如 `#661`）不更新 | `integration_sync_runs` 最新 run 是否因边缘模块报 failed | `_latest_bom_sync_run` 已修正（2026-11-20）：即使全量同步因边缘单据报错导致 status=failed，只要本次 BOM 模块产出物料清单，即正常关联最新 run |

## 定时全量的失败边界与告警

- **模块独立容错**：`job_sync_all.run()` 每个模块单独 try，一个挂掉只记账、后面照跑。
  失败模块名进 `SyncAllResult.failed_modules` → `integration_sync_runs.detail_json.failed_modules`。
  退出码取第一个失败模块的码（配置错 2 / 接口错 3 / 其他同步错 4 / 未知 1）。
  历史反例：2026-08-07 18:00 BOM 接口超时，拆分前整轮 abort，存货跟着不落库。
- **失败仍不重试**：worker 记完账就睡到下一个锚点（约 24h）。要立刻补，见下方「手动全量同步」。
  注意**重启容器补不了**——设了锚点后 worker 启动会读上次 `scheduled_full` 的时刻判断是否到期，
  白天重启不会补跑（这是防止每次部署都在白天全量的既有设计）。
  ⚠️ 上面这句**只在「算出来的 due 还在未来」时成立**（2026-08-30 补）：它判的是到期与否，
  不是"是不是白天"。把锚点挪到一个**今天已经过去**的时刻后，重启算出的 due 就在过去，
  启动会**当场补跑一轮**。2026-08-30 把锚点从 01:00 改到 07:30 后重启即实测如此。
- **失败详情看 `integration_sync_runs.error_json`**：结构是 `{"modules": [{module, type, message, endpoint, status}]}`。
  `message` 是唯一能看出真因的字段——`status=None body=` 三个字段全空时，
  `read timeout=30` 只在 message 里。2026-08-09 之前 `error_json` 恒为 `{}`，
  BOM 连挂四天都只能看到 `status=None`，最后靠手动复现才定位。同一份详情也写进日志
  `API error detail: module=...`。
- **分页规模是每个模块单独一档**：全局 `DEFAULT_PAGE_SIZE=500` 只适合扁平档案
  （inventory 609 行 2 页共 9s）。重查询接口必须单独压小，否则总量一涨单页就变慢、迟早撞读超时；
  压小后数据增长只增加页数，单页耗时恒定。目前只有 BOM 走独立档（`TPLUS_BOM_PAGE_SIZE`）。
- **告警**：backend `ops.py` 的 `tplus-full-sync-watcher` 线程每小时查一次最后一轮 `scheduled_full`，
  失败、`failed_modules` 非空、或超过 2 天没有成功记录都推飞书；同一轮按 `finished_at` 去重只报一次。
  复用 openToken 告警那组凭据（`OPS_ALERT_FEISHU_*`，回退 `VERSION_DIGEST_FEISHU_*`），无新增密钥。
  开关 `TPLUS_SYNC_ALERT_ENABLED`（默认 1）、间隔 `TPLUS_SYNC_ALERT_INTERVAL_SECONDS`（默认 3600）。

## 改执行时刻（anchor_time）：两处一起改，且改完必须重启才可靠生效（2026-08-30）

页面「同步设置 → T+ ERP → 执行时刻」走 `PUT /v1/sync/config/tplus`，后端 `_save_config`
**在同一事务里写两处**：`integration_sync_config`（`provider='chanjet'`）和
`sync_jobs.schedule`（`job_key='chanjet.full'`）。绕过页面直接改库时必须两处一起改，
否则运行态与配置面分叉。后端对 `anchor_time` 的校验是 `^$|^([01]\d|2[0-3]):[0-5]\d$`，
任意分钟都收，不限于整点/半点。

⚠️ **改完不要假设会自动生效——worker 正睡在一个进睡前一次性算好的长睡眠里。**
`worker_loop` 主循环每轮开头才 `_resolve_sync_config()`，睡眠按
`TPLUS_SYNC_POLL_SECONDS=30` 分片但 `remaining` 进睡即算定。

代码里**确实有热唤醒**（PR#290）：`_sleep_with_legacy_wake` 给分片循环传
`should_wake=_schedule_target_moved_earlier`，每片重读 `integration_sync_config`，
算出的新目标比进睡时的 `planned_due` 早 30 秒以上就 break，并打印
`T+ schedule target moved earlier, replanning sleep`。**但 2026-08-30 实测它没有触发**：
两处配置都改好后等了约 7 分钟毫无反应，`docker logs … | grep -c 'moved earlier'` 为 0，
日志停在上一轮的 `T+ sync worker sleeping: seconds=86190`。按判据推算本应触发
（`planned_due` = 08-30 17:00:59 UTC，新锚点 07:30 算出的目标已在过去），
**没触发的原因至今未定位**。所以：

- 结论只能是「热唤醒不可依赖」，不是「没有热唤醒」。⚠️ 该点 2026-08-30 首次记录时
  被我写成「从不重读 `anchor_time`」，是错的——机制存在，只是没生效。
- 已验证可靠的手段是重启：`docker restart business-cn-tplus-sync-worker-1`
  （重启前先确认 `integration_sync_requests` 没有 `pending`/`running`，
  两个全量并行会互相把对方本批未出现的记录标成 `missing_since`）。

**断言新锚点真的生效，只看一个字段**：重启后日志里那行
`T+ sync worker sleeping: seconds=<N>`，把 `N` 加到该行时间戳上必须正好落在新锚点。
2026-08-30 实测 `seconds=71725`，从 03:34:34 UTC 推出 08-31 07:30 CST，对上了。
只看「配置表里已经是 07:30」不算数——那是配置面，不是运行态。

## 手动全量同步（补跑缺口，2026-08-10 上线，PR#288）

`/tplus-sync/` 页面右上「立即全量同步」按钮 → `POST /v1/ops/tplus/full-sync` → 往
`integration_sync_requests` 排一条 `provider='chanjet' module='all' mode='manual_full'` 的 pending 请求
→ worker 在睡眠轮询（`TPLUS_SYNC_POLL_SECONDS`，默认 30s）里取走，跑的是定时全量同一个
`job_sync_all.run()`。约 30s 内开始，全量本身 1~2 分钟。

- **记账 mode 是 `manual_full`，不是 `scheduled_full`**：`fetch_last_scheduled_full_at()` 按
  `mode='scheduled_full'` 取锚点相位，手动这次若记成定时，worker 会认为本周期已经跑过，
  **当晚锚点那轮会被整轮跳过**——手动补一次反而顶掉了当天的定时同步。改任一侧的 mode 前先读这条。
- 时间线上显示成「手动同步」，靠 `syncOriginLabel()` 的兜底分支（非 scheduled_full、无 reason_event_id）。
- 连点无效：pending **或 running** 时接口直接返回 `queued=false`。两个全量并行会互相把对方本批
  未出现的记录标成 `missing_since`。
- 手动全量成功后 `module='all' AND status='success'` 水位上涨，会连带触发 doc-sync 的
  `tplus_parent_match`（企微「标准型号0117」核对补建）。
- **告警不受手动影响**：`tplus-full-sync-watcher` 只看最后一轮 `scheduled_full`，手动跑成功
  不会让「超过 2 天没成功」的飞书告警闭嘴。这是当前有意的取舍。
- 兜底（页面/接口都不可用时）直接进容器跑，`mode` 会记成 `scheduled_full`，会影响锚点，慎用：
  `ssh txecs 'sudo docker exec business-cn-tplus-sync-worker-1 python -m tplus_datahub.jobs.job_sync_all'`

**2026-08-10 上线当晚实测**（run #539）：点按钮 → `all` / `manual_full` / success / exit_code 0，
补掉 08-05 起的 5 天缺口。同时验证锚点未被污染——事后
`SELECT started_at FROM integration_sync_runs WHERE mode='scheduled_full' ORDER BY started_at DESC LIMIT 1`
返回的仍是 17:51 那轮 `scheduled_full`，不是 19:29 的 `manual_full`，当晚 01:00 的定时轮次不受影响。
改动 mode 语义后请重跑这条 SQL 复核。

## openToken 续期链路（整条 T+ 的命门）

```
畅捷通开放平台（定时约每 10 分钟 POST appTicket）
  → https://hydwang.xyz/api/v1/webhooks/chanjet
  → backend-api handlers.py:_maybe_refresh_open_token（用 CHANJET_CERTIFICATE 换 openToken）
  → 写共享卷 tplus_sync_requests 的 chanjet_open_token.txt
  → backend-api / sync-worker / write-worker 每次调用现读该文件
```

- **openToken 有效期只有 6 天，全靠上面这条 webhook 续命**；没有任何主动拉取兜底，
  appTicket 只能由畅捷通推送，服务端无法自己申请。
- 畅捷通规则：**消息地址连续 24 小时反馈不正确，就标记异常并「不再发送」任何消息**。
  停机、换服务器、域名入口切换都会触发；一旦被标记，即使链路恢复也不会自动恢复推送。
- token 刷新后**不需要重启任何容器**（三处都是每次调用现读文件）。
- `CHANJET_AUTO_EXCHANGE_OAUTH_CODE` 默认 `false`，OAuth 授权码回调只 spool 不换 token，
  别指望在开放平台点「更新授权」能自愈。

### 排障顺序

1. 看 token 有没有在续：
   `ssh txecs 'sudo docker exec business-cn-backend-api-1 ls -l /app/tplus-sync-requests/chanjet_open_token.txt'`
   —— mtime 超过 6 天就是断了。
2. 看畅捷通还推不推：
   `ssh txecs 'sudo grep "webhooks/chanjet" /var/log/nginx/access.log'`
   —— 正常时每 10 分钟一条 `POST ... 200 20`，源 IP 为阿里云北京段（如 39.105.56.85 / 47.93.212.21）。
3. 确认链路本身通（后端对任何 body 都回 `{"result":"success"}`，无副作用）：
   `curl -X POST -H "Content-Type: application/json" -d '{}' https://hydwang.xyz/api/v1/webhooks/chanjet`
4. **恢复动作在畅捷通开放平台，不在服务器**：开放平台 →「消息配置」，
   若「当前平台消息发送状态」显示 **不再发送**，点红色按钮
   **「重置消息地址状态并发送AppTicket」**。约 1 分钟内 token 文件即刷新。
5. 验证（用新 token 只读探测，无副作用）：
   `ssh txecs 'sudo docker exec -i business-cn-tplus-sync-worker-1 python -'` 管道送脚本，
   调 `/tplus/api/v2/inventoryClass/Query`，正常返回 HTTP 200 + 分类行数。

### 根因史（2026-08-04）

7-25 腾讯云迁移后 `hydwang.xyz` 入口变更，aliecs 上原接 webhook 的 nginx server 块被隔离成
默认拒绝（444），畅捷通推 appTicket 连续打空 24 小时 → 标记异常并停推。最后一次成功续期为
7-26 03:57，6 天后（8-01）token 到期：sync-worker 每日 403、BOM builder
`/v1/tplus/inventory-create-options` 返回 502（`tplus_bom.py` 把 urllib 的 HTTPError 统一包成 502）。
链路本身当时已恢复可达，缺的只是开放平台侧重置。**以后任何涉及公网入口的迁移/停机，
事后都要回查这条 webhook 是否仍在收。**

## 现存量同步与报表引擎（2026-11-20 上线）

- **数据源迁移**：废弃返回 0 行的专有查询接口 `/tplus/api/v2/currentStock/Query`，改用官方报表引擎 `ST_CurrentStockRpt`（`/tplus/api/v2/reportQuery/GetReportData`）。
- **字段映射与业务口径**：
  - 物理在库现存量：账面物理现存量 `BaseQuantity` 若为 0，以实际锁定量（`producefordispatchbasequantity` 生产待发 + `forsaleorderBaseQuantity` 销售订单待发 + `saleDeliveryBaseQuantity` 销货待发）作为在库现存量依据；
  - 生产/销售锁定：聚合生产待发量与销售占用量，对应前端表格【生产锁定】列；
  - 可用量：取 `canuseBaseQuantity`。在生产旺季/大量排产下，原料现存量等于生产待发量，故可用量计算为 0，属正常业务现象。
- **仓库与存货智能路由**：报表行未指定 `WarehouseCode` 时，若含销售待发占用或存货编码特征为成品（4/301/HYD-），自动分配为 `002 成品库`，其余物料分配为 `001 原材库`，穿透前端与后端的仓库范围过滤。
- **空数据保护**：`export_current_stock.py` 在拉取行数为 0 时放弃导出并记录 WARNING，避免偶发网络或服务异常将本地历史有效库存文件清空。
- **前端体验**：`/inventory/raw-materials/` 与 `/inventory/finished-goods/` 均已加入 `#` 序号列和总条数统计。

## 美的家里库存全量推送与对账契约（2026-11-20 上线）

- **业务背景与目标**：
  - 美的存量对账流水线（`meidi-auto`）需要每日从收件箱读取家里库存邮件。此前由人工发送或外部生成，现改为由统一消息中枢（`backend-api`）与 T+ 同步服务每日定时自动发送。
  - 统一发件主体：采用 `1195299529@qq.com`（SMTP 587 STARTTLS），作为 SSO 验证码与系统各业务通知的统一基础设施。
- **物料清单与产成品分类机制**：
  - T+ 物理仓库共有 7 个（成品库、原材库等），无“物料清单”物理仓库；
  - T+ 存货分类中存在分类名称为 **“物料清单”**（编码 `4`，279 种产成品/父件品类）与 **“成品”**（编码 `6`，54 种），共 333 种产成品；美的对账单涉及的 49 款产品全部归属于“物料清单”分类。
- **数据组装与防断层不变量**：
  - 模块：`services/tplus-sync-worker/src/tplus_datahub/modules/inventory/push_home_stock.py` 中的 `build_finished_and_bom_stock`；
  - **核心逻辑**：以全量存货档案（`inventory_*.xlsx`）中的“物料清单”与“成品”作为底表，**左连接**最新现存量报表（`current_stock_*.xlsx`）。有现存量的填入真实物理量，无现存量的精准填入 `0`；
  - 邮件格式契约：主题格式严格遵循 `存量查询_YYYYMMDD_HHMMSS等待您查看`，正文为标准 6 列 HTML 表格（仓库、存货编码、存货名称、规格型号、主计量、主数量），仓库列填“成品库”；
  - 下游 `meidi-auto` 的 `030 Warehousing at home.py` 双向兼容 `warehouse_keep_values = ["成品库", "物料清单"]`。
- **12995 等历史存量事实**：
  - `40012995 12995-耐候ABS山脉灰` 归属于“物料清单”分类，历史在 2026-09-29 曾有成品库库存 2,375.0 kg，后续已被出库清零，11-20 底层现存量确为 0，回填为 0 属于真实反映账面。
- **服务部署与定时任务**：
  - 生产机定时任务脚本位于 `/usr/local/bin/push-home-stock-daily.sh`，在 `business-cn-backend-api-1` 容器内调用，推送至 `RECIPIENT_EMAILS`（如 `ishell168@qq.com`）。
  - **【2026-11-21 运行状态更新：暂时停用自动推送】**：
    - **停用原因**：由于目前仓管人员尚未常态化及时在 T+ 中录入实际出入库单据，导致系统账面存量无法准确反映家里真实物理库存。为防误导生产决策与美的流水线对账，已暂时停用自动推送功能。
    - **当前关闭状态**：
      1. `txecs` 服务器 root crontab 已注释原定时计划（早 07:00 与晚 17:30，标记为 `# [PAUSED-20261121]`）；
      2. 脚本 `/usr/local/bin/push-home-stock-daily.sh` 头部已注入安全开关 `PUSH_HOME_STOCK_ENABLED`，默认非 `1` 退出，防止任何误触发。
    - **后续重新启用操作指引**：
      待仓管人员完成准确信息录入并确认账面真实性后，按以下两步即可一键恢复：
      1. 将 `/usr/local/bin/push-home-stock-daily.sh` 中 `PUSH_HOME_STOCK_ENABLED="0"` 改为 `"1"`；
      2. 运行 `sudo crontab -e`，去除包含 `push-home-stock-daily.sh` 两行前的 `# [PAUSED-20261121]` 注释。

## 诊断 SQL（phantom BOM）

```sql
SELECT record_key, last_seen_at, missing_since FROM tplus_bom_records WHERE record_key LIKE '%<编码>%';
-- last_seen_at 停在很久以前 + missing_since 为空 = 僵尸
-- record_key 格式：<id>|<parent_code>|<version>|<disabled>
```

## 线上只读探测法（不动部署代码）

脚本 base64 管道进容器：`ssh txecs` →
`sudo docker exec -i business-cn-tplus-sync-worker-1 python -`，复用容器
`config` + `ChanjetClient` + 自动刷新 openToken。aliecs 的同名旧 worker 必须保持停止，
避免双端同步或写入。

## 测试

- worker 测试要 `PYTHONPATH="src;."`（config 在 worker 根不在 src），且 CI 不覆盖 worker——改 worker 必须本地跑。
- 当前生产 psql：`ssh txecs 'sudo docker exec -i business-cn-postgres-1 psql -U app -d app'`；
  只读诊断无需写权限，执行迁移须按 deploy runbook 获授权。

## BOM 多版本历史生命周期、完整性保护与回填/回退

- **表结构与无损迁移**：`0065_tplus_bom_history.sql` 保持不改；新增原子幂等迁移 `0068_tplus_bom_history_lifecycle.sql` 保留所有既有历史行与主键 `id`，通过 `lifecycle_status`（`current` 现行 / `disabled` 停用 / `superseded` 已被替换 / `missing` 源端未见）、`discovered_at`（回填或无法核实历史显式保留 `NULL`，绝不将心跳/迁移时刻伪造成源端修改日期）、`missing_since`、`previous_history_id`、`superseded_by_id` 及快照/run 证据字段厘清生命周期；重排重复 `revision`（仅针对存在重复的分组）、收敛孤立 `is_active`、建立 `(bom_code, bom_version, revision)` 与 `WHERE is_active` 唯一约束。
- **并发与状态流转不变量**：`services/tplus-sync-worker/src/tplus_datahub/jobs/sync_state.py` 写入前对 `(bom_code, bom_version)` 获取 `pg_advisory_xact_lock` 事务级串行锁，防止并发重复修订；同一版本内容与状态一致仅刷心跳幂等；A→B→A 保留三条只读历史（第 3 次新增 `rev=3`，不篡改旧行）；源端未见后重新出现记为 `REAPPEARED`（保留原 `missing` 只读行，区分于首次 `INITIAL`）；普通定时/增量运行绝不清理归档。
- **完整全量与防部分覆盖保护**：
  - `paginate_query(..., strict_pagination=True)` 与 `raise_if_api_error` 识别 HTTP 200 业务错误载荷及 `TotalCount` / `Pages` 未完成分页，防止半截结果触发剪枝；
  - 只有经确认完整的全量模式（`scheduled_full` / `full_bom` 且 `complete_full=True`、非空）才允许调用 `_mark_missing_records` / `_mark_missing_records_with_history`；
  - 增量模式（`mode="incremental"`）永不剪枝，且配置了 `DATABASE_URL` 时若 DB 事务/组装全量失败，拒绝将部分增量导出覆盖全量 `bom_*.xlsx`；全量返回异常空结果（库内仍有有效 BOM）时中止覆盖，保留上一批有效视图。
- **同步证据关联与显式幂等回填**：快照创建与 `tplus_bom_history` 写库在同一事务内关联 `source_snapshot_id` / `last_seen_snapshot_id` / `missing_snapshot_id`，随后写入 `integration_sync_runs` 后由 `attach_sync_run_to_bom_evidence` 补全 `source_sync_run_id` / `last_seen_sync_run_id` / `missing_sync_run_id`。0065 前存量或留空 `business_hash` 可通过 `backfill_bom_history`（`PYTHONPATH=src:. python -m tplus_datahub.jobs.sync_state --backfill`）幂等补全，也可在同步首轮自动校准。

## T+ OpenAPI 原地修改 BOM 与计量单位/存货修改约束（2026-12-18 实测）

- **计量单位接口大小写敏感**：查询与新建计量单位路径为 `/tplus/api/v2/Unit/Query` 与 `/tplus/api/v2/Unit/Create`（首字母大写 `Unit`；小写 `unit` 返回 HTTP 404）。新建单位载荷为 `{"dto": {"Code": "<编码>", "Name": "<单位名>"}}`。
- **已使用存货禁改主计量单位**：`/tplus/api/v2/inventory/Update` 对 T+ 标记为「已使用」的存货，即使清空现行 BOM 引用且现存量/出入库流水为 0，仍会返回业务拒绝（`已使用的存货，计价方式、单计量、计量单位、计量单位组、自由项、必输（自由项），不允许修改！`）。需要切换计量单位（如 `kg` → `份`）时，应新建目标单位的新存货编码并替换各 BOM 子件引用。
- **已审核 BOM 原地修改闭环（不产生多余版本号）**：
  1. 调 `/tplus/api/v2/bom/UnAudit`（`{"dto": {"ID": "<bom_id>", "Code": "<父件编码>", "Version": "<版本号>"}}`）将 BOM 反审为 `VoucherState.Code = "00"`（未审）；
  2. **重新调用** `/tplus/api/v2/bom/Query` 获取反审核后的最新主表并发时间戳 `Ts` 与原子件 `ID`/`Ts`（缺 `ID` 报 `apiParam参数:[voucherID]不能为空`，缺/旧 `Ts` 报 `并发错误,时间戳(ts)丢失`）；
  3. 调 `/tplus/api/v2/bom/Update`（`{"dto": {"ID": ..., "Ts": ..., "Inventory": ..., "Unit": ..., "Version": ..., "ProduceQuantity": ..., "YieldRate": ..., "IsDefaultBom": ..., "BOMChildDTOs": [...]}}`）。`BOMChildDTOs` 行级 `Status` 实测语义：
     - `Status: 0`：保留原行不变（须带原 `ID` 与 `Ts`）；
     - `Status: 1`：新增子件行（**不带 `Status: 1` 会被 T+ 静默忽略，返回 200 但子件不入库**）；
     - `Status: 3`：删除原行（仅在数组里省略原行不会删除，必须显式保留该行 `ID`/`Ts` 并置 `Status: 3`）；
  4. 调 `/tplus/api/v2/bom/Audit` 恢复为 `VoucherState.Code = "01"`（生效），并再次 `bom/Query` 核验子件条数、数量、单位与审核状态；
  5. 审核通过后畅捷通会自动推送 `Bom_Audit` 事件进 `integration_sync_requests`，由 `tplus-sync-worker` 逐条增量刷新数据库与主站 BOM Excel，批量调用建议每条间保留约 0.3s 节流并处理 `EXSV0011` 限流重试。
- **与主站配方成本核算的联动口径**：色粉包以非质量单位 `份`（及名称含 `色粉包`）全口径排除出主站占比分母与成本合价；包装袋/吨袋/袋子（含单位误标 `kg` 的小袋）排除出占比分母但按 `(数量 × 单价) ÷ 整锅主料总重(kg)` 自动分摊进每 kg 成本（详见 [formula](formula.md#成本核算的利润口径)）。
- **回退**：`0068` 与 `0069` 仅做兼容性增量扩展并保留全部 `tplus_bom_records` 现有输出，升级前后现行 BOM 输出一致；如需业务侧关闭历史展示，撤销角色 `formula.history.read` 权限即可立即关闭，无需回退表结构或删除历史数据。

<!-- 本文点名的符号，改名时本文必须同批更新；校验器会拦 -->
<!-- nav-check-python: services/tplus-sync-worker/src/tplus_datahub/chanjet/client.py:ChanjetClient -->
<!-- nav-check-python: services/tplus-sync-worker/src/tplus_datahub/chanjet/pagination.py:paginate_query -->
<!-- nav-check-python: services/tplus-sync-worker/src/tplus_datahub/chanjet/response_parser.py:raise_if_api_error -->
<!-- nav-check-python: services/tplus-sync-worker/src/tplus_datahub/jobs/job_sync_all.py:failed_modules -->
<!-- nav-check-python: services/tplus-sync-worker/src/tplus_datahub/jobs/sync_state.py:persist_inventory_records -->
<!-- nav-check-python: services/tplus-sync-worker/src/tplus_datahub/jobs/sync_state.py:backfill_bom_history -->
<!-- nav-check-python: services/tplus-sync-worker/src/tplus_datahub/jobs/sync_state.py:attach_sync_run_to_bom_evidence -->
<!-- nav-check-python: services/tplus-sync-worker/src/tplus_datahub/jobs/db_sync_requests.py:fetch_last_scheduled_full_at -->
<!-- nav-check-python: services/tplus-sync-worker/src/tplus_datahub/jobs/worker_loop.py:next_scheduled_full_due -->
<!-- nav-check-python: services/tplus-sync-worker/tests/test_worker_loop_anchor.py:test_overrunning_full_sync_does_not_busy_loop -->
<!-- nav-check-python: services/backend-api/app/sync_control.py:anchor_time -->
<!-- nav-check-python: services/doc-sync-worker/app/pipelines/sync_schedule.py:next_full_sync_due -->
