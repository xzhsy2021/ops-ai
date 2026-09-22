# 服务控制命令口径修复：compose 服务名兜底 + 后端 update_script 分流

- 日期：2026-09-21
- 触发：2026-09-20 crypto-trader/exchange 测试环境发版，计划 3161a25d step-3 与 873cbe85 step-1 均为「两台里 1 台失败」，房间回执只有 `1/2 成功 (['unknown error'])`
- 代码：`app/services/tool_adapters/server_tools.py`、`app/services/approval_executor.py`、`app/services/plan_executor.py`、`app/services/audit_chain.py`
- 验证：`tests/test_service_control_env_passthrough.py`、`tests/test_multi_target_failure_detail.py`、`tests/test_qclaw_approval_executor.py`、`tests/test_exec_remote_approval.py`

## 1. 表象层：回执吞掉逐机明细（已修）

`_control_single_server` 在远端命令非 0 退出时只回 `ok/exit_code/stdout/stderr`，**不写 `error`**；上层用 `r.get('error') or 'unknown error'` 取原因，于是 OPS 自己编出了「unknown error」这个兜底文案。又因为抛的是裸 `RuntimeError`（没有 `execution_result`），`step.result` 落库为 NULL——审计链里既看不到是哪台机器，也看不到哪条命令报错。

同族问题有两处：单工单 `_execute_service_control`（SERVICE_CONTROL）与 `_execute_exec_remote`（EXEC_REMOTE）在部分失败时只把明细放进返回值、不抛错，工单被 `ApprovalExecutor.execute` 收成 `SUCCEEDED`（假绿）——设计稿 `docs/exec-remote-approval-design.md` §4.4 / §7 用例 10 要求的恰恰是保留明细并置 `FAILED`，该用例此前只被私有用例覆盖，工单状态从未端到端验证。

修复：多目标任一台未成功即抛 `MultiTargetExecutionError`（携带 `execution_result`），计划步骤与工单都置 `FAILED`，逐机 `command` / `exit_code` / `stdout` / `stderr` 完整保留；失败分支同时写 `OperationJob.result_json`，审计链与任务节点可回放。远端 stdout/stderr 截断阈值 500 → 2000 字符。

## 2. 根因层：命令口径把「更新 exchange」放大成「更新整套 compose」

`_resolve_service_control_command` 原先的服务名取值是 `compose_service or tv.compose_service or ""`。**docker compose 不带服务名 = 作用于整个项目**，于是只要服务配置没写 `compose_service`，`update` 生成的命令就是：

```
docker compose -f docker-compose.yml pull && docker compose -f docker-compose.yml up -d --no-deps
```

exchange 的配置两处都没有 `compose_service`（步骤参数、template_variables），同时它带 `compose_dir=/data/crypto-trader`，因此被当成 Docker Compose 服务——一次「更新 exchange」实际变成「拉取并重建整个 crypto-trader 项目」。这同时解释了「固定某一台失败」：失败点落在该 compose 项目里**与本次变更无关**的服务/镜像上（那台机器的 registry 凭据/网络有问题），而旧的兜底文案把它藏了起来。

另一条同源偏差：`generic_backend_direct` 后端（exchange / monitor / risk / sender / strategy / supplier / system / trader / transaction）的 update 本应执行服务配置里的 `./updatebin.sh`（部署链路 `app/api/deploy/_shared.py` 的 `scripted_service_update` 就是这个口径），却因为 `compose_dir` 非空落进了 compose 分支。

## 3. 改动

| 位置 | 改动 |
|---|---|
| `_resolve_compose_service_name`（新增） | 服务名解析：显式参数 → `template_variables.compose_service` → **OPS 服务名兜底**；只有显式写 `compose_service: "*"` 才表示整个项目 |
| `_resolve_service_control_command` | compose 分支之前新增 `generic_backend_direct` 分支：`update_script` 非空时执行 `cd <service_dir> && <update_script>`（覆盖 `./updatebin.sh` 与 `pm2 restart x` 两类配置，与部署链路同口径） |
| `ops.update_service_runtime` 的 input_schema | 描述改为「未指定时用 OPS 服务名兜底；显式写 `*` 才作用于整个 compose 项目」 |
| `_execute_service_control` 的 docker 自检 | `compose_svc` 同口径兜底，保证自检范围与实际操作范围一致 |

## 4. 用真实 inventory 配置实测的命令对照

（解析自本地 `data/ops.db` 的 services 表；若生产配置一致，效果相同）

| 服务 | 动作 | 改动前 | 改动后 |
|---|---|---|---|
| exchange | update | `docker compose -f docker-compose.yml pull && … up -d --no-deps`（整项目） | `cd /data/bin/crypto-trader/exchange && ./updatebin.sh` |
| exchange | restart | `docker compose -f docker-compose.yml restart`（整项目） | `docker compose -f docker-compose.yml restart exchange`（已收敛，仍走 compose，见 §5.2） |
| system 等其余 8 个量化后端 | update | 同 exchange（整项目） | `cd /data/bin/crypto-trader/<service> && ./updatebin.sh` |
| buoy-module（update_script 为 `pm2 restart module`） | update | 整项目 compose | `cd /data/bin/buoy/module && pm2 restart module` |
| puller（docker_compose，无 compose_service；**已被 puller-kline/-query/-snapshot/-trade 取代，不再维护**） | update | 整项目 | `docker compose --env-file env.puller -f docker-compose.puller.yml pull puller && … up -d --no-deps puller`（该服务不应再被选为更新目标） |
| puller-kline / -query / -snapshot / -trade | 全部 | 不变（配置里有 compose_service） | 不变 |
| crypto-docker-compose（**容器部署的模板服务**，非更新目标） | update | 整项目 | `pull crypto-docker-compose` → docker 报 no such service（期望的响亮失败；见 §5.1） |

## 5. 需要配置侧配合（不改代码）

1. **`crypto-docker-compose` 与 `puller` 不需要 `compose_service: "*"`**（2026-09-21 业主确认）：前者是**容器部署的模板服务**（供其它服务套用配置），后者已被 `puller-kline` / `-query` / `-snapshot` / `-trade` 取代、**不再维护**——两者都不是更新目标。若被误用于 update，新口径只会响亮报 `no such service`（而不是静默更新整套 compose），这正是期望行为。可选加固（需业主决定）：清空 `puller.servers_by_env` 使其无法被解析为目标；Service 模型当前没有 enabled/deprecated 字段，无法直接「停用」。
2. **量化后端 9 个服务的 restart / stop / start** 仍解析为 compose 命令（它们的 `compose_dir` 是 docker 自检需要的，不能直接删）。建议给这些服务补显式命令，例如 `restart_command: "pm2 restart exchange"`——解析优先级最高，且能避免「重启 exchange」落到 compose 语义。
3. ~~`puller` 服务配置混杂~~ **已澄清**：`puller` 是被取代的历史服务，不再维护，配置无需清理（见 §5.1）。

## 6. 验证

- `tests/test_service_control_env_passthrough.py`：+8 用例——脚本分流（含 env 前缀、无 service_dir 退化）、`pm2 restart x` 型 update_script、restart 收敛到服务名、OPS 服务名兜底、`*` 显式整项目、参数/tv 优先级高于兜底。
- `tests/test_puller_envfile_commands.py`：同步注释（该用例 cfg 未带服务名，仍锁历史形态）。
- 相关套件（27 个文件，含计划/工单/多通道/审计链路）437 passed。
- 全量：见 `logs/pytest_full_command_scope_fix.log`。

## 7. 仍未做（需你决定）

- 发版 flow guide 里 `SERVICE_CONTROL` 的 `compose_dir` 参数是**死参数**：`_service_control_handler` 从不读取它（base_dir 只来自服务配置），agent 以为改了目录其实没有。要么让执行器支持，要么从契约里删掉。
- `app/api/servers.py::_resolve_action_command`（servers-v2 的进程操作 API）在 `process` 为空时仍是「整个 compose 项目」，属于操作员在 UI 上显式选择的场景，本轮未动。



