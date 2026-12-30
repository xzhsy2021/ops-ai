# Workflow 自动化引擎实施说明（daily-vitals v1）

> 状态：已实现并通过本地测试；**未部署生产**。首期保留 OpenClaw 09:00 触发与 Matrix 投递职责，OPS 只提供持久化控制面、验收与 Outbox，不直接向 Matrix 发消息。

## 1. 架构

```
OpenClaw 09:00 ──(可选) HTTP /api/v2/workflows/daily-vitals/runs 或 tool ops.workflow.start_daily_vitals
                              │
                              ▼
                     WorkflowRun (持久化)
                              │ worker tick（OPS 内置线程，默认 5s）
      ┌───────────────────────┼────────────────────────┐
      ▼                       ▼                        ▼
 collect 步骤            accept 步骤              notify 步骤
 (复用 job_service/      (校验 ReportArtifact:     (写 WorkflowOutbox,
  ops.inspection.         md+html 存在/非空/         destination=openclaw_matrix,
  run_daily_vitals)       size/sha256/日期/ready)    event_key=run:notify:1)
      │                       │                        │
      ▼                       ▼                        ▼
 OperationJob           workflow_step_runs      WorkflowOutbox
                                                  │ claim(返回一次性 lease_token)
                                                  ▼
                                            OpenClaw 外发 Matrix
                                                  │ ack(external_ref) / fail(retryable)
                                                  ▼
                                              运行终态判定
```

- **执行器不直连外部**：collect 通过 tool_registry / job_service 排队执行既有每日巡检；通知只落 Outbox，由 OpenClaw 消费后向 Matrix 发送。
- **与内置 tier dispatcher 互斥**：保留 OpenClaw 09:00 触发时，不同时开启 OPS 内置的 daily-vitals tier 调度，避免同一日期双跑（Workflow 自带幂等键兜底，但首期仍按可行性方案保留单一触发源）。

## 2. 数据模型（app/db/models.py）

| 表 | 用途 | 关键字段 |
| --- | --- | --- |
| `workflow_definitions` | 不可变工作流定义 | `workflow_key`+`version` 唯一，`digest` 校验定义变更；daily-vitals v1 内置于 `workflow_engine.BUILTIN_DEFINITION` |
| `workflow_runs` | 运行实例 | `idempotency_key` 唯一；`status` ∈ PENDING / RUNNING / WAITING_EXTERNAL / CANCELLING / SUCCEEDED / FAILED / PARTIAL / CANCELLED；`rerun_of`+`reason` 记录补跑 |
| `workflow_step_runs` | 步骤（run+step_key 唯一） | `fencing_token`、`lease_owner`、`lease_expires_at`、`attempt`/`max_attempts`、`external_kind`/`external_id`、`input_digest` |
| `workflow_outbox` | 待投递通知 | `event_key` 唯一（幂等去重）；`status` PENDING / IN_FLIGHT / DELIVERED / FAILED / CANCELLED；`attempts`/`max_attempts`；`lease_token_hash` 只存 SHA-256，明文 token 仅 claim 时返回一次 |

## 3. daily-vitals v1 步骤

| 步骤 | 类型 | 行为 | max_attempts |
| --- | --- | --- | --- |
| `collect` | tool_job | 先落库 WAITING_EXTERNAL，再调度 `ops.inspection.run_daily_vitals`；job_id 由 step idempotency_key 的 SHA-256 前 30 位派生（'wf'+hex），重复调度收敛到同一任务；完成后校验 ok、ok_count>0、failed_count=0、report_date、archive | 1 |
| `accept` | verify_archive | 校验 md 与 html 两个 ReportArtifact：文件存在且非空、size 与 sha256 匹配、target_id==report_date、status=='ready'、format 正确；任一不符即失败 | 1 |
| `notify` | outbox | 按 run_id+step 写 Outbox（event_key=`{run.id}:notify:1`），run 进入 WAITING_EXTERNAL，等 ack 后 SUCCEEDED；fail 重试按退避回到 PENDING，耗尽后 Outbox FAILED、run PARTIAL | 5 |

## 4. 幂等、租约、fencing 与取消

- **启动幂等**：auto 触发使用确定性键 `daily-vitals:v1:auto:<report_date>`；manual/tool/api 未给 key 时生成唯一键；相同 `idempotency_key` 复用已有运行（`created=false`）；跨 case 冲突返回 `IDEMPOTENCY_CONFLICT` (409)。`rerun_of` 必须指向既有 daily-vitals 运行且 `reason` 非空，否则 `RERUN_NOT_FOUND`/`RERUN_INVALID`/`REASON_REQUIRED`。`report_date` 严格 `YYYY-MM-DD`，否则 `INVALID_REPORT_DATE` (400)。
- **原子领取与 fencing**：`_claim_step` 以带条件的 UPDATE 抢占步骤并递增 `fencing_token`；后续状态写入必须同时匹配 `fencing_token`+`worker_id`，旧 worker 的迟到写被静默拒绝，避免脑裂覆盖。
- **租约**：步骤 run 租约默认 60s；过期后其他 worker 可重新领取继续处理（WAITING_EXTERNAL 期间对外部任务只轮询、不改写副作用）。
- **协作式取消**：`request_cancel` 置 run 为 CANCELLING；未派发步骤与未发送 Outbox 直接取消，已派发的采集 job / 已租约 Outbox 不撤销，等真实终态后 run 记 CANCELLED。取消不撤销已发生的副作用（符合可行性方案）。

## 5. Outbox 消费协议（OpenClaw 必读）

1. `POST /api/v2/workflows/outbox/claim`（或工具 `ops.workflow.claim_outbox`），body：`{"destination":"openclaw_matrix","lease_seconds":300,"limit":1}`。只返回 PENDING 且到期、或 IN_FLIGHT 且租约过期的记录；每条返回**一次性明文 `lease_token`**，DB 只存其 SHA-256。
2. 使用该 token 调用 `POST /api/v2/workflows/outbox/{outbox_id}/ack`，body：`{"lease_token":"...","external_ref":"<Matrix event_id>"}`；或 `/fail`，body：`{"lease_token":"...","error":"...","retryable":true}`。
3. 错误 token、过期租约、重复 ack、在非 IN_FLIGHT 状态操作分别返回 `OUTBOX_LEASE_INVALID` / `OUTBOX_LEASE_EXPIRED` / `OUTBOX_ALREADY_DELIVERED` / `OUTBOX_STATE_INVALID` (409)；冲突返回 `OUTBOX_CONFLICT` (409)。`fail` 且 `retryable=true` 时按 `30 * 2^(attempt-1)` 秒退避（上限 3600s）回到 PENDING；`attempts >= max_attempts(5)` 或 `retryable=false` 置 FAILED，run 记 PARTIAL。
4. 租约过期由 tick 的 `_expire_outbox_leases` 回收为 PENDING（或次数耗尽置 FAILED），无需消费者手动释放。

## 6. API（app/api/workflows.py，prefix `/api/v2/workflows`）

| 方法 | 路径 | 权限 | 说明 |
| --- | --- | --- | --- |
| GET | `/definitions` | require_auth | 列工作流定义 |
| GET | `/runs` | require_auth | 按 status/workflow_key 分页 |
| POST | `/daily-vitals/runs` | require_operator | 启动/幂等复用；body report_date/idempotency_key/rerun_of/reason |
| GET | `/runs/{run_id}` | require_auth | 运行详情（含步骤），不存在 404 |
| POST | `/runs/{run_id}/cancel` | require_operator | 协作式取消，可带 reason |
| GET | `/outbox` | require_auth | 按 status/destination/run_id 分页 |
| POST | `/outbox/claim` | require_operator | 原子领取，返回一次性 lease_token |
| POST | `/outbox/{outbox_id}/ack` | require_operator | 确认送达 |
| POST | `/outbox/{outbox_id}/fail` | require_operator | 上报失败（可重试/不可重试） |

写操作与 outbox claim/ack/fail 均写审计日志（`audit(...)`）：`workflow.start_daily_vitals`、`workflow.cancel_run`、`workflow.outbox_ack`、`workflow.outbox_fail`。错误统一返回 `{"detail":{"code": "...","message":"..."}}`。

## 7. MCP / OpenClaw 工具（app/services/tool_adapters/workflow_tools.py）

已注册 7 个工具到 `tool_registry.ensure_builtin_registered()`：

| 工具 | risk / write | scopes | 说明 |
| --- | --- | --- | --- |
| `ops.workflow.start_daily_vitals` | medium / write | ops:read, ops:write | 启动或幂等复用；需 `confirm_text='CONFIRM ops.workflow.start_daily_vitals'` |
| `ops.workflow.get_run` | low / read | ops:read | 查询单个运行 |
| `ops.workflow.list_runs` | low / read | ops:read | 列表 |
| `ops.workflow.cancel_run` | medium / write | ops:read, ops:write | 取消；确认短语 `CONFIRM ops.workflow.cancel_run` |
| `ops.workflow.claim_outbox` | medium / write | ops:read, ops:write | 领取；确认短语 `CONFIRM ops.workflow.claim_outbox` |
| `ops.workflow.ack_outbox` | medium / write | ops:read, ops:write | 确认送达；确认短语 `CONFIRM ops.workflow.ack_outbox` |
| `ops.workflow.fail_outbox` | medium / write | ops:read, ops:write | 失败重试/终止；确认短语 `CONFIRM ops.workflow.fail_outbox` |

所有写工具均 `requires_confirmation=True`、`ai_callable=True`、`ai_auto_callable=False`；未带正确确认短语由 `enforce_risk_policy` 拒绝（HTTP 428 `CONFIRMATION_REQUIRED`，`expected_confirm_text` 给出应填短语）。tool_token 调用仍受 `enforce_tool_policy` 的 scope 与 allow_write 约束。

## 8. 开关与灰度

| 环境变量 | 默认 | 说明 |
| --- | --- | --- |
| `OPS_WORKFLOW_WORKER_ENABLED` | `1`（开） | `main.py` lifespan 据此启动/停止内置 workflow worker 线程。**灰度上线前建议在目标实例设 0，确认数据表/接口后再放开** |
| `OPS_WORKFLOW_WORKER_INTERVAL_SECONDS` | `5` | worker 轮询间隔，clamp 0.2~300s |

- 上线顺序：备份数据库 → 发布代码（`init_db()` 会自动创建四张新 workflow 表，lifespan 幂等写入内置 `daily-vitals` v1 定义，`/definitions` 首次启动后即可查到）→ 保持 worker 关闭验证只读接口与定义 → 单实例开启 worker 观察一次 `daily-vitals` 自动/手动运行 → 再把 OpenClaw 的 09:00 触发切到 `/api/v2/workflows/daily-vitals/runs`，其通知消费从"直接生成消息"改为"claim → 发 Matrix → ack/fail"。灰度期间不要同时启用旧 tier dispatcher。
- 回滚：关闭 `OPS_WORKFLOW_WORKER_ENABLED=0` 并恢复 OpenClaw 原触发/发送逻辑；已落库的 Workflow 数据保留，不会影响既有 execution-plan/巡检表。

## 9. P0 安全收口（已落地于执行计划链路，app/services/execution_plan.py）

- **动作类型白名单**：`SUPPORTED_ACTION_TYPES` 与 `plan_executor.STEP_HANDLERS` 同集合；未知 `action_type` 在 `_normalize_steps` 建单期即拒绝（`PlanValidationError`）。
- **DAG 校验**：`dependencies` 必须为非空字符串数组、无重复、不能自依赖、引用必须存在，Kahn 拓扑排序检测环。
- **步骤级 targets 并集门禁**：`_step_declared_targets` 递归收集 `parameters` 任意嵌套的 `targets`，`collect_step_targets` 求 计划级 ∪ 全部步骤级 targets；`prepare` 与 `consume`(execute) 均以并集调用 `validate_targets_in_environment`，任一步骤目标越界即整体拒绝（`EnvironmentTargetViolation`）。
- **内核步骤审批收紧**：含 `KERNEL_*`/重启等内核动作类型的计划禁止临时自审批授权（`temporary_grant_id`），且请求人不能自批，必须独立审批人批准（`consume` 中校验）。

## 10. 测试与验收

本地命令（Windows，仓库根 `D:/code/ops-ai`）：

```
./venv/Scripts/python.exe -m pytest tests/test_workflow_engine.py tests/test_workflow_api.py \
  tests/test_step_targets_gate.py tests/test_plan_executor.py tests/test_step_targets_resolution.py \
  tests/test_execution_plan_tools_contract.py -q
```

当前结果：61 passed（engine 11、api 10、P0/执行计划 40）。另有 `tests/test_execution_plan_service.py`/`_migration`/`_api.py` 28 passed 未变。

| 验收项 | 覆盖测试 |
| --- | --- |
| 幂等启动、补跑原因、日期校验 | test_workflow_engine.py |
| fencing 抢占用、租约过期、取消等待真实终态 | test_workflow_engine.py |
| collect 调度+accept 归档校验、篡改/日期不符拒绝 | test_workflow_engine.py |
| Outbox claim/ack 一次性 token、重放保护、失败退避与耗尽 | test_workflow_engine.py、test_workflow_api.py |
| 全链路 tick 端到端 | test_workflow_engine.py |
| API 鉴权（只读禁止变更）、错误码、审计日志 | test_workflow_api.py |
| 7 个工具 risk/scope/确认短语、缺确认短语 428 | test_workflow_api.py、test_execution_plan_tools_contract.py |
| P0 白名单/DAG/目标并集/内核审批 | test_step_targets_gate.py、test_step_targets_resolution.py、test_plan_executor.py |

## 11. 已知限制与后续

- 未实现 `workflow_gates`（条件门禁），daily-vitals v1 步骤固定线性。
- 未接真实 Matrix 发送适配器：OPS 只写 Outbox，OpenClaw 必须按第 5 节改为 claim/ack/fail；迟到 ack 依赖 token 过期拒绝，需保证租约时长覆盖发送耗时（默认 300s）。
- `workflow_outbox` 只按 `event_key` 去重（当前为 run_id:notify:1）；若未来一个运行需多次通知，需按 report_revision 扩展 event_key。
- 内置 worker 为单进程线程；多实例部署时由 fencing_token 保证正确性，但会增加空轮询开销，后续可改为独立 worker 进程。
- 未改动 OpenClaw / Matrix 侧代码，也未部署或切换生产配置。
