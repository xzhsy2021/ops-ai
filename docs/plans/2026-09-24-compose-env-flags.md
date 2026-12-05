# Docker Compose 服务按次 env 开关（trace 启动）（2026-09-24）

## 需求

transaction / system 等服务的更新与启动命令，实际操作中要按次设置
容器创建期变量（`TRANSACTION_TRACE` / `SYSTEM_TRACE`）为 true 或 false；
**不带该变量即为 false（默认）**。命令形态：

```bash
cd /data/crypto-trader && TRANSACTION_TRACE=true docker compose -f docker-compose.yml pull transaction \
  && docker compose -f docker-compose.yml up -d --no-deps transaction
```

## 现状结论（实现前的盘点）

命令生成器 `_resolve_service_control_command`（server_tools.py）**早已支持**
`env`（渲染为整条命令前缀）与 `compose_args`（追加 up/restart 参数）；
审批链（`ops.approval.prepare_service_control` → action_parameters.env →
ApprovalExecutor）与消息级计划（SERVICE_CONTROL 步骤 parameters.env）也已贯通
（tests/test_service_control_env_passthrough.py）。缺口只有两处：

1. **MCP 工具入口**：`ops.update_service_runtime` / `ops.start_service` 未暴露
   env/compose_args 参数（agent 无法传）；
2. **发布流程**：`docker_compose_update` 步骤（steps.py）不读 env；
3. **声明**：服务配置没有"该服务支持哪些开关"的元数据。

## 实现

| 层 | 改动 |
|---|---|
| MCP 工具 | `ops.update_service_runtime` / `ops.start_service` 新增 `env`（dict[str,str]）与 `compose_args`（list[str]）可选参数，轻校验后透传 `_execute_service_control`（restart/stop 不创建容器，不暴露，避免"改了 env 但 restart 不生效"的误导） |
| 发布步骤 | `DockerComposeUpdateStep` 支持 `env`（step config 或部署变量），渲染为 pull/up 命令前缀（`_env_prefix`，与工具层同口径） |
| 服务声明 | template_variables.`env_flags`：transaction=`{"TRANSACTION_TRACE": "false"}`、system=`{"SYSTEM_TRACE": "false"}`（声明性元数据，记录可用开关与默认值；生成器不自动注入） |
| 测试 | tests/test_compose_env_flags.py：工具透传、缺省 None（不带变量）、入参校验、steps 渲染语义、schema 暴露 |
| 配置 | scripts/set_trace_env_flags.py（dry-run/--apply），本地与 NAS 两侧执行 |

## 默认语义

- 调用不传 `env` → 命令不带任何变量前缀（= 默认 false，符合"默认不带即为 false"）；
- 传 `{"TRANSACTION_TRACE": "true"}` → `TRANSACTION_TRACE=true docker compose ...`；
- 传 `{"TRANSACTION_TRACE": "false"}` → 显式 false（等价默认，但可显式覆盖环境里可能的残留值）。

## 使用示例

```json
// agent → MCP 工具
{"tool": "ops.update_service_runtime",
 "args": {"server": "43.106.8.111-量化测试 - 2", "system": "crypto-trader",
          "service": "transaction", "confirm_text": "UPDATE .../transaction",
          "env": {"TRANSACTION_TRACE": "true"}}}

// 消息级审批链
ops.approval.prepare_service_control(..., control_action="update",
  action_parameters={"compose_service": "transaction",
                     "env": {"TRANSACTION_TRACE": "true"}})
```

## 上线与验收（NAS，2026-09-24）

- 代码同步：server_tools.py / steps.py / tests / scripts / doc 上传 NAS src
  （sha256 逐个复核一致），镜像重建（2 次：第一次含日期笔误的 doc，第二次修正）、
  容器重建，`ops-backend` Up (healthy)，healthz 200。
- 回滚点：镜像 tag `ops-ai:private-pre-envflags-rollback` +
  `_pre-envflags-20260924-102633.tgz`（被覆盖的 2 个源文件）。
- 配置：`set_trace_env_flags.py --apply` 容器内执行，transaction/system
  env_flags 写入 NAS DB（本地侧同日已写入）。
- 容器内核验：
  - 工具 schema：update/start 均含 env、compose_args ✔
  - 带 env：`TRANSACTION_TRACE=true docker compose -f docker-compose.yml pull transaction && TRANSACTION_TRACE=true docker compose -f docker-compose.yml up -d --no-deps transaction` ✔（与需求命令形态一致）
  - 不带 env：无任何前缀（默认 false 语义）✔
- 全量本地测试：除 1 项与本次无关的 Windows 环境型用例
  （test_posix_launchers_reenter_through_bash_with_dotenv_precedence，
  git stash 对照验证：未含本次改动同样失败）外全部通过。

## 补充：显式 update_command（复合命令）的 env 覆盖修复（同日）

**问题**（用户复查发现）：两侧 DB 共 9 个服务配了显式 `update_command`
（均为 `pull && up` 复合命令；NAS 8 个 crypto_docker_compose + 本地 5 个
generic_backend_direct）。原实现对显式命令是"整条命令前加内联 env 前缀"，
变量只作用于第一段（pull），**up 段（容器创建）拿不到 trace 变量**——功能对
这批服务无效。且 NAS transaction 与两侧 system 的 update_command 已把
trace 硬编码在 up 段（每次更新恒 true），正是本次需求要替代的手工做法。

**修复**：
- 代码：显式命令含引号外链操作符（`&&`/`||`/`;`/`|`）时，env 渲染为
  `export K=V; ` 前缀（同一 shell 内对全链生效，含 up 段）；简单命令维持
  内联前缀。新增 `_has_top_level_chain`（引号感知）。
- 配置：`scripts/clean_baked_trace_prefix.py`（dry-run/--apply，幂等）移除
  update_command 中硬编码的 `SYSTEM_TRACE=`/`TRANSACTION_TRACE=` 前缀与
  开头冗余 `cd <dir> &&`。**行为变化**：system / NAS transaction 更新默认
  从"恒 trace=true"变为"默认不带（false）"，需要 trace 时按次传 env。
- 测试：复合显式命令 export 覆盖全段、无 env 原样、简单显式命令内联前缀、
  引号感知检测（tests/test_compose_env_flags.py，10 项全绿）。

## Agent 侧信息同步（2026-09-24 检查与修复）

### 同步协议（先确认机制没问题）

agent 通过 `ops.integration.get_context_pack` 拉取权威事实，带 `cached_revision`：
与 `pack_revision`（pack 全内容 SHA-256）一致时返回轻量 unchanged。**任何** facts /
flow / lessons / 工具描述变更都会改变 revision，宿主下次拉取即自动失效缓存。
工具清单与描述由 registry 动态生成（`mcp_tools_list`），无静态快照文件。

### 检查发现的缺口（都是"agent 不知道"，不是"执行不了"）

| 层 | 缺口 | 结果 |
|---|---|---|
| MCP 工具描述 | `ops.update_service_runtime`/`ops.start_service` 的 env/compose_args 已补齐（前一轮已部署） | ✅ 已同步 |
| 计划执行 | 参数无白名单、两级读取（顶层/action_parameters）、计划指纹覆盖 steps（含 env）、复合命令 export 前缀 | ✅ 本来正确 |
| 审批卡片 | `step_approval_details` 对 SERVICE_CONTROL 返回 `{}` → **审批人看不见将被注入的 env** | 🔧 已修 |
| facts | `services` 只有服务名字符串：**无开关名、无目标服务器** | 🔧 已补 |
| flow guide | 只有 `service-restart`，**没有 update 流程**；全部流程无 trace/env 指引 | 🔧 新增 `service-update` |
| 教训库 | 无 trace 按次注入条目 | 🔧 新增 L014 |
| 占位符渲染 | `_flow_binding_values` 回退 SystemEnvironment 只认 dict 条目，而库里是字符串列表 → `<TARGETS>` 永不渲染（影响所有参数化流程） | 🔧 已修 bug |

### 改动

- `app/services/agent_context.py`：facts 增 `service_env_flags` / `service_targets`；新增
  `service-update` 流程（parameterized，env 开关示范 + 5 条硬规则）；教训库 L014；
  `_server_ids` 兼容字符串/dict 两种服务器写法，TARGETS 三级回退
  （服务 servers → 服务 `servers_by_env[test]` → 系统环境 servers）。
- `app/services/execution_plan.py`：`step_approval_details` 增 SERVICE_CONTROL 分支，
  暴露 control_action/system_name/service_name/targets/**env**/compose_args。
- `app/services/mcp_capability_service.py`、`app/services/tool_adapters/agent_context_tools.py`：
  工具描述/MCP 覆盖文案补 `service-update` 与按次 env 语义（含 restart 不生效、默认 false）。
- 测试：`tests/test_agent_context_layer.py`（+7）、`tests/test_compose_env_flags.py`（+3）。

### 线上验证（NAS ops-backend，2026-09-24 14:0x-14:2x）

```text
pack_revision: 0c5dacd2c56dbf60        contract ok: True
flows: frontend-release / service-restart / service-update / package-pull-release / dovo-bg-release / dovo-frontend-release / ad-hoc-exec
env_flags: system→SYSTEM_TRACE=false, transaction→TRANSACTION_TRACE=false
service_targets[system][test]: ["43.106.8.111-量化测试 - 2"]
service_targets[transaction][test]: ["47.84.58.154-量化测试", "43.106.8.111-量化测试 - 2"]
frontend-release targets（修复后）: ['47.84.58.154-量化测试']（修复前是字面量 <TARGETS>）
计划参数→实发命令: export SYSTEM_TRACE=true; docker compose -f docker-compose.yml pull system && docker compose --env-file .env -f docker-compose.yml up -d --force-recreate system
approval_details: {... "targets": ["43.106.8.111-量化测试 - 2"], "env": {"SYSTEM_TRACE": "true"}}
MCP ai_full: 126 tools，ops_integration_get_flow_guide 描述含 service-update 与 service_env_flags
```

回滚物：镜像 `ops-ai:private-pre-agent-envsync-rollback`、`ops-ai:private-pre-targets-fix-rollback`；
源码包 `_pre-agent-envsync-20260924-140501.tgz`、`_pre-targets-fix-*.tgz`。

## 验收：按次 env 开启 trace（2026-09-24 测试环境实跑）

脚本 `scripts/trace_on_via_env_20260924.py`（走正规审批链，NAS 容器内执行）：

| 服务 | 目标 | 审批单 | 状态 | 执行 Job |
|---|---|---|---|---|
| system | 43.106.8.111-量化测试 - 2 | `ade587f89971476eababd63256832226` | SUCCEEDED exit=0 | `e2597883b6444d13bebc3057bf93a953` |
| transaction | 47.84.58.154 + 43.106.8.111 | `23375adf270e4d379cc384679a9600ac` | SUCCEEDED exit=0 | `9eec465d775644dc8f48ec67b46b70e9` |

实发命令（`export` 前缀覆盖整条链，含 up 段）：

```bash
cd /data/crypto-trader && export SYSTEM_TRACE=true; docker compose -f docker-compose.yml pull system \
  && docker compose --env-file .env -f docker-compose.yml up -d --force-recreate system
cd /data/crypto-trader && export TRANSACTION_TRACE=true; docker compose -f docker-compose.yml pull transaction \
  && docker compose -f docker-compose.yml up -d --no-deps transaction
```

容器侧验证（`.env` 中两个变量仍为空，证明是**按次注入的 shell env** 生效，而非改环境文件）：

```text
43.106.8.111  system       SERVICE_TRACE=true   ./server -conf /app/configs -static /app/static -trace
43.106.8.111  transaction  SERVICE_TRACE=true   ./server -conf /app/configs -trace
47.84.58.154  transaction  SERVICE_TRACE=true   ./server -conf /app/configs -trace
```

**两个运维要点**（已实测）：

1. **trace 绑定容器创建**：`SERVICE_TRACE` 只在 `up -d` 创建/重建容器时插值。`docker compose restart` 不会重新插值——
   需要开关 trace 必须走 **update（pull + up -d）或 start（up -d）**，不能只 restart。
2. **按次生效且不粘滞**：本次带 env 开了 trace；**之后任何不带 env 的 update 会把它关掉**（这正是"默认不带即 false"的语义）。
   若要长期常开，只能改服务器 `.env` 或在 update_command 里写死——但那与按次控制的需求相冲突。

并发观测：transaction 两台的容器创建时间为 13:46:41 / 13:47:18，早于本次审批（13:50:48），
且 OPS 侧（含计划、审批、工具调用三类记录）在该时间窗内无任何记录——即**该次重建来自 OPS 之外的动作**
（人工或外部自动化）。因此本次 transaction 的 `up -d` 未触发重建（配置已一致，exit 0），但最终状态一致且已核实。
另核实：`192.168.1.154` 与 `192.168.2.251` 是同一台 NAS（`FN-NAS`），不存在第二个 OPS 实例。

## 回滚

代码回退即恢复原状（env 参数从 schema 移除即可，命令生成器向后兼容）；
配置回滚：删除两个服务 template_variables.env_flags 键。
