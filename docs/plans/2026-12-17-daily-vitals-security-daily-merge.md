# daily-vitals 与每日安全巡检合并（外部应用统一触发）

日期：2026-12-18　状态：已部署 NAS 生产 ops-backend 并更新 OpenClaw 定时任务/技能；本地改动未提交 git。

## 背景

- OPS tier `DAILY`（daily-vitals，计划配置 09:00 Asia/Shanghai，81 台 × 4 项）：连接复用后每台 1 条 SSH 登录，合计约 158 条登录。
- 安全日报（原 OpenClaw cron 09:00，81 台，每台 1 次登录执行 2 条命令）：合计约 158 条登录。
- 两条链路分开跑，一天对同批主机登录两次；本次把安全日报采集合并进 OPS 每日巡检的同一次 SSH 会话。
- 统一由外部应用（当前 OpenClaw）的定时任务通过 OPS MCP 工具发起；OPS 自身只保留巡检/定时配置，不再主动执行内部 tier 调度。

## 行为

### 外部统一入口

- 新 MCP/工具：`ops.inspection.run_daily_vitals`（「执行每日综合巡检（合并安全日报）」），静态确认短语 `CONFIRM ops.inspection.run_daily_vitals`。
- 输入：可选 `report_date`（`YYYY-MM-DD`，缺省按 `daily-vitals` 计划时区的当天），以及 `confirm_text`。
- 沿用 `ops.inspection.run_security_daily` 策略：`inspection_execute` / medium / write / `requires_confirmation` / `force_taskize`；tool_token 有 `ops:read`+`ops:write` 即可调用，并自动进入统一任务中心生成 `mcp_tool` 任务，立即返回 `job_id`，用 `ops.wait_job` 等待终态。
- handler 读取 OPS 中名为 `daily-vitals` 的计划（分类、阈值、并发、超时会话预算均沿用），用 `ctx.job_id` 调 `execute_tier(..., include_security_daily=True, report_date=...)`，不再新建 `inspection_tier` 任务，成功/失败由 job_service 收口。
- 返回/任务结果包含巡检评分、severity、run_ids、安全日报 summary/archive，以及 `next_actions`（取已归档日报、查主 run 原始输出）；旧 `ops.inspection.run_security_daily` 保留兼容，但描述提示每日例行优先用新工具。

### 同会话采集与聚合

- DAILY 批次的每台服务器：巡检项跑完后，在同一个 `_InspectionRemoteSession` 连接上依次执行 `command -v aureport || true` 和 `GENERATE_REPORT_CMD`，结果复用原 `security_daily` 落库逻辑写 `SecurityDailyReport` / `SecurityRisk`。
- 每台完整返回后，批次结束按批次日期调用 `security_daily.aggregate_and_archive`，生成 md/html 报告并回写 artifact，摘要经 `execute_tier` 返回并写入统一任务结果。
- `InspectionTierSchedule.include_security_daily`（默认 False）只用于旧内部调度路径；新外部入口显式强制合并，不依赖该列。
- 失败隔离：安全日报命令失败/超时只记录在 `run.metadata_json.security_daily`（ok=False），巡检项结论与 run 状态不变；巡检总时长预算（run_timeout）已用尽时记 status=skipped。

### OPS 不主动执行

- `inspection_tier_dispatcher.internal_dispatcher_enabled()` 读取 `OPS_TIER_DISPATCHER`，默认 `0`（仅 `1/true/yes/on` 视为启用）。
- `main.py` 的后台 tier 线程启动后先检查开关；默认仅打印「巡检分层调度器: 默认关闭（只保存定时配置，由外部应用触发）」并立即退出，不会调用 `tick_once`。`inspection_tier_schedules` 中的 cron/配置继续保存和展示。
- 显式设置 `OPS_TIER_DISPATCHER=1` 或手工执行 `python -m app.services.inspection_tier_dispatcher --once/--loop` 仍可用于旧部署兼容/排障，不属于默认行为。

## 改动清单

- `app/db/models.py`：`InspectionTierSchedule.include_security_daily = Column(Boolean, default=False)`。
- `app/db/base.py`：`_MIGRATIONS` 追加 `ALTER TABLE inspection_tier_schedules ADD COLUMN include_security_daily BOOLEAN DEFAULT 0`。
- `app/services/security_daily.py`：抽出 `read_daily_markdown_via(run_command, report_date, timeout)`（复用已有会话执行）与 `collect_server_report_from_fetched(db, server_cfg, report_date, fetched, ...)`（解析/落库，不发起 SSH）；原 `collect_server_report` 改为两者串联，对外契约不变。
- `app/services/inspection_center.py`：新增 `_collect_security_daily_in_session`；`execute_server_inspection_run`、`_run_one_server_in_new_session`、`run_servers_batch_inspection` 加 `include_security_daily` / `security_report_date` 参数；批量结束聚合归档。默认路径不向已 monkeypatch 的 `_run_one_server_in_new_session` 传新 kwargs，保持测试兼容。
- `app/services/inspection_tier_dispatcher.py`：`internal_dispatcher_enabled()`；`execute_tier` 支持外部 `job_id` 复用（不新建任务、失败向上抛给 job_service）、`created_by`、强制合并开关与 `report_date`，批次结果回传 `security_daily` + `security_report_date`。
- `main.py`：后台调度线程根据 `internal_dispatcher_enabled()` 默认关闭。
- `app/services/tool_adapters/inspection_tools.py`：注册 `ops.inspection.run_daily_vitals` 及 handler。
- `app/services/tool_registry.py`：`DAILY_OPS_TOOL_NAMES` 白名单加入新工具。
- `app/services/mcp_capability_service.py`：补充新工具中英文 MCP 描述。
- `tests/test_inspection_security_daily_merge.py`：同会话合并/失败隔离/批次聚合 7 例。
- `tests/test_daily_vitals_external_trigger.py`：统一入口注册与默认关闭、外部 job 复用与失败传播、handler 参数校验/计划回写、确认短语/后台统一任务执行 6 例。

## 节省口径

- 合并前：DAILY 巡检约 158 次登录 + 安全日报 cron 约 158 次登录 = 约 316 次/天。
- 合并后（OpenClaw 只保留一条早间新工具定时任务）：约 158 次/天，减少约一半、约 158 次登录/天；服务器越多省得越多。
- 若仍保留旧 09:00 安全日报 cron，则会重复采集，无节省。

## 上线步骤（生产已执行，待次日 09:00 首次真实触发验收）

1. 部署代码并重启 OPS 后端；`init_db()` 自动补 `include_security_daily` 列（默认 0）。确认生产未设置 `OPS_TIER_DISPATCHER=1`，启动日志出现「巡检分层调度器: 默认关闭」。
2. 在 OpenClaw 的每日「每日综合巡检」cron 于 09:00 Asia/Shanghai 调用 `ops.inspection.run_daily_vitals`，确认短语 `CONFIRM ops.inspection.run_daily_vitals`，`report_date` 传当天，使用 `ops.wait_job` 等待任务终态，再按返回 archive 发送日报；原 09:00 的旧 `ops.inspection.run_security_daily` 任务已由这条新入口替换。
3. 不需要执行 `UPDATE ... include_security_daily=1`；该列只影响显式开启的内部调度兼容路径。保留 `daily-vitals` 计划配置，供新工具读取。
4. 次日 09:00 后检查：`operation_jobs` 中应只有一条到期的 `mcp_tool` 综合巡检任务且终态 success，无新的 `inspection_tier` 内部任务；其结果含 `security_daily`/`archive`，`inspection_runs.metadata_json.security_daily.ok=true`，`security_daily_reports` 与报告中心存在当天归档。同时确认不再出现第二条采集任务。
5. 回滚：停用 OpenClaw 新任务并恢复旧 09:00 安全日报任务；OPS 旧工具仍可用。

## 验证

- 相关回归：`tests/test_daily_vitals_external_trigger.py`、`tests/test_inspection_security_daily_merge.py`、`tests/test_inspection_tier_dispatcher.py`、`tests/test_mcp_tool_descriptions.py`、`tests/test_security_daily_report_contract.py` → `35 passed`。
- 当前工作树全量回归：`1768 passed, 1 warning in 747.00s`（warning 为既有前端时间渲染测试 GBK 解码警告，与本改动无关）。

## 生产上线记录（2026-12-18）

- 部署前对比发现线上 `security_daily.py` 含 12-17 热修（今日失败用 `ausearch -ts today`、历史累计、fail2ban 状态/封禁解析），已将其与本地同会话合并补丁手工合并，避免覆盖线上修复；部署的 `main.py` 基于 HEAD 仅加入调度默认关闭，不含他人未提交的 monitoring_platform 路由。
- 首次上线：镜像 tag `ops-ai:pre-dailymerge-20261218-105143`（回滚点镜像 `22e1dfff…`），源码备份 `/vol1/@appdata/ops/backups/src_pre_dailymerge_20261218-105143.tgz`，DB 备份 `ops_pre_dailymerge_20261218-105143.db`。部署后容器 healthy，健康检查 200，`include_security_daily` 列存在；`OPS_TIER_DISPATCHER` 未设置，应用内 `internal_dispatcher_enabled() == False`。
- 发现采集截断隐患并修补：`GENERATE_REPORT_CMD` 的 `ausearch -ts today` 加 `timeout 20`，避免卡死后工具超时输出被截断但仍以成功退出码返回残缺日报；相关 22 例测试通过。再次部署于 12:30:50，当前镜像 `f0dc6848…`，备份 tag `ops-ai:pre-dailymerge-20261218-123050`（指向首次合并版），源码/DB 备份同名 `123050`。
- OpenClaw：原 09:00 安全日报 cron（`19a2db20-1a86-4243-8065-b2b9443b8cbc`）通过鉴权 RPC 更新并回读确认：`15 2 * * *` / Asia/Shanghai，`enabled=true`，下次运行 2026-12-19 02:15 CST，payload 使用新工具 `ops.inspection.run_daily_vitals`，其余 4 条 cron 保留。技能目录 `/vol1/@appdata/trim.openclaw/openclaw/agents/main/agent/workshop-skills/ops-security-daily-report/` 的 `SKILL.md` 与 `fetch-report-html.py` 已更新为实际 live 路径和 wait_job/完整性校验流程（更新前已做临时备份，随后随 /tmp 临时文件清理）。
- 生产残留风险：`timeout 20` 仅限制等待时间，若 ausearch 超时仍可能产生不完整计数；需依赖新技能完整性校验拒绝发送不完整日报，后续可进一步显式输出采集状态/unknown。截至 12:50，部署后 `operation_jobs` 无新增内部 `inspection_tier` 或新工具任务；待 2026-12-19 09:00 验证首次外部触发与 job 结果、归档及完整性。
- dovo 库存新增（2026-12-18 12:48）：沿用 `dovo-civ` 约定（root/22/key_file `greathub_rsa_1778305474`/jump_host `tiaoban-new`/online），同一事务写入 8 台服务器与 4 个 `dovo-*` 分组。只增加库存与可部署分组，未改服务/环境/路由、未验证 SSH 连通性。写前 DB 备份宿主 `/vol1/@appdata/ops/backups/ops_pre_dovo_20261218-124811.db`（容器 `/data/ops.db.bak-pre-dovo-20261218-124811`）。

## 定时调整（2026-12-18 13:52 CST）

- 按用户要求将首次执行时间从 2026-12-19 02:15 调整为 09:00。OpenClaw cron `19a2db20-1a86-4243-8065-b2b9443b8cbc` 通过鉴权 RPC `cron.update` 更新，随后单独 `cron.list` 回读确认：`enabled=true`，表达式 `0 9 * * *` / `Asia/Shanghai`，`nextRunAtMs=1797642000000`（2026-12-19 09:00 CST），消息与描述均已改为 09:00，仍调用 `ops.inspection.run_daily_vitals`，其余 4 条 cron 未变。
- OPS 保存的 `inspection_tier_schedules` 中 `daily-vitals` 同步改为 `0 9 * * *` / `Asia/Shanghai`，`next_run_at=2026-12-19 01:00:00`（UTC，即 09:00 CST）；仅更新计划配置，`OPS_TIER_DISPATCHER` 仍未启用，由 OpenClaw 在 09:00 发起外部调用。
