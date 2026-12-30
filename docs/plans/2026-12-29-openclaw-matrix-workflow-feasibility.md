# OpenClaw × Matrix × OPS：自动化 Workflow 可行性方案

日期：2026-12-29　状态：方案评审稿（只读调研，未改业务代码、未运行测试、未操作生产）

## 1. 结论先行

**可行，但不应从零再造通用工作流引擎，也不能直接开启无人值守的多阶段发版或自动修复。**

OPS 已具备工作流最有价值的底层能力：冻结审批清单、一次性批准、生产二次确认、专用执行器、报告归档和审计。缺口主要是**跨步骤的持久化编排**、**真实结果对账**、**审批身份与目标隔离的收口**，以及 Matrix/OpenClaw 侧的可靠触发与回执。这些优先于画布/DSL。

推荐在 OPS 内加一层薄的持久化 **Workflow 控制面**，步骤只调用现有业务服务或已批准执行计划，不再实现第二套 SSH、发版、审批或回滚。优先做「每日巡检→验收归档→通知」只读闭环，然后做受控单阶段发版，最后才考虑建议性修复与自动处置。

| 场景 | 可行性 | 建议 |
| --- | --- | --- |
| 每日综合巡检、归档、结果通知 | 高，优先试点 | 复用采集链，补持久 Run、触发幂等、归档验收、通知重试 |
| Matrix 指令/附件驱动的单阶段发版 | 高，先补 P0 | 一次审批绑定一个冻结阶段；等待真实部署终态再推进/回报 |
| 多服务分批、灰度、自动回滚 | 中，后续 | 每阶段独立冻结与审批；失败停止，回滚另批，不自动补偿 |
| 巡检发现→自动修复 | 低，先草案 | 只做只读诊断、建议单、人工发起；不自动写生产 |
| 内核安装/重启/回滚自动串联 | 不建议首期纳入 | 保留专用高保障链路；最多调用只读评估或生成待批草稿 |

## 2. 范围与证据口径

- 仓库基线 **HEAD 0242d50**（2026-12-17），文档口径 OPS Command Center v2.1.8。调研时工作树有 16 个已跟踪修改文件、80 个未跟踪文件；既不能把 HEAD 当全部现状，也不能把工作树默认当生产代码。
- 较成熟且已跟踪：OpenClaw 经 MCP 调 OPS；单动作/计划审批、发布与巡检工具、Matrix 附件拉取。已提交不等于已核验线上配置；本轮不连接 NAS、不读取线上凭据、不跑测试。
- 未提交扩展：daily-vitals 合并安全日报、内核修复、监控平台接入。对应文档分别称「已部署 NAS」「仅代码与测试」「只读补充」，但相关改动/测试未跟踪，上线状态需发布审计，不能从存在源码推断已生效。
- 本文区分现状、静态风险、建议新建。建议的 API、表、策略均**尚未实现**。三份独立只读调研由主代理收口，并补核了审批上下文、目标校验、计划执行和任务代码；未做动态利用或全库安全审计。

## 3. 当前真实链路

### 3.1 角色边界

```text
OpenClaw（Agent、定时任务、技能、Matrix 渠道插件）     OPS（工具、审批、执行、任务、审计、报告）
  收/发 Matrix、调度、推理、组织回复    ← MCP JSON-RPC →   POST /api/v2/mcp
  附件与加密房间媒体可用                          Matrix 客户端只读拉取媒体，不负责发消息
```

- MCP 入口是 `POST /api/v2/mcp`，支持 Streamable HTTP JSON-RPC；点号内部工具名映射为下划线（如 `ops_matrix_pull_attachment`）。认证优先 Bearer tool token，也可用户会话；工具 token 带角色/scopes/allow_write/allow_prod 等。见 `app/api/tools.py:56-71,258-263`、`app/core/security.py:11-37`。
- **OPS 不发送 Matrix 消息。** `app/services/matrix_client.py:150-169,446-498` 等只有读事件、下载媒体、whoami/密钥查询，无发送接口。审批通知、结果与日报由 OpenClaw 收到 `reply_template` 后发。所以 Workflow 要保证最终送达，必须明确是 OpenClaw 可靠外发，还是新建 OPS 通知 outbox + 发送适配器。
- 常规路由与审批读系统 `message_routing`；存在用户通道绑定字段，但通用工具 token 构造不能假定已自动带入。具体安全边界见第 4 节。

### 3.2 两条 Matrix 路径

1. **Agent 主路径**：Matrix 插件收到消息/附件 → OpenClaw Agent 结合技能与定时任务推理 → 调 OPS MCP。OPS 的 Matrix 客户端使用其专用机器人配置拉附件/解密；OpenClaw 账号设备和 OPS 机器人不得混用 E2EE 状态。动态 access token 可用于普通拉取，但 E2EE 解密依赖 OPS 侧固定设备/密钥。
2. **OPS 附件直通**：`ops.matrix.scan_media_events`（只读）→ `ops.matrix.pull_attachment`（下载入文件中心）或 `POST /api/v2/matrix/deploy`/`POST /api/deploy` → 下载（可能解密）→ 保存包 → 排队发布。后一入口有自身鉴权，却绕过消息级统一计划审批。Workflow 应优先使用「MATRIX_PULL→RELEASE」同计划，不让 Agent 直接调用旧 HTTP 发版绕过审批；普通文件入文件中心也不等于能发布，仍须检查包类型、来源、摘要。

证据：`app/services/tool_adapters/matrix_tools.py:287-630`、`app/api/matrix.py:215-394`、`docs/matrix-deploy-integration.md`。

### 3.3 审批与发版：计划成功不等于部署成功

```text
Matrix 指令/附件 → 只读路由/匹配/扫描 → ops.approval.prepare_plan
  冻结 manifest、计算 digest、生成一次性短语 → Agent 发 reply_template → 人批准
→ ops.approval.execute_plan：原子 consume，按已声明步骤执行
   → 异步 OperationJob + PlanExecutor
       → MATRIX_PULL / FILE_UPLOAD / SERVICE_CONTROL 等实际动作
       → RELEASE / ROLLBACK：创建并排队 Deployment/DeployTask 后立即成功
   → 部署 worker 执行真实变更、健康检查、写最终部署结果
```

- `prepare_plan` 冻结消息上下文、系统/服务/环境、目标、有序步骤、参数、策略、路由版本等，重算 digest；同 digest PENDING 计划复用；短语一次性、限时、存哈希，消费带条件更新；生产适用固定确认从句。见 `app/services/execution_plan.py:363-495,532-697`、`app/services/tool_adapters/approval_tools.py:2548-2648,3031-3136`。
- 步骤类型在 `plan_executor.py:551-567`：`SERVICE_CONTROL、HEALTH_CHECK、RELEASE、ROLLBACK、DML、PACKAGE_CLEANUP、FILE_UPLOAD、MATRIX_PULL`，以及内核扩展。附件/上传有依赖回填、包名/摘要/大小冻结规则；同名新文件绝不能被当旧制品。
- **重要边界**：`RELEASE`/`ROLLBACK` 步骤成功仅表示工单已受理入队，真实执行是另一个部署 worker；PlanExecutor 不等待、不把最终部署失败回写计划步骤。见 `app/services/approval_executor.py:607-809`。「计划 SUCCEEDED」不能直接说成「部署成功」，也不能当下一批健康门禁。
- 回滚需单独计划/审批；只有原部署成功、存在安全回滚脚本/方案和预检通过等才可执行。通用计划失败不自动补偿；内核独立审批、禁止临时自审批和请求人自批，且严格失败即停。不能把普通步骤与内核步骤混入同一种自动重试策略。
- 旧本地包直发 `deploy_tools.py`（ToolPlan + confirm_text）与 ExecutionPlan 并行，规则和执行锁不同。Workflow 不应新增第三条写路径，优先统一到 ExecutionPlan/专用执行器，旧路径保留范围宜收敛并标弃用。

### 3.4 巡检、日报与外部调度

- `run_daily_vitals` 读取 `daily-vitals` 计划，要求传入统一任务 `ctx.job_id`；每台复用同一 SSH 会话，完成后在同会话采安全日报，批次聚合归档 Markdown/HTML 并返回摘要/归档。`run_security_daily` 兼容保留。见 `inspection_tools.py:724-886`、`inspection_tier_dispatcher.py`、`security_daily.py`、`docs/plans/2026-12-17-daily-vitals-security-daily-merge.md`。
- OPS 内部 tier dispatcher 默认关闭（`OPS_TIER_DISPATCHER` 非真不启动）；外部 OpenClaw 定时调用 OPS 工具。引入 Workflow 后不能同时保留未协调的双调度，否则重复采集。
- 输出包括 InspectionRun/问题、SecurityDailyReport/Risk、报告中心。安全日报风险按日期覆盖生成，但重复触发巡检可能新建 run；「每天一次采集」和「只发一条通知」是不同幂等范围。
- 安全日报单项失败可能只记入 run.metadata 而 run 状态不变；归档部分路径失败不抛；`get_heartbeat_ops` 仅摘要且靠 Agent 拉取。故任务成功不足以证明完整日报已归档送达。
- 监控平台仅只读补充；不能替代 DISK/PROCESS_PORT/SERVICE/BACKUP 等 SSH 巡检，也不自动告警处置。

### 3.5 现有可复用原语

| 能力 | 现状 | Workflow 用法 |
| --- | --- | --- |
| 模板/提示词 | WorkflowTemplateSetting 是导入导出配置模板；旧 inspection/db prompt | 不是执行引擎，不硬改造成运行表 |
| 单动作/计划审批 | AiActionApproval、ExecutionPlan；冻结、过期、批准、审计 | 复用门禁，不复制短码规则/UI |
| 多步骤执行 | PlanExecutor 声明顺序、依赖、部分失败、终态 | 执行已批计划；不等于跨天持久工作流 |
| 统一任务 | OperationJob 表与任务中心 | 作为操作记录；当前线程模型不足作可靠队列 |
| 发版/回滚 | 专用业务执行、健康检查、部署 worker | 复用；补真实终态对账与跨进程互斥 |
| 巡检归档 | 批量 SSH、报告、风险表、报告中心 | 复用采集；外层验收与幂等需要新增 |
| 内核 | 主机锁、窗口、重启前后健康、独立审批 | 专用高保障，不作为通用自动修复试验田 |
| 持久恢复/取消/可靠通知 | 未形成统一机制 | 新建控制面、Outbox |

## 4. 主要缺口和风险（按优先级）

### P0：大范围启用前必须收口

1. **普通计划审批依赖可信调用方。** `approval_execute_plan` 直接取入参 `message_context`/sender/房间/事件 ID 交 consume；OPS 不回查 Matrix 事件签名或真实发送者。`prepare_plan` 又会把一次性短语返回给调用方。若同一身份可自行 prepare 与 execute 并自报审批人，普通计划职责分离不成立；内核另有独立审批断言，不能外推到全部计划。**建议**：将审批事件接入与执行权限拆开；OPS 经可信通道/服务端验证事件后记录批准；worker 只领已批计划，不拥有代替人批准的能力。证据 `approval_tools.py:3001-3073` 及 prepare 回执。
2. **计划级环境校验与步骤级 targets 存在静态缝隙。** `approval_prepare_plan` 仅把顶层 `targets`（内核再合并内核目标）传 `prepare`，普通步骤可各自在 `parameters.targets` 携带目标；`validate_targets_in_environment` 只检查传入的 targets，而执行器读取每步目标。故步骤只填自有 targets 时可能未纳入统一硬闸。本轮未做动态复现/完整穷尽，列为**启用自动化前必须写回归并封堵的高风险点**。见 `approval_tools.py:1400-1431,2629-2641`、`execution_plan.py:316-350,420-422,658-672`。同时步骤类型应字典白名单、校验 handler、依赖无环/顺序，不依赖 prompt 自律。
3. **无可靠 single owner/恢复。** `job_service.py:194-286` 是 `threading.Thread(daemon=True)`，先查状态后改 running，无持久领取、租约、心跳回收；`plan_executor.py:577-619` 无行锁/ownership，遇 RUNNING 残留步骤只能判失败；部署 worker 也无租约；发版锁是进程内存锁，跨进程不互斥。**建议** 新 Workflow 用数据库原子领取 + lease/heartbeat + fencing token；业务副作用派发前持久化幂等键。不能仅开多 worker 假装高可用。
4. **外部效果必须对账而非盲重试。** 建立 Step→OperationJob/ExecutionPlan→Deployment/归档 的关联与查询；PlanExecutor 成功只推进到 WAITING_EXTERNAL，以真实部署终态和验证决定成败。派发后进程崩溃且结果未知 → UNKNOWN 查询/人工裁决；上传、发布、回滚、重启等不可盲目重放。
5. **敏感数据边界。** Matrix 工具把 homeserver/access_token 作为入参；参数是否进入审计/日志尚未全部确认，应按可能暴露处理。Workflow 输入、输出、重试、通知只使用 secret reference/服务端固定配置；access token、SSH 密码、API key、恢复密钥不入库入日志；审计字段白名单脱敏。

### P1：可靠性与体验

- 取消只有有限实现：可 reject 待审单；旧取消部署接口不构成通用取消。Workflow 取消只阻止未派发步骤/新重试，已开始的写需等真实终态对账，不可宣称撤销副作用。
- `max_retries` 只是策略字段，PlanExecutor 未按它实现通用重试；读可限额重试，写仅在确有幂等键/可验证时重试。
- OpenClaw 侧历史出现重复/延迟回执、心跳噪声；OPS 无出站 Outbox。需入站去重、出站业务事件键去重、回执收敛。审批、部署受理、最终部署结果、通知送达是不同事实。
- 监控平台、合并日报、内核修复等扩展先纳入已提交基线、可回滚灰度与回归；本方案不把未验证扩展当自动修复依据。

## 5. 推荐目标：薄控制面 + 既有执行面

```text
Matrix / OpenClaw 定时任务 / OPS 管理页
         │ 命令、附件、审批事件（可信适配器）
         ▼
 Workflow 控制面（新建）：版本、Run、Step、门禁、等待、取消、Outbox
     │ 合法门禁/查询                    │ 派发稳定命令（幂等键）
     ▼                                  ▼
 现有 Approval/Plan → 现有业务执行：巡检、附件入库、发布、回滚、内核专用执行器
                          └ OperationJob / DeployTask / 专用锁
         ◀── 实际终态、部署结果、归档信息、指标、审计
```

1. **一个权威编排状态**：Run/Step 决定下一步；现有审批/领域执行器决定合法性与实际动作，不复制业务状态真相。
2. **一阶段一冻结审批**：初始批准不能覆盖新目标、新附件、新脚本、新环境。换包/换机/换参数重新 prepare；暂停恢复不延期旧短码。
3. **至少一次派发 + 幂等效果 + 对账**，不承诺端到端 exactly-once。状态不明宁停勿重放。
4. **OpenClaw 保留入口/对话层**；OPS 是 Workflow 事实来源。首期不搞两个系统各存一份工作流状态。
5. **风险递增开通**：只读/通知 → 人审单阶段写 → 多阶段人审；自动补偿/自愈不随首期上线。

### 5.1 最小新增数据模型（建议，未实现）

| 实体 | 关键字段/约束 | 作用 |
| --- | --- | --- |
| workflow_definitions | key、version、schema、enabled；(key,version) 唯一 | 不可变版本，不改运行中实例 |
| workflow_runs | id、definition key/version、trigger_type、idempotency_key UNIQUE、request_actor、input/digest、status、current_step、cancel_requested、timestamps | 一次业务执行主体 |
| workflow_step_runs | run_id、step_key、type、status、attempt/max、available_at、lease owner/until、fencing_token、external_kind/id、input_digest、output/error；派发幂等键唯一 | 可恢复步骤；一个 Run 可多处引用既有 job |
| workflow_gates | run_id、step_key、gate_type、approval_id/plan_id、required_role、state、expires_at | 只引用现有审批/计划，不复制短码或审批策略 |
| workflow_outbox | event_key UNIQUE、destination、payload_ref、status、next_attempt、sent_ref | 可靠去重通知；凭据不入 payload |
| inbound_events | source/account/event_id/payload digest、received_at | 入站幂等；可复用/关联现有 ingress |

不把 `WorkflowTemplateSetting` 强改造成运行表，也不把 Run 等同 OperationJob：任务中心继续显示实际作业，新页面/API 展示跨步骤端到端时间线。

### 5.2 状态、重试与取消

- Run：`PENDING → RUNNING → WAITING_APPROVAL / WAITING_EXTERNAL → RUNNING → SUCCEEDED`；错误终态 `FAILED/PARTIAL`；审批拒绝/到期 `REJECTED/EXPIRED`；另可 `CANCELLING/CANCELLED`。必需步骤或验收失败不能标成功。
- Step：`PENDING → RUNNING → WAITING_EXTERNAL → SUCCEEDED`；可重试 `RETRY_WAIT`；失败 `FAILED`；结果不明 `UNKNOWN`。状态/时间/外部引用持久化，worker lease 到期才允许接管。
- 领取和写回用 `WHERE lease_owner=? AND fencing_token=?` 条件更新；旧 worker 苏醒不可提交。重启扫描 `retry_wait/到期 lease`；新副作用派发前登记幂等键，无法保证的用状态查询补账。
- 重试：只读指数退避且有上限；有自然业务键的幂等动作可重派同一键；非幂等写不自动重试。重试必须仍满足原批准范围/时间/策略，不得因重试擅自更换参数或延期审批。
- 取消协作式：停止新派发和重试，不向已发外部任务发送虚假「未发生」；等真实终态/对账，明确保留已完成步骤副作用，必要时人工走补偿审批。
- 审批拒/过期：Run 不继续；已成功的前序阶段仍留结果，不能自动回滚也不需要抹掉审计。

## 6. 分层场景落地

### 6.1 M1：每日巡检→日报→通知（首选试点）

初期保留 OpenClaw 09:00 触发，不打开 OPS 内置 dispatcher；用新 Workflow API 或薄封装登记 Run，以 `(workflow_key,version,schedule_slot)` 为业务幂等键，重复回调返回同一 run。人工补跑为新 Run，记录 `rerun_of + actor + reason`，不能覆盖自动日期键。

1. **受理**：校验日期/时区/触发身份，落库入站键。
2. **采集**：复用 `run_daily_vitals` + OperationJob；持久记录 job/run 关系，以事件或轮询唤醒，不依赖一次长连接持有状态。
3. **验收**：核对任务真实终态、成功/跳过数量、日报摘要及报告中心 Markdown/HTML 可取得。归档失败/不完整禁止发「完整成功」，只在幂等范围内补归档或置验收失败。
4. **通知**：Outbox 以 `run_id + report_revision` 去重。首期由 OpenClaw 发；长期用 OPS 专用发送适配器，免让推理决定是否重发。通知失败只重试通知，绝不重跑巡检。
5. **收口**：采集/归档成功后，投递独立状态；全部必需完成且发送 confirmed 才 SUCCEEDED，否则 `PARTIAL/DELIVERY_FAILED` 可续传。

验收：同日重复触发只有一个业务 Run/一轮采集；归档不全不会报成功；worker 重启能续等同 job；Matrix 断网只积压通知；人工重跑留痕且不与自动区分。

### 6.2 M2：Matrix 指令/附件驱动的受控发版

```text
事件唯一键 → 路由得候选系统/服务/环境（建议非授权）
→ 拉取/绑定实际制品字节 sha256 + 来源事件 → 规范化目标与预检
→ 冻结单阶段计划 → WAIT_APPROVAL → 真实人批准
→ execute_plan → 只确认受理 → WAIT_EXTERNAL 查真实部署终态
→ 验证通过 → 一条最终回执；失败/未知/超时 → 停止、告知、人工决定新计划或回滚
```

- **制品与输入一致性**：编辑、重投、同名新附件不能复用旧批准；绑定 room/account/事件/实际摘要。扫描与拉取窗口/limit/消息类型口径要一致并测试。路由和 Agent 推理不是环境授权，服务端仍需校验目标归属。
- **先做单阶段**：限定一个环境、一个定义明确的发布单元；多服务可在一个已审计划内，但部分成功/失败不自动进下一批。多阶段后续建模为 Stage 独立制品/目标/验收/批准。
- **成功口径**：PlanExecutor 成功仅代表步骤执行到入队；Workflow 必须关联真实 Deployment/DeployTask/服务控制/回滚终态与验证参数。部署取消、部分失败、超时均反映最终 Run/回执，不能把「已受理」或「计划成功」写成「上线成功」。
- **灰度/多阶段**：第一环境人审→验证→下一环境重新冻结、新审批；首阶段批准不自动覆盖生产。初期不自动金丝雀决策，验收证据不足就停。
- **失败与回滚**：不自动重派未知效果，不自动补偿；可生成关联原部署的回滚建议/草稿，仍需独立审批和专用回滚执行。健康门禁失败先阻断后续并通知，不假称已恢复。
- **路径收敛**：旧本地包直发、旧 HTTP Matrix deploy 与计划链路并存造成两套确认/锁语义；Workflow 只接 ExecutionPlan，其余限定人工/迁移期，不宣传所有路径已统一。

### 6.3 M3：巡检风险→修复建议（先辅助，不自动写）

风险记录补建议动作、目标、负责人、严重度、验证条件；Workflow 只读评估→生成建议/草案推给授权人→人工明确发起→复用现有单动作/计划审批和专用执行器。诊断失败不能伪造修复。监控只读补充不改巡检/风险，不得因为平台显示内存高就直接重启生产。

内核已有主机锁、窗口、磁盘/DKMS/apt等预检、重启前服务清单与 `drain_confirmed_by`、重启后健康、独立回滚审批；docs 自述仅代码测试未生产执行。保留这些更严格边界，不可被通用工作流绕过；内核动作可保留独立专用入口，暂不自动串联跨主机重启。

## 7. 权限、审计与运营

- **职责分离**：触发/通道适配器、Workflow worker、人类审批、观察者分身份。worker 可领取已批执行但不能创建人类批准。审批验证真实通道身份/来源事件，不能只信调用参数。普通环境临时自审批适用边界另审，生产/内核严格。
- **资源授权**：目标/环境/服务在 prepare/execute 两次按冻结清单复核；步骤级、嵌套参数、默认目标、运行时发现的每台都不能绕闸。动作类型版本化 schema/枚举校验；禁止审批后追加未声明步骤或改变依赖。
- **审计**：记录 actor、run_id、step_key、审批 ID/manifest digest、外部 deployment/job/report ID、每次尝试/原因/终态，与现有 tool_call/audit/deploy logs 可关联。输出过滤 secret，notification payload 用引用不带 token。
- **可运营**：建议受权 API `workflow.start/get/list/cancel`（只提案）、人工重跑独立权限；管理页看等待点、审批人、下一重试、真实部署进度、最后错误。指标：旧等待、租约接管、UNKNOWN、通知积压、重复触发、每阶段成功率；告警不放敏感内容。
- **上线治理**：先把内核/合并/审批等未提交改动分成独立变更，完成回归和幂等迁移。Workflow 按工作流类型/环境开关灰度，先 dry-run/只读；能一键暂停新运行、处理未派发步骤，历史与已发动作不假装消失。测试覆盖重复事件、双 worker、各崩溃点、审批到期/身份不实、越界目标、部分部署、回滚失败、Matrix/归档失败。

## 8. 分阶段交付与待确认决策

| 阶段 | 内容 | 规模判断 | 进入下一阶段条件 |
| --- | --- | --- | --- |
| P0 基础 | 审批身份/权限拆开；目标校验统一；脱敏；提交基线并回归 | M | 安全用例独立复现通过，不能靠提示词 |
| M1 日报闭环 | Run/Step 持久化、原子领取/租约、结果对账、Outbox，接现有巡检 | M | 多调度周期无重复采集、无假成功、故障可续跑/对账 |
| M2 单阶段发版 | 制品冻结、审批门禁、等待真实部署终态、收敛回执 | L | 演练重复回执/超时/部分失败后再灰度生产 |
| M3 多阶段/处置 | 独立阶段审批、补偿人工化；先建议后有限自愈 | L+ | 单阶段稳定，幂等/回滚证据齐备，逐类授权 |

建议首期仅 P0+M1，保留 OpenClaw 入口与外发、OPS 运行/审批事实。不必马上引入高可用外部编排集群。Temporal 等可借鉴持久执行/定时器；若未来明确要求多实例、长周期、高吞吐，再评估以它做调度、OPS 做受控 activity；当前瓶颈是权限与领域语义而非缺画布。

待确认：① M1 后是否只先做单阶段生产发版；② 回滚是否坚持独立人工审批（建议是）；③ 若 Workflow 自行调度，必须停用同一外部 cron，谁作为唯一调度方；④ 是否多实例部署；⑤ 首批服务/环境/角色。未确认不扩大自动写权限，本方案未实施或变更生产。

## 9. 主要证据索引（工作区相对路径）

- MCP/安全：`app/api/tools.py:56-71,258-263,1248-1423`；`app/core/security.py:11-37`；`app/services/tool_token.py:415-425`。
- Matrix：`app/api/matrix.py:215-394`；`app/services/tool_adapters/matrix_tools.py:287-630`；`app/services/matrix_client.py:150-169,446-498`；`docs/matrix-deploy-integration.md`。
- 审批/计划：`app/services/tool_adapters/approval_tools.py:1326-1433,2548-2648,3001-3136`；`app/services/execution_plan.py:121-153,316-350,363-495,532-697`；`app/services/action_approval.py`；`docs/plans/2026-08-06-message-execution-plan-design.md`。
- 执行/队列：`app/services/plan_executor.py:551-809`；`app/services/job_service.py:194-319`；`app/services/plan_execution_worker.py`；`app/services/approval_executor.py:607-809`；`app/core/deploy_lock.py`。
- 巡检：`app/services/tool_adapters/inspection_tools.py:632-886`；`app/services/inspection_center.py:4667-4713`；`app/services/security_daily.py:661-750`；`app/main.py:155-189`；`docs/plans/2026-12-17-daily-vitals-security-daily-merge.md`。
- 未提交扩展：`docs/kernel-remediation.md`、`docs/monitoring-platform-integration.md`；相关源码/测试未跟踪，上线需另审。
