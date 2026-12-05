# 房间回执唯一纪律 + 回执目标补全（2026-09-28）

## 现象（用户反馈）

一次触发（Matrix 房间 `!LZmupTKKHXJwRvomBE:hubtel.xyz`，计划 `c3ec57e7c29940a4b6f6e7474fffc161`，
服务 `transaction` / 系统 `crypto-trader` / 环境 `test`，14:03 北京时间）后，房间出现**两条**消息：

1. OPS 固定回执（`reply_template` 原文）：`OPS 审批执行计划已创建，当前状态：PENDING_APPROVAL` + 计划 ID /
   确认短语 / 指定审批人 / 服务 / 系统 / 环境 / 步骤 / 有效期至 + ```text 批准 …```；
2. Agent 自组的第二条：`已按 service-update 权威流程建好审批计划并发出回执…` + 计划 ID / 确认短语 /
   服务 / 系统 / 环境 / **目标机** / **步骤参数 `control_action=update, env={"TRANSACTION_TRACE":"false"},
   compose_args=["--no-deps"]`** / 有效期至 + 关键点说明。

即用户所述「又回退到全部返回了，未按照要求返回」——回到 2bf8b76「回执收敛」之前的旧症状。

## 证据（NAS `tool_call_logs`，UTC）

```text
06:02:56 ops.integration.get_context_pack        pack_revision=5845c096…
06:02:57 ops.integration.get_flow_guide          {"flow_id": "service-update"}
06:03:13 ops.routing.resolve_message_target      ticket_ref=ref:2RlQgPtYA_i5TRdNSQzAqA
06:03:25 ops.approval.prepare_plan               响应含 steps[0].approval_details（targets/env/compose_args）
                                                 + reply_template + next_step
```

第二条消息的字段与 `prepare_plan` 响应**逐项对应**（plan_id/short_code/system_name/service_name/
environment/steps[0].approval_details.{targets,control_action,env,compose_args}/expires_at）→ Agent 把结构化
响应重新组织成了房间消息。

## 根因（三处，互补）

1. **纪律只写在工具响应的 `next_step` 里**（「把 reply_template 原样发到房间——这是唯一需要播报的消息」），
   而 Agent 规划轮次时读的是 pack `capabilities.forbidden` 与 flow guide——两处**都没有**这条纪律
   （pack 的 8 条硬规则只覆盖 票据/计划/附件/失败回报 等）。
2. **回执缺「目标」行**：服务级计划的 `plan.targets` 为空、真实目标写在**步骤参数**
   `action_parameters.targets`，而 `_approval_reply_template` 只读 `plan.targets`
   → 回执恒缺「目标」（用户点名的要素之一），Agent 只好另发一条复述目标机。
3. **单动作执行路径根本没有回执模板**：`ops.approval.execute`（SERVICE_CONTROL / EXEC_REMOTE /
   FILE_UPLOAD …）的响应只有裸字段（`message_context` + `execution_result` 逐目标 stdout/stderr），
   既无 `reply_template` 也无 `next_step` → Agent 只能自由发挥，必然「全部返回」。
   （2bf8b76 只收敛了计划路径 `execute_plan`。）

## 实现

| 层 | 改动 |
|---|---|
| pack 硬规则 | `capabilities.forbidden` +1 条：**房间只发 reply_template 这一条**，禁止第二条状态汇报/参数明细（目标机 / env / compose_args / 步骤明细 / 计划字段）/过程复述/重复回执；并说明结构化字段是给程序与 OPS 执行计划详情页消费的 |
| 全流程步骤措辞 | 7 处 `(matrix 回复)` 步骤 purpose 统一追加「（房间只发这一条：不要再发第二条状态汇报/参数明细/过程复述）」 |
| service-update 硬规则 | 追加「回执即房间唯一消息：reply_template 原样发一条…要明细请看 OPS 执行计划详情页」 |
| 回执目标补全 | `_approval_reply_template` 在 `targets` 为空时按 `step_approval_details` 从步骤参数兜底取 targets（两级读取，与 plan_executor 同口径） |
| next_step 加固 | `prepare_plan` / `prepare_service_control`（此前**没有** next_step）/ `prepare_exec`（此前没有）/ `execute_plan`：统一写明「只发这一条，不要再补发第二条」 |
| 单动作执行回执 | 新增 `_action_reply_template(approval)`：只报结果态（动作 ✅/❌ + 摘要首行 120 字 + 审批人/审计 ID/对象/失败原因），`ops.approval.execute` 返回 `reply_template` + `next_step`；逐目标 stdout/stderr 留在结构化字段与审计链路 |

测试：`tests/test_approval_reply_template.py` +3（目标兜底、单动作回执收敛、失败点名原因）、
`tests/test_agent_context_layer.py` +3（pack 硬规则、三条流程步骤措辞+service-update 硬规则、
prepare/execute 的 next_step 纪律）。

## 线上验证（NAS ops-backend，2026-09-28 14:19 起）

```text
pack_revision: d92bca92a7f5c3a8912536fc4a73bf41c4a53f70e84917b9ccd85ad9f30cf1e1  (改前 5845c096…)
forbidden 规则数: 9（新增「房间只发 reply_template 这一条…」）
service-update 步骤3: reply_template 原样发房间等待批准（房间只发这一条：…）
service-update 硬规则含「回执即房间唯一消息」: True

回归计划 c3ec57e7 的新回执（14:2x 实渲染）:
  - 目标：`47.84.58.154-量化测试, 43.106.8.111-量化测试 - 2`     ← 改前此行为缺失
单动作执行回执样例（工单 23375adf… SUCCEEDED）:
  ✅ 执行成功完成 / 工单 `23375adf...` SUCCEEDED / - 服务控制 ✅ `SUCCEEDED`：服务控制完成: 2/2 成功, 0 失败
  审批人：Jack han（@jack.han:hubtel.xyz）｜审计 ID 23375adf270e4d379cc384679a9600ac
  （过程细节已收敛，如需完整证据链：审计页 → 操作链路回放）
```

镜像 `ops-ai:private` = `c66531ad59b9`；源码哈希 `approval_tools.py 10c662f5…`、`agent_context.py 5771ad70…`。

回滚物：镜像 `ops-ai:pre-receipt-discipline-20260928-141913`（= 1eb6ce3993b5）、
源码包 `/vol1/@appdata/ops/backups/src_pre_receipt_discipline_20260928-141913.tgz`。

## 未决问题（待用户定口径）

1. 回执是否要把**步骤参数**（`control_action` / `env` / `compose_args`）也渲染进「唯一那一条」？
   现状是刻意不放入（保持回执短，明细在 OPS 执行计划详情页）；若审批人要求在房间里直接看到
   按次 env，可以按 `- 步骤参数：…` 一行补上（一行改动 + 一处测试）。
2. 若诉求其实是「OPS **响应本身**字段太多」（而非房间消息），可另做响应瘦身（例如
   `approval_details` 仅在审批 UI 暴露、响应里只回摘要）——与本轮的房间纪律不冲突，但会改变
   `prepare_plan` 的响应契约（`tests/test_qclaw_message_execution_plan.py` 有断言）。
