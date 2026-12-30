# Dirty Wrap（CVE-2026-145930）内核修复能力

本轮在 OPS 中补齐了 Dirty Wrap 内核漏洞的核查、审批、执行、验证、例外与回滚能力。
所有变更动作都必须由**独立审批人**（非请求人）在绑定房间中用一次性短语批准；
工具 token 只能创建审批单，不能直接写宿主机。默认环境不会在测试中执行任何真实生产操作。

## 1. 只读评估工具（`server_read`，daily_ops 可见）

| 工具 | 作用 |
| --- | --- |
| `ops.kernel.assess_servers` | 通过 SSH 只读采集 os-release、`/proc/sys/kernel/osrelease`、`/proc/version`、`/proc/modules`、`/etc/modprobe.d/dirtywrap.conf`、dpkg 内核包版本、apt candidate 与启动项，逐台给出状态/风险/是否仍需处置 |
| `ops.kernel.list_exceptions` | 列出内核风险例外，先把 `due_at` 已过的 ACTIVE 例外自动置为 EXPIRED（重新计入需处置） |
| `ops.kernel.list_events` | 查看内核修复事件审计（按 server/action 过滤，默认最近 50 条） |

状态语义：

- `FIXED_RUNNING`（风险 `NONE`）：**运行内核**的软件包 Version 达到修复门槛。
- `PATCHED_INSTALLED`：已安装达标内核但未重启，**不算修复**，仍需重启并复验。
- `VULNERABLE`：运行内核未达标。风险 `P0`=未修且 `tls` 已加载（refcount>0）；`P1`=生产环境或信息未知；`P2`=其他未修主机。
- `UNKNOWN`（风险 `P1`）：采集失败或发行版不受支持，按未修处理。

修复门槛（Debian 稳定安全更新版本）：bookworm `6.1.195-1`，trixie `6.12.122-1`；
运行内核映射：`6.1.0-<n>-amd64` → `6.1.<n+109>-1`；`6.12.0-<n>-amd64` → `6.12.<n+14>-1`。
缓解判定只认 `/etc/modprobe.d/dirtywrap.conf` 中**精确的** `install tls /bin/false` 行；
注释、`blacklist tls` 均不算有效缓解（对内核内建/已加载模块无效）。

## 2. 受控修复动作（必须走审批）

`ops.approval.prepare_kernel_action`（`approval_prepare`，`requires_human_approval=true`，`write=false`，`scopes=["ops:read"]`）
创建一个一次性审批单并返回 `approval_id` / `short_code` / `reply_template`。批准后由审批人调用现有的
`ops.approval.execute` 消费短语并执行。参数在 `normalize_kernel_parameters` 中校验后**冻结**：

| action_type | 参数/约束 |
| --- | --- |
| `TLS_MITIGATE` | 写 `install tls /bin/false` 到 `/etc/modprobe.d/dirtywrap.conf`；`unload_if_unused`（默认 true）仅在 `tls` 已加载且 refcount 为 0 时尝试卸载；refcount>0 时不强行卸载，结果 `MITIGATION_PENDING_REBOOT` |
| `KERNEL_INSTALL` | `packages` 仅允许 `linux-image-amd64`、`linux-image-cloud-amd64`、`linux-headers-amd64`、`linux-headers-cloud-amd64`，默认 `["linux-image-amd64"]`；先 `apt-get update`，校验 candidate ≥ fixed，再真实安装；安装后必须是 `PATCHED_INSTALLED` 才算成功 |
| `HOST_REBOOT` | **仅单台**；`reboot_timeout_seconds` 60..1800（默认 600）；要求已安装达标内核；重启后轮询确认新内核且 source ≥ fixed |
| `KERNEL_VERIFY` | `require_mitigation`（默认 false）、可选 `old_kernel`；未达到 `FIXED_RUNNING` 时失败并给出 `status`、`requires_reboot` |
| `KERNEL_ROLLBACK` | **仅单台**；按建单/首次修复时记录的 `KernelBaseline`（旧内核、`old_boot_index`、`old_boot_entry` 标题）在 `grub.cfg` 中三项精确匹配，拒绝猜序号；先 `grub-reboot <index>` 并校验 `grub-editenv list` 的 `next_entry`，重启后确认旧内核并恢复 `install tls /bin/false` 缓解；结果 `ROLLED_BACK_UNPATCHED` 且 `requires_action=true` |
| `KERNEL_EXCEPTION` | **仅单台**；必填 `owner`、`compensating_control`、`reason`、`due_at`（ISO-8601，未来且 ≤180 天）；批准后写入 `kernel_exceptions`，`due_at` 过后自动 EXPIRED |

### 2.1 安装预检与 initramfs 后检（`KERNEL_INSTALL`）

真实 `apt-get install` 之前做只读检查，任何一项失败都返回 `PRECHECK_FAILED`、`changed=false` 且不再执行任何 apt 变更：

- 根文件系统 `/` 可用空间必须 ≥ 2 GiB；`/boot` 为独立挂载点时可用空间必须 ≥ 512 MiB。
- 四个 apt/dpkg 锁文件不得被进程占用（`fuser` 检测）；若远端没有 `fuser`，在结果 `preflight_checks.warnings` 中记录跳过，不静默伪造通过。
- 如果 `dkms status` 非空或 `/var/lib/dkms` 存在模块，则默认阻止安装，除非显式传 `allow_dkms_rebuild=true`（由 owner 确认已维护模块/headers）。
- `apt-get -s install` 模拟输出含 `not going to be installed` 或 `^E:` 报错时阻止真实安装。

真实安装并确认已装包版本 ≥ fixed 后做 initramfs 后检：对每个达标的 `linux-image-<abi>` 检查 `/boot/initrd.img-<abi>` 非空；缺失返回 `INSTALL_POSTCHECK_FAILED`（`changed=true`、`requires_reboot=true`），此时不得继续重启。

### 2.2 重启前后的业务健康门禁（`HOST_REBOOT` / `KERNEL_ROLLBACK`）

重启或回滚重启前，先采集主机服务清单（只读）：`systemctl list-units --type=service --state=running|failed`、`docker ps --format '{{.Names}}|{{.State}}'`、`pm2 jlist`（取 `pm2_env.status == online` 的应用）。

- 必须提供 `drain_confirmed_by`（确认已按 runbook 摘流/停新请求的责任人），否则返回 `BUSINESS_HEALTH_PRECHECK_FAILED`，不重启。
- 没有任何可用服务清单（systemd/docker/pm2 均不可读）也阻止重启，避免用空清单冒充健康；Docker 或 PM2 命令不存在本身不算失败（主机可能未安装）。
- 预检时 systemd 已有 failed unit 时阻止重启；应先由 owner 处理或明确修复，而不是带病重启。
- 重启后（新连接、新内核已确认）再次采集：systemd 不得有 failed unit；重启前在运行的每个 systemd service、running Docker 容器和 online PM2 应用都必须仍然存在。失败返回 `BUSINESS_HEALTH_FAILED`（`changed=true`、`requires_action=true`，`business_health` 含 pre/post/problems），不得推进下一台，也不自动回滚（回滚需另行审批）。
- 结果中的 `business_health.verified=true` 只表示上述 OS 层服务清单恢复；应用层交易/行情/代理链路与日志检查仍按变更 runbook 由 owner 确认（未实现为自动步骤）。

### 2.3 主机互斥锁与维护窗口

- 每个写类内核动作（`TLS_MITIGATE`、`KERNEL_INSTALL`、`HOST_REBOOT`、`KERNEL_ROLLBACK`、`MITIGATION_REMOVE`）逐目标执行前在 `kernel_host_locks` 获取以 `server_name` 为主键的独占锁，结束时（成功或失败）在 `finally` 释放。锁被他人持有且未过期时返回 `HOST_LOCKED`（含 holder/action/approval/plan/locked_until），不建立 SSH 连接、不改主机。
- 锁 TTL：普通动作 1800 秒；`HOST_REBOOT`/`KERNEL_ROLLBACK` 为 `reboot_timeout_seconds + 1200` 秒。TTL 过期的锁可被接管（防止执行者崩溃后永久占用）。锁保护同一主机上的并发内核动作，不替代变更窗口、业务锁或跨主机批次串行。
- 所有内核写动作均可选 `not_before`/`not_after`（ISO-8601，必须成对、`not_after > not_before`、窗口 ≤ 12 小时、建单时不得已过期），冻结后执行时不在窗口内返回 `WINDOW_CLOSED`，在连接主机之前就失败；窗口只是时间闸门，不自动触发执行、不认领维护窗口。

### 2.4 失败即停与流程边界

- 含内核步骤的执行计划在建单时强制 `continue_on_error=false`、`max_retries=0`；显式传 `continue_on_error=true` 直接 HTTP 400。`PlanExecutor` 对含内核步骤的计划再次强制 `continue_on_error=false`（即使数据库策略被改过），失败后后续步骤保持 PENDING，终态 `PARTIAL_FAILED`/`FAILED`。
- 健康门禁失败不会自动执行 `KERNEL_ROLLBACK`：回滚仍需独立审批、必填 `drain_confirmed_by`，并由 owner 判断是否先恢复业务服务。

安全约束：

- 请求人身份（`channel:channel_account_id:sender_id`）在 prepare 时从审批人中剔除；若剔除后为空返回 403。
- `ActionApprovalService.consume` 与 `ExecutionPlanService.consume` 对内核动作再次拒绝请求人自批和任何临时自审批授权。
- `ApprovalExecutor` / `PlanExecutor` 在执行前再次核对独立审批人（`assert_independent_kernel_approval/plan`）。
- 不经过 `ops.exec_remote` 白名单（`reboot` 等命令仍被 exec 护栏禁止），由专用执行器直接受审批 payload 驱动。

## 3. 执行计划接入

`ops.approval.prepare_plan` 的 steps 支持上述 7 个内核 `action_type`（含 `MITIGATION_REMOVE`）：
参数可写步骤 `parameters`（可嵌套 `action_parameters`），`targets` 可写步骤内或计划顶层，内核步骤的 targets 会合并且自动并入 `plan.targets`（环境校验要求）。
建单时校验并冻结参数；`temporary_grant_id` / `grant_self_approval` 与内核步骤同用直接 400。
审批后由 `PlanExecutor` 的 `_kernel_action_handler` 按步执行（`STEP_HANDLERS` 已注册）；
任一步失败即停：内核计划在建单时强制 `continue_on_error=false`、`max_retries=0`（传 true 直接 400），`PlanExecutor` 执行时再次强制；后续步骤保持 PENDING，计划终态 `PARTIAL_FAILED`（有步骤已成功）或 `FAILED`。

## 4. 持久化与审计

- `kernel_exceptions`：`server_name,cve_id,owner,approved_by,due_at,compensating_control,reason,status,created_at,updated_at`
- `kernel_baselines`：每台主机一条（唯一 `server_name,cve_id`），记录修复前 `old_kernel,old_source_version,fixed_version,config_present,config_content,installed_packages,old_boot_entry,old_boot_index`
- `kernel_remediation_events`：每次动作的 `server_name,cve_id,action_type,status,approval_id,plan_id,step_key,operator,detail,created_at`
- `kernel_host_locks`：`server_name`（主键）、`holder,action_type,approval_id,plan_id,acquired_at,expires_at,updated_at`，每主机内核互斥锁与 TTL。
- 四张表由 `Base.metadata.create_all` 自动创建，无新列迁移。

## 5. 测试

- `tests/test_kernel_security.py`：版本排序、评估状态与风险、缓解精确匹配、参数校验、grub 解析
- `tests/test_kernel_approval.py`：prepare 独立审批人/参数冻结、真实审批与消费、ApprovalExecutor 的 TLS 缓解执行、临时授权拒绝、计划冻结与失败即停、例外台账与到期、只读评估无写命令
- `tests/test_kernel_tool_registry.py`：注册元数据、daily_ops 白名单（≤80）、tool_token 策略、reboot 等仍被 exec 护栏拒绝
- `tests/test_kernel_optimizations.py`：主机锁冲突/过期接管与成功失败后释放、维护窗口校验与窗口外不连接、安装磁盘/DKMS/apt 锁/模拟失败预检、initramfs 后检、预检阻止重启、重启后 systemd/docker/pm2 服务消失导致 `BUSINESS_HEALTH_FAILED`、回滚健康预检、`MITIGATION_REMOVE` 未修复阻止与修复后成功
- `tests/test_kernel_approval.py` 另含：内核计划拒绝 `continue_on_error=true` 并强制 `max_retries=0`、执行器对篡改后的策略仍失败即停、`HOST_REBOOT` 缺少 `drain_confirmed_by` 被拒绝、`MITIGATION_REMOVE` 审批冻结
- `tests/test_kernel_rollback.py`：KERNEL_ROLLBACK 按记录的 `old_boot_index/title/kernel` 精确匹配并恢复缓解（rollback 后状态固定为 `ROLLED_BACK_UNPATCHED`，不会显示成 MITIGATED）、启动项不匹配/无基线时返回 `ROLLBACK_BLOCKED` 且不执行 grub-reboot/reboot、HOST_REBOOT 重启后确认新内核达到修复门槛、生产服务器名单从 `{"id": ...}` 环境映射解析到资产名

## 6. 边界与未做

- 仅代码与测试，未对任何生产主机执行写/重启操作。
- `KERNEL_ROLLBACK` 依赖 grub 的 `grub-reboot` 与 grub 子菜单索引精确匹配；若 `grub.cfg` 与记录不一致会返回 `ROLLBACK_BLOCKED` 而非破坏性回退。
- 例外仅免除“需处置”计数，不把漏洞状态改为已修；到期由 `list_exceptions`/评估读取时自动 EXPIRED。
- 自动门禁覆盖 OS 层服务清单（systemd/docker/pm2）而非业务应用层健康；DKMS 仅探测并默认阻止，不自动重建模块；不实现磁盘/云快照、跨主机批次调度或窗口自动触发；“摘流”以 `drain_confirmed_by` 责任人确认记录，OPS 不验证负载均衡/交易侧真实摘流状态。
