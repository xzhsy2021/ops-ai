"""Agent Context Layer：agent 接入 OPS 的机器可读自描述层。

背景（docs/agent-integration-abstraction-layer.md）：八轮 zeroclaw 接入
故障的共同本质是 OPS 为事实源但缺机器可读出口——能力/配置/流程/教训靠
人工抄进 agent 指令文件，抄写必然滞后失真。本层以三个 MCP 工具形式提供：

- ops.integration.get_context_pack：一次性返回 agent 正常工作所需的权威事实
  （能力声明 + DB 实时 facts + 流程索引 + 教训库），pack_revision 缓存
- ops.integration.get_flow_guide：机器可读流程编排（步骤/参数样例/硬规则）
- ops.integration.save_lesson：失败教训回写（pending 确认流，Phase 2）

设计原则：零侵入（不调用不比现状差，next_step 与执行器宽容兜底）；
OPS 唯一事实源；revision 未变走轻量 unchanged 响应。
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
from typing import Any

# ──────────────────────────────────────────────────────────────
# 静态能力声明（随代码演进，修复落地时同步更新）
# ──────────────────────────────────────────────────────────────

# 宽容行为：调用方传参不符时的服务端兜底（对应故障 A 类）
TOLERANCES = [
    "content_sha256 一律可不传：ops.routing.resolve_message_target 自动按消息原文（UTF-8）计算摘要；非法值（路径/文件名/截断值）会被忽略并自动补算",
    "message_context 传五字段即可（channel/channel_account_id/conversation_id/message_id/sender_id）；ops.approval.prepare_plan 原样回传 resolve 返回的 message_context，丢字段/填错值会从签名票据反填",
    "计划步骤参数支持顶层与 action_parameters 两种层级；需要目标服务器的步骤（FILE_UPLOAD/SERVICE_CONTROL/HEALTH_CHECK/RELEASE/ROLLBACK/DML）的 targets 会在建单时按「步骤顶层 → action_parameters → 计划级 args」自动上提，三处都解析不出 targets 时 prepare_plan 直接拒绝建单（不会拖到执行期）；MATRIX_PULL 缺 room_id/sender 时回退计划自身请求上下文",
    "SERVICE_CONTROL 系统级计划（service_name=None）按包名前缀在 OPS 服务表内推断服务名（如 crypto-trader-web.tar.gz → crypto-trader-web），配置内不存在则明确报错",
]

# 硬性禁止（违反会被服务端拒绝）
FORBIDDEN = [
    "ops.approval.prepare_plan 前必须先调 ops.routing.resolve_message_target 换取 routing_ticket（15 分钟有效）",
    "prepare_* 的 routing_ticket 优先传 resolve 返回的 ticket_ref 短引用（形如 ref:xxxxxxxx，约 26 字符）：完整票据 800+ 字符，逐字节复述偶发抄错 1 个字符即验签失败（2026-09-16 实测 5 次里 4 次）；短引用由 OPS 查表还原票据，校验完全一致",
    "若票据校验失败提示「签名校验未通过」，不要重抄同一串长票据：重新调 resolve 拿新的 ticket_ref 再 prepare",
    "禁止为 MATRIX_PULL 单独创建第二个计划/第二个审批——拉取与部署必须一个计划一次审批",
    "禁止把附件包的 SHA-256 当作消息摘要填进 content_sha256（包校验值只用于 FILE_UPLOAD 步骤参数）",
    "禁止在 resolve 之后停下输出中间状态（如'票据已签发但尚未创建计划'）——Step 链路必须同轮推进到等待审批",
    "禁止用 ops.exec_remote 绕过审批执行任意命令（该工具对 AI token 是 L4 硬阻断，仅管理员会话可用）；AI 的 ad-hoc 命令一律走 ops.approval.prepare_exec",
    "禁止在工具调用失败（403/400/404）后静默结束轮次——任何失败都必须用 message 工具回报房间（见 L012）",
    "禁止计划失败后静默重建重跑：execute_plan 返回 FAILED/PARTIAL_FAILED 时，必须先把 reply_template（含失败步骤与失败原因）发到房间，再 save_lesson，然后等用户表态；禁止在房间没有失败回执的情况下直接换个计划ID再执行一遍（2026-11-16 事故：277BC5BC 部分失败后机器人零回报，前台操作人员不知道上一次已部分执行，见 L015）",
    "房间只发 reply_template 这一条：prepare_*/execute_plan 之后不要再发第二条状态汇报、参数明细（目标机 / env / compose_args / 步骤明细 / 计划字段）、过程复述或重复回执——结构化字段是给程序与 OPS 审批页（执行计划详情）消费的，不是给房间播报用的（2026-09-28 实测：回执之后又自组一条含 目标机+步骤参数+关键点 的消息）",
    "execute_plan 默认异步：返回 accepted=true 的受理回执（带 job_id）后，只把受理回执发到房间并结束本轮——禁止调用 ops.wait_job 或反复轮询 ops.get_job_status 等待结果（会把一轮对话拖到数分钟）；只有用户询问进度或收到完成通知时才用 ops.get_job_status(job_id) 查询，并把 job.result.reply_template 原样发到房间（同样只发一条）",
]

# ──────────────────────────────────────────────────────────────
# 教训库（八轮故障提炼；superseded = 已修复，勿再引用旧结论）
# ──────────────────────────────────────────────────────────────

LESSONS: list[dict[str, Any]] = [
    {
        "id": "L001",
        "pattern": "认为无法生成 content_sha256 → OPS 不会签发路由票据",
        "guidance": "不需要本地计算消息摘要：resolve 未收到摘要就按消息原文自动算，误传垃圾值也会被忽略补算",
        "status": "superseded",
        "superseded_note": "2026-09-01 OPS 已全链路自动处理（commit 6a97f58/27b97a8/19fca2b），旧结论作废",
        "severity": "info",
    },
    {
        "id": "L002",
        "pattern": "把附件路径/文件名当 content_sha256 传入",
        "guidance": "不要传任何 content_sha256；OPS 忽略非法值并自动补算",
        "status": "superseded",
        "superseded_note": "2026-09-01 OPS 忽略垃圾值（commit 19fca2b）",
        "severity": "info",
    },
    {
        "id": "L003",
        "pattern": "resolve 成功后停在中间状态，prepare_plan 未发出",
        "guidance": "resolve 返回的 next_step 字段是权威指令：同一轮内立即调用 prepare_plan，禁止中途停下回报状态",
        "status": "active",
        "severity": "warning",
    },
    {
        "id": "L004",
        "pattern": "审批人已批准但以'缺少原始请求上下文'为由不执行",
        "guidance": "execute_plan 只需 4 个参数：plan_id/short_code/room_id/approver_matrix_id——全部在审批消息本身中，不需要原始 message_context",
        "status": "active",
        "severity": "warning",
    },
    {
        "id": "L005",
        "pattern": "MATRIX_PULL 报'room_id 与 sender 参数未传入'",
        "guidance": "参数可传顶层或 action_parameters；完全缺失时 OPS 回退计划请求上下文（2026-09-01 commit 56728b4 修复）",
        "status": "superseded",
        "superseded_note": "已修复：两层读取 + 上下文回填",
        "severity": "info",
    },
    {
        "id": "L006",
        "pattern": "SERVICE_CONTROL 报'缺少 system_name 和 service_name'",
        "guidance": "SERVICE_CONTROL 步骤必须显式带 service_name（真实前端服务是 crypto-trader-web，不是 crypto-frontend）；系统级计划缺省时 OPS 按包名前缀在服务表内推断（commit 2cbd7ab）",
        "status": "active",
        "severity": "warning",
    },
    {
        "id": "L007",
        "pattern": "引用了服务表中不存在的服务名（如 crypto-frontend）",
        "guidance": "服务名以 pack facts 区块为准（OPS DB 实时组装）；指令文件中的服务名历史记录不可信",
        "status": "active",
        "severity": "warning",
    },
    {
        "id": "L008",
        "pattern": "换 agent 后沿用上一代 workspace 的旧规则与失败结论",
        "guidance": "接入新 agent 前先拉 context pack 对齐事实；旧 workspace 记忆中与 pack 冲突的内容以 pack 为准",
        "status": "active",
        "severity": "warning",
    },
    {
        "id": "L009",
        "pattern": "宿主 agent 自身的工具审批门弹出 [XXXXXX] approve 短码拦截 ops.integration.* 调用",
        "guidance": "宿主审批门（如 zeroclaw/openclaw 的 auto_approve 配置）需把接入层工具加入白名单并重启 daemon；[短码] 是宿主工具审批，与 OPS 发版审批（中文完整短语「批准 <动作> <system>@<env> <指纹8>」）是两套体系，不要拿宿主短码去映射 OPS 计划",
        "status": "active",
        "severity": "warning",
    },
    {
        "id": "L010",
        "pattern": "消息附件与文件中心已有包是否同一个——靠文件名猜测（同名不同版本会误判）",
        "guidance": "scan_media_events 返回 already_in_file_center + file_center_package（按事件指纹 source_message_key 精确匹配，非文件名）；list_packages 也输出 source_message_key。附件已入库时直接建不含 MATRIX_PULL 的计划引用既有包；同名但 already_in_file_center=false 的是新附件，必须拉取",
        "status": "active",
        "severity": "warning",
    },
    {
        "id": "L011",
        "pattern": "测试环境受益人计划含 MATRIX_PULL 时 temporary_grant_id 为 null，无法自审批整链",
        "guidance": "MATRIX_PULL 已纳入临时自审批动作集（2026-09-02 commit 6bdeeba）；授权 request 时 allowed_actions 需含 MATRIX_PULL 才覆盖全链。旧授权（动作集不含 MATRIX_PULL）仍有效但只覆盖不含拉取的计划——或者先确认包已在文件中心（见 L010）走无拉取计划",
        "status": "active",
        "severity": "info",
    },
    {
        "id": "L012",
        "pattern": "工具调用被策略拒绝（403）后不回报、直接结束轮次，房间零输出",
        "guidance": "任何工具调用失败（403/400/404/超时）都必须用 message 工具把失败原因与下一步回报到房间。OPS 的拒绝信息本身就是给用户的可执行结论，例如 'Ad-hoc remote exec approval is disabled (allow_exec_remote_tool=false)'（→ 找管理员开开关）、'命令未通过安全护栏：...'（→ 按提示改命令）、'Tool token does not allow production operations'（→ 找管理员开 allow_prod）。禁止静默结束轮次",
        "status": "active",
        "severity": "warning",
    },
    {
        "id": "L013",
        "pattern": "要在服务器上临时装包/起服务，却去用 prepare_service_control 或 ops.exec_remote",
        "guidance": "prepare_service_control 只按受控变量生成服务控制命令，明确不允许注入任意命令行；ops.exec_remote 对 AI token 是 L4 硬阻断。需要任意命令时用 ops.approval.prepare_exec（前提：管理员已开启 allow_exec_remote_tool），命令须匹配白名单模板；装 docker 这类复合操作有专用模板 docker_install_official_repo",
        "status": "active",
        "severity": "info",
    },
    {
        "id": "L014",
        "pattern": "要求开启/关闭 trace（调试日志）时，去改服务器 .env、或在 update_command 里写死变量前缀，或以为 restart 就能生效",
        "guidance": "trace 这类开关按次注入：SERVICE_CONTROL 步骤的 action_parameters.env 里给 {'<开关名>': 'true'}（开关名见 facts.systems[].service_env_flags，如 system→SYSTEM_TRACE、transaction→TRANSACTION_TRACE；不传即默认 false）。env 只在 up -d 创建/重建容器时插值——必须用 control_action=update（pull+up）或 start，restart 不重建容器所以无效；复合 update_command 由 OPS 统一加 export 前缀覆盖整条链，不要自己往命令里塞变量。按次开启不粘滞：之后任何不带 env 的更新会把它关掉，要常开只能改服务器 .env",
        "status": "active",
        "severity": "warning",
    },
    {
        "id": "L015",
        "pattern": "执行计划 FAILED/PARTIAL_FAILED 后房间一句话都没有，agent 直接换个计划重新建单执行",
        "guidance": "失败回执先发、再谈重做。execute_plan 返回后按状态分派：FAILED/PARTIAL_FAILED → 立刻把 reply_template（含每步 ✅/❌/⏳ 与 failure_reason）原样发到房间作为唯一失败回报，再 save_lesson 回写踩坑，最后等用户明确表态才谈重建；房间没有失败回执之前禁止创建/执行任何新计划。2026-11-16 事故：计划 e4a46a04d9e0…（工单 277BC5BC）上传步骤因 targets 缺失失败，附件已实际拉取入库、房间却零输出，操作人员只看到第二次执行的成功回执，无法判断上一次是否需要善后",
        "status": "active",
        "severity": "critical",
    },
]

# ──────────────────────────────────────────────────────────────
# 内置流程编排（flow guides）
# ──────────────────────────────────────────────────────────────

FLOW_GUIDES: dict[str, dict[str, Any]] = {
    "frontend-release": {
        "flow_id": "frontend-release",
        "title": "前端发版（Matrix 附件）",
        "trigger": "同一消息内：附件（<FRONTEND_PACKAGE>）+ @agent + 含'发版/前端/更新'或系统路由关键词",
        "verified": "2026-09-01 zeroclaw 元指令版端到端验证通过（完整链路：pack → flow guide → resolve → prepare_plan → 批准 → execute_plan → 上传 SHA 一致 + www.sh 执行成功）",
        "atomic": True,
        "parameterized": True,
        "default_system": "crypto-trader",
        "steps": [
            {
                "n": 1,
                "tool": "ops.matrix.scan_media_events",
                "purpose": "确认附件事件是否已入库（already_in_file_center 字段按事件指纹精确判定，非文件名——见 L010）",
                "args_hint": {"room_id": "<消息所在房间>", "sender": "<发送者>", "filename": "<FRONTEND_PACKAGE>"},
                "on_skip": "already_in_file_center=true 且 file_center_package.sha256 非空 → 附件已入库，建不含 MATRIX_PULL 的计划直接引用既有包（见 L011 两条路径）；false → 新附件，计划需含 MATRIX_PULL 步骤",
            },
            {
                "n": 2,
                "tool": "ops.routing.resolve_message_target",
                "purpose": "签发路由票据（绑定房间/消息/发送者/摘要）",
                "args_hint": {
                    "message_text": "<触发消息原文，一字不差>",
                    "message_context": "五字段：channel=matrix/channel_account_id=default/conversation_id=<消息所在房间>/message_id=<消息ID>/sender_id=<发送者>",
                },
                "must_follow": "不传 content_sha256；同一轮内立即进入下一步，禁止停下回报'票据已签发'",
            },
            {
                "n": 3,
                "tool": "ops.approval.prepare_plan",
                "purpose": "创建审批计划（一次审批覆盖上传+更新）",
                "args_hint": {
                    "message_context": "<resolve 返回的 message_context 原样>",
                    "routing_ticket": "<resolve 返回的 ticket_ref 短引用，形如 ref:xxxxxxxx（推荐）；也可传 ticket 完整票据>",
                    "system_name": "<resolve 返回的 system_name>",
                    "environment": "test",
                    "steps": "见 steps_template（FILE_UPLOAD + SERVICE_CONTROL 两步，依赖链）",
                },
            },
            {
                "n": 4,
                "tool": "(matrix 回复)",
                "purpose": "把 prepare_plan 返回的 reply_template 原样发到房间，等待审批人批准（房间只发这一条：不要再发第二条状态汇报/参数明细/过程复述）",
            },
            {
                "n": 5,
                "tool": "ops.approval.execute_plan",
                "purpose": "审批人回复「批准 <短语>」后立即执行（默认异步：拿到受理回执后只发这一条并结束本轮，不要 wait_job/轮询）",
                "args_hint": {
                    "plan_id": "<prepare_plan 返回>",
                    "short_code": "<审批消息里的完整短语>",
                    "room_id": "<审批消息所在房间>",
                    "approver_matrix_id": "<审批人 Matrix ID>",
                    "prod_confirm_text": "<prepare_plan 返回的 prod_confirm_text；生产环境必填>",
                },
                "must_follow": (
                    "禁止以'缺少原始上下文'为由停止——四个参数全部在审批消息中；"
                    "生产环境（environment=prod）时 prepare_plan 会返回 prod_confirm_text"
                    "（固定从句「我确认生产操作」），审批人必须在同一条消息里连同短语一起给出，"
                    "execute_plan 必须原样回传该字段——第 4 层防护（strict_prod_confirmation）"
                    "会独立校验，缺了会被拒绝"
                ),
            },
        ],
        "steps_template": {
            "FILE_UPLOAD": {
                "step_key": "step-1-upload",
                "action_type": "FILE_UPLOAD",
                "parameters": {
                    # targets 必须放步骤顶层（2026-11-16 事故：只写在 action_parameters
                    # 里、计划级又为空 → 审批回执显示"目标：无"、执行到上传步骤才抛错）
                    "targets": "<TARGETS>",
                    "action_parameters": {
                        "package_name": "<FRONTEND_PACKAGE>",
                        "remote_path": "<DEPLOY_PATH>/<FRONTEND_PACKAGE>",
                        "overwrite": True,
                        "confirm_path": "<DEPLOY_PATH>/<FRONTEND_PACKAGE>",
                    },
                },
            },
            "SERVICE_CONTROL": {
                "step_key": "step-2-update",
                "action_type": "SERVICE_CONTROL",
                "parameters": {
                    "action_parameters": {
                        "control_action": "update",
                        "system_name": "<SYSTEM>",
                        "service_name": "<SERVICE>",
                        "targets": "<TARGETS>",
                        "compose_dir": "<DEPLOY_PATH>",
                    }
                },
                "dependencies": ["step-1-upload"],
            },
        },
        "hard_rules": [
            "拉取与部署必须一个计划一次审批（禁止第二个计划）",
            "SERVICE_CONTROL 必须带真实服务名（以 facts 区块为准）",
            "ai_reason 建议携带包更新时间 package_updated_at=YYYY-MM-DD HH:MM:SS",
        ],
    },
    "service-restart": {
        "flow_id": "service-restart",
        "title": "服务重启（单动作）",
        "trigger": "消息含系统路由关键词（见 facts.routing_keywords）+ 重启意图",
        "atomic": True,
        "steps": [
            {
                "n": 1,
                "tool": "ops.routing.resolve_message_target",
                "purpose": "路由 + 签发票据",
                "args_hint": {"message_text": "<消息原文>", "message_context": "五字段"},
                "must_follow": "不传 content_sha256",
            },
            {
                "n": 2,
                "tool": "ops.approval.prepare_plan",
                "purpose": "创建重启审批计划",
                "args_hint": {
                    "message_context": "<resolve 返回值原样>",
                    "routing_ticket": "<resolve 返回的 ticket_ref 短引用，形如 ref:xxxxxxxx（推荐）；也可传 ticket 完整票据>",
                    "system_name": "<resolve.system_name>",
                    "environment": "test",
                    "steps": "单步 SERVICE_CONTROL：control_action=restart + system_name/service_name（见 facts）+ targets",
                },
            },
            {"n": 3, "tool": "(matrix 回复)", "purpose": "reply_template 原样发房间等待批准（房间只发这一条：不要再发第二条状态汇报/参数明细/过程复述）"},
            {
                "n": 4,
                "tool": "ops.approval.execute_plan",
                "purpose": "批准后立即执行（默认异步：拿到受理回执后只发这一条并结束本轮，不要 wait_job/轮询）",
                "args_hint": {"plan_id": "<prepare 返回>", "short_code": "<审批短语>", "room_id": "<房间>", "approver_matrix_id": "<审批人>"},
            },
        ],
        "steps_template": {},
        "hard_rules": ["服务名以 facts 区块为准，不要臆测"],
    },
    "service-update": {
        "flow_id": "service-update",
        "title": "服务更新（拉镜像 + 重建容器；支持按次 env 开关、多服务一次审批）",
        "trigger": "更新/升级/拉取最新镜像部署/批量发版（含多服务清单）意图；或消息含'开 trace / trace 模式 / 调试日志 / 临时改变量'等按次开关诉求",
        "atomic": True,
        "parameterized": True,
        "default_system": "crypto-trader",
        "steps": [
            {
                "n": 1,
                "tool": "ops.routing.resolve_message_target",
                "purpose": "路由 + 签发票据（这是本流程的第一个工具调用：直接调它，不要先 tool_search/tool_describe）",
                "args_hint": {"message_text": "<消息原文>", "message_context": "五字段"},
                "must_follow": "不传 content_sha256；resolve 返回后同轮继续 prepare_plan，不要停在中途汇报",
            },
            {
                "n": 2,
                "tool": "ops.approval.prepare_plan",
                "purpose": "创建服务更新审批计划：一个计划包含本次全部服务的 SERVICE_CONTROL 步骤",
                "args_hint": {
                    "message_context": "<resolve 返回值原样>",
                    "routing_ticket": "<resolve 返回的 ticket_ref 短引用，形如 ref:xxxxxxxx（推荐）；也可传 ticket 完整票据>",
                    "system_name": "<resolve.system_name>",
                    "environment": "<消息指定的实际环境：test / test-real / virtual / prod，不要写死 test>",
                    "steps": "单个服务：一个 SERVICE_CONTROL（control_action=update + system_name/service_name（见 facts）+ targets）；多个服务：每服务一个 SERVICE_CONTROL step，全部放进同一个 steps 数组。需要按次开关（如 trace）时在该步 action_parameters.env 里给 {'<开关名>': 'true'}（开关名见 facts.service_env_flags，不传即默认 false）",
                },
            },
            {"n": 3, "tool": "(matrix 回复)", "purpose": "reply_template 原样发房间等待批准（房间只发这一条：不要再发第二条状态汇报/参数明细/过程复述）"},
            {
                "n": 4,
                "tool": "ops.approval.execute_plan",
                "purpose": "批准后立即执行（pull → up -d 重建容器，env 在重建时插值生效；默认异步：拿到受理回执后只发这一条并结束本轮，不要 wait_job/轮询）",
                "args_hint": {"plan_id": "<prepare 返回>", "short_code": "<审批短语>", "room_id": "<房间>", "approver_matrix_id": "<审批人>"},
            },
        ],
        "steps_template": {
            "SERVICE_CONTROL": {
                "step_key": "step-1-update",
                "action_type": "SERVICE_CONTROL",
                "parameters": {
                    "action_parameters": {
                        "control_action": "update",
                        "system_name": "<SYSTEM>",
                        "service_name": "<本次要更新的服务名，见 facts.systems[].services>",
                        "targets": "<本次服务在目标环境的服务器列表，见 facts.systems[].service_targets>",
                        "env": {"<开关名，见 facts.service_env_flags>": "true"},
                    }
                },
            },
        },
        "hard_rules": [
            "直接按本流程调用工具：第 1 步 ops.routing.resolve_message_target，第 2 步 ops.approval.prepare_plan。工具名、参数名已在本流程给出，不要再 tool_search / tool_describe / skills_read 去发现工具，不要重复调 get_context_pack，也不要再调 list_services / list_servers / list_environments 查目标——facts 已给全量：服务名看 facts.systems[].services，开关名看 facts.systems[].service_env_flags，targets 看 facts.systems[].service_targets[<服务名>][<环境>]。一次 get_context_pack + 一次 get_flow_guide(flow_id=service-update) 足够，之后直接进第 1 步",
            "多服务一次计划一次审批：本次消息列出的每个服务各建一个 SERVICE_CONTROL step，全部放进同一个 steps 数组；step_key 全计划唯一（如 step-1-system、step-2-trader …），dependencies 与 step_key 同级（写在 step 顶层，不是 parameters 里），除第一步外都依赖前一步；不要为每个服务单独 prepare / 审批 / execute",
            "服务名与开关名以 facts 区块为准（facts.systems[].services / facts.systems[].service_env_flags），不要臆测；消息里的开关叫法（如 debug）在 facts 里没有登记时，不得自造变量名，先向用户确认对应哪个已登记开关，或按用户已确认的开关执行",
            "environment 用消息指定的实际环境（facts 里存在的环境名，如 test / test-real / virtual / prod），不要写死 test；不确定时先从 facts 或历史成功记录确认，不要臆造环境名",
            "带开关的更新：control_action 必须是 update（重建容器 env 才插值生效），开关写在对应步骤 parameters.action_parameters.env 里 {'<开关名>':'true'}；restart 不重建容器，传 env 也不生效。开关按次生效、不粘滞，下一次不带 env 的 update 会关掉",
            "targets 用 facts.systems[].service_targets[<服务名>][<环境>]（服务级清单）；不要用系统级环境并集，也不要用前端流程的 targets 占位符——它可能包含未部署该服务的机器",
            "复合 update_command 由 OPS 统一加 export 前缀覆盖整条链，不要自己往命令里塞变量或改服务器 .env",
            "如果批准被拒（批准人不在该计划的授权审批人列表 / 临时授权不覆盖该环境）：这是审批权限问题，不是链路失败。查 ops.approval.temporary_access detail=summary 或请授权审批人核对，把原因用一条简短消息告知房间并请授权的审批人发批准短语；不要重复 prepare 同一请求，也不要换 plan 重试",
            "回执即房间唯一消息：reply_template 原样发一条，不要再补发第二条（目标机 / env / 步骤参数 / 关键点解释）——要明细请看 OPS 执行计划详情页",
            "批准后 execute_plan 默认异步：拿到 accepted=true 受理回执只把 reply_template 发到房间并结束本轮，不要 wait_job / 反复 get_job_status；只有用户问进度或收到完成通知才 get_job_status(job_id) 并原样发 job.result.reply_template",
        ],
    },
    "package-pull-release": {
        "flow_id": "package-pull-release",
        "title": "拉包 + 发布（MATRIX_PULL 路径）",
        "trigger": "用户要求从 Matrix 房间拉包并部署/发布",
        "atomic": True,
        "steps": [
            {
                "n": 1,
                "tool": "ops.routing.resolve_message_target",
                "purpose": "路由 + 签发票据",
                "args_hint": {"message_text": "<消息原文>", "message_context": "五字段"},
                "must_follow": "不传 content_sha256",
            },
            {
                "n": 2,
                "tool": "ops.approval.prepare_plan",
                "purpose": "一次审批覆盖拉取+发布",
                "args_hint": {
                    "message_context": "<resolve 返回值原样>",
                    "routing_ticket": "<resolve 返回的 ticket_ref 短引用，形如 ref:xxxxxxxx（推荐）；也可传 ticket 完整票据>",
                    "system_name": "<resolve.system_name>",
                    "environment": "test",
                    "steps": "step-1-pull → MATRIX_PULL（room_id/sender 可省，回退计划上下文）；step-2 → RELEASE，dependencies=[step-1-pull]",
                },
            },
            {"n": 3, "tool": "(matrix 回复)", "purpose": "reply_template 原样发房间等待批准（房间只发这一条：不要再发第二条状态汇报/参数明细/过程复述）"},
            {
                "n": 4,
                "tool": "ops.approval.execute_plan",
                "purpose": "批准后立即执行（拉取入库 → 回填 package_name → 发布；默认异步：拿到受理回执后只发这一条并结束本轮，不要 wait_job/轮询）",
                "args_hint": {"plan_id": "<prepare 返回>", "short_code": "<审批短语>", "room_id": "<房间>", "approver_matrix_id": "<审批人>"},
            },
        ],
        "steps_template": {
            "MATRIX_PULL": {
                "step_key": "step-1-pull",
                "action_type": "MATRIX_PULL",
                "parameters": {"minutes": 15, "filename": "<包名>"},
            },
            "RELEASE": {
                "step_key": "step-2-release",
                "action_type": "RELEASE",
                "parameters": {},
                "dependencies": ["step-1-pull"],
            },
        },
        "hard_rules": [
            "MATRIX_PULL 拉到的 package_name 自动回填依赖它的 RELEASE，无需预知包名",
            "禁止为拉取单独创建第二个计划",
        ],
    },
    "dovo-bg-release": {
        "flow_id": "dovo-bg-release",
        "title": "Dovo 后台蓝绿发版（区域轮换）",
        "trigger": "dovo + 区域词（pak/bgd/tha/idn/ind/印度/孟加拉/泰国）+ 更新/发版/后台/server.zip 附件",
        "verified": "2026-09-03 设计落地（六段式：探测→上传→binupdate→pm2 验证→portupdate 切换→复验+自动回滚）",
        "atomic": True,
        "parameterized": True,
        "default_system": "dovo",
        "steps": [
            {
                "n": 1,
                "tool": "ops.matrix.scan_media_events",
                "purpose": "附件 server.zip 是否已在文件中心（already_in_file_center 事件指纹判定，见 L010）",
                "args_hint": {"room_id": "<消息所在房间>", "sender": "<发送者>", "filename": "<包名>"},
                "on_skip": "already_in_file_center=true → 计划不含 MATRIX_PULL；false → 需含 MATRIX_PULL",
            },
            {
                "n": 2,
                "tool": "ops.routing.resolve_message_target",
                "purpose": "签发路由票据（区域词路由到 dovo-{region}）",
                "args_hint": {
                    "message_text": "<触发消息原文>",
                    "message_context": "五字段（channel=matrix/channel_account_id=default/conversation_id=<房间>/message_id=<消息ID>/sender_id=<发送者>）",
                },
                "must_follow": "同一轮内立即 prepare_plan，禁止停下回报",
            },
            {
                "n": 3,
                "tool": "ops.approval.prepare_plan",
                "purpose": "一次审批覆盖全链（拉取入库 + 逐台蓝绿更新）",
                "args_hint": {
                    "message_context": "<resolve 返回>",
                    "routing_ticket": "<resolve 返回的 ticket_ref 短引用，形如 ref:xxxxxxxx（推荐）；也可传 ticket 完整票据>",
                    "system_name": "dovo",
                    "service_name": "dovo-<REGION>",
                    "environment": "test",
                    "steps": "见 steps_template",
                },
            },
            {
                "n": 4,
                "tool": "(matrix 回复)",
                "purpose": "reply_template 原样发房间，等审批人批准（房间只发这一条：不要再发第二条状态汇报/参数明细/过程复述）",
            },
            {
                "n": 5,
                "tool": "ops.approval.execute_plan",
                "purpose": "批准后执行：每台独立六段式，汇报切换结果（默认异步：拿到受理回执后只发这一条并结束本轮，不要 wait_job/轮询）",
                "args_hint": {
                    "plan_id": "<prepare 返回>",
                    "short_code": "<审批消息完整短语>",
                    "room_id": "<审批消息所在房间>",
                    "approver_matrix_id": "<审批人>",
                },
            },
        ],
        "steps_template": {
            "MATRIX_PULL": {
                "step_key": "step-1-pull",
                "action_type": "MATRIX_PULL",
                "parameters": {"minutes": 15, "filename": "<包名>"},
            },
            "SERVICE_CONTROL": {
                "step_key": "step-2-bg-update",
                "action_type": "SERVICE_CONTROL",
                "parameters": {
                    "action_parameters": {
                        "control_action": "bg-update",
                        "system_name": "dovo",
                        "service_name": "dovo-<REGION>",
                        "targets": "<resolve 返回 targets（组内全部服务器）>",
                    }
                },
                "dependencies": ["step-1-pull"],
            },
        },
        "hard_rules": [
            "SERVICE_CONTROL 的 control_action 固定为 bg-update（六段式蓝绿，不要用普通 update）",
            "<REGION> 从触发消息的区域词映射（pak/bgd/tha/idn/ind/印度→孟加拉/泰国等），service_name 必须是 pack facts 列出的 dovo-* 服务之一（L007：不臆测服务名）",
            "包名固定 server.zip（binupdate.sh 就地处理）；文件中心入库后 package_name 自动回填",
            "targets 用 resolve 返回的组内全部服务器（含 bak 服务器）",
            "执行器运行时现探 active/standby——计划参数绝不写死目录角色",
        ],
    },
    "dovo-frontend-release": {
        "flow_id": "dovo-frontend-release",
        "title": "Dovo 前端发版（dist.zip + www.sh）",
        "trigger": "dovo + 前端/dist.zip 附件 + 更新/发版",
        "verified": "复用 generic_frontend 既有链路（与 crypto-trader-web 同构，2026-09-01 验证）",
        "atomic": True,
        "parameterized": True,
        "default_system": "dovo",
        "steps": [
            {
                "n": 1,
                "tool": "ops.matrix.scan_media_events",
                "purpose": "dist.zip 附件是否已在文件中心（L010 事件指纹判定）",
                "args_hint": {"room_id": "<房间>", "sender": "<发送者>", "filename": "<包名>"},
            },
            {
                "n": 2,
                "tool": "ops.routing.resolve_message_target",
                "purpose": "签发路由票据（路由到 dovo-web）",
                "args_hint": {
                    "message_text": "<触发消息原文>",
                    "message_context": "五字段",
                },
            },
            {
                "n": 3,
                "tool": "ops.approval.prepare_plan",
                "purpose": "一次审批覆盖全链（拉取 + 上传 /data/www + www.sh 执行）",
                "args_hint": {
                    "message_context": "<resolve 返回>",
                    "routing_ticket": "<resolve 返回的 ticket_ref 短引用，形如 ref:xxxxxxxx（推荐）；也可传 ticket 完整票据>",
                    "system_name": "dovo",
                    "service_name": "dovo-web",
                    "environment": "test",
                    "steps": "与 frontend-release flow 的 FILE_UPLOAD + SERVICE_CONTROL(update) 同构",
                },
            },
            {
                "n": 4,
                "tool": "(matrix 回复)",
                "purpose": "reply_template 原样发房间，等批准（房间只发这一条：不要再发第二条状态汇报/参数明细/过程复述）",
            },
            {
                "n": 5,
                "tool": "ops.approval.execute_plan",
                "purpose": "批准后执行，汇报 www.sh 结果与 front_version（默认异步：拿到受理回执后只发这一条并结束本轮，不要 wait_job/轮询）",
                "args_hint": {
                    "plan_id": "<prepare 返回>",
                    "short_code": "<审批短语>",
                    "room_id": "<房间>",
                    "approver_matrix_id": "<审批人>",
                },
            },
        ],
        "steps_template": {
            "MATRIX_PULL": {
                "step_key": "step-1-pull",
                "action_type": "MATRIX_PULL",
                "parameters": {"minutes": 15, "filename": "<包名>"},
            },
            "FILE_UPLOAD": {
                "step_key": "step-2-upload",
                "action_type": "FILE_UPLOAD",
                "parameters": {
                    "action_parameters": {
                        "package_name": "<包名>",
                        "remote_path": "/data/www/dist.zip",
                        "overwrite": True,
                        "confirm_path": "/data/www/dist.zip",
                    }
                },
                "dependencies": ["step-1-pull"],
            },
            "SERVICE_CONTROL": {
                "step_key": "step-3-www",
                "action_type": "SERVICE_CONTROL",
                "parameters": {
                    "action_parameters": {
                        "control_action": "update",
                        "system_name": "dovo",
                        "service_name": "dovo-web",
                        "targets": "<resolve 返回 targets>",
                    }
                },
                "dependencies": ["step-2-upload"],
            },
        },
        "hard_rules": [
            "remote_path 固定 /data/www/dist.zip（www.sh 就地处理固定名）",
            "front_version 由 www.sh 内部维护（14 位时间戳），执行器无需处理",
        ],
    },
    "ad-hoc-exec": {
        "flow_id": "ad-hoc-exec",
        "title": "临时远程命令执行（装包 / 起服务 / 一次性排障）",
        "trigger": "同一消息内 @agent + 明确的服务器操作诉求（如『给 4 台量化服务器装 docker』『看下这几台 docker 状态』『查 /opt 占用』），且不属于发版/回滚/巡检既有流程",
        "atomic": True,
        "parameterized": True,
        "default_system": "crypto-trader",
        "default_environment": "prod",
        "prerequisite": "需管理员先开启 allow_exec_remote_tool（默认关闭）。未开启时 prepare_exec 返回 403 'Ad-hoc remote exec approval is disabled'——这是配置结论，不是故障，不要反复重试",
        "steps": [
            {
                "n": 1,
                "tool": "ops.routing.resolve_message_target",
                "purpose": "签发路由票据（绑定房间/消息/发送者/摘要）",
                "args_hint": {
                    "message_text": "<触发消息原文，一字不差>",
                    "message_context": "五字段：channel=matrix/channel_account_id=default/conversation_id=<消息所在房间>/message_id=<消息ID>/sender_id=<发送者>",
                },
                "must_follow": "不传 content_sha256；同一轮内立即进入下一步，禁止停下回报'票据已签发'",
            },
            {
                "n": 2,
                "tool": "ops.approval.prepare_exec",
                "purpose": "冻结命令/目标/超时，创建一次性审批工单",
                "args_hint": {
                    "message_context": "<resolve 返回的 message_context 原样>",
                    "routing_ticket": "<resolve 返回的 ticket_ref 短引用，形如 ref:xxxxxxxx（推荐）；也可传 ticket 完整票据>",
                    "system_name": "<resolve 返回的 system_name>",
                    "environment": "prod（生产）或 test",
                    "targets": ["<目标服务器名>", "<...>"],
                    "command": "<要执行的单行 shell 命令>",
                    "timeout": 120,
                },
                "must_follow": "allowlist 模式下命令必须匹配管理员白名单模板（apt_update / apt_install_packages / docker_readonly / systemctl_service_status / system_status_probe / docker_install_official_repo）；不匹配时按 403 返回的原因改命令，不要试图绕过护栏",
            },
            {
                "n": 3,
                "tool": "(matrix 回复)",
                "purpose": "把 prepare_exec 返回的 reply_template 原样发到房间（卡片含逐字命令、命令 SHA256、超时、风险提示），等待审批人批准（房间只发这一条：不要再发第二条状态汇报/参数明细/过程复述）",
            },
            {
                "n": 4,
                "tool": "ops.approval.execute",
                "purpose": "审批人回复「批准<短语>」后立即执行（逐目标串行、不自动重试），再把结果回报房间",
                "args_hint": {
                    "approval_id": "<prepare_exec 返回>",
                    "short_code": "<审批消息里的完整短语>",
                    "room_id": "<审批消息所在房间>",
                    "approver_matrix_id": "<审批人 Matrix ID>",
                },
            },
        ],
        "hard_rules": [
            "命令以逐字形式冻结在审批卡片上（OPS 自动渲染），审批通过后原样执行——执行时不允许改命令",
            "不自动重试：部分目标失败时保留逐目标明细（成功数/失败数/各机 stdout+stderr），需重跑请重新提交审批",
            "生产环境破坏性命令（rm -r/-f、mkfs、dd、关机重启、改密、清空防火墙、prune 等）一律拒绝，非生产环境需显式 allow_destructive=true",
            "禁止用 ops.exec_remote 承接此类需求：该工具对 AI token 保持 L4 硬阻断，仅管理员会话可用",
            "工单不应继续时（命令拼错、需求撤回、审批人否决）用 ops.approval.reject 把该单动作工单置为 REJECTED 终态（幂等，需 ops:write）；执行计划用 ops.approval.reject_plan——两者不可混用，也不要用 execute 去消费一个不该执行的单",
        ],
    },
}


def _sha256_of(payload: Any) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


# ──────────────────────────────────────────────────────────────
# facts 组装（DB 实时读取——agent 永远拿不到不存在的服务名）
# ──────────────────────────────────────────────────────────────


def _assemble_facts(db) -> dict[str, Any]:
    """facts 全自动化（Phase 3）：systems + approvers + environments，全部 OPS DB 实时组装。

    - systems：每系统 services（服务表）+ service_env_flags（按次开关名及默认值）+
      service_targets（按环境的服务级目标服务器）+ rooms/approvers（message_routing）+
      routing keywords
    - approvers：跨系统去重的审批人清单（channel/channel_account_id/sender_id）
    - environments：SystemEnvironment 表中启用环境
    agent 拿到的永远是真实存在的服务名/房间/审批人——不存在的配置进不了 pack。
    """
    from app.db.models import Service, System, SystemEnvironment

    systems: list[dict[str, Any]] = []
    approver_index: dict[str, dict[str, Any]] = {}
    for system in db.query(System).order_by(System.name).all():
        routing = system.message_routing or {}
        rooms = [
            str(room.get("conversation_id") or "").strip()
            for room in (routing.get("rooms") or [])
            if room.get("conversation_id")
        ]
        approvers = []
        for appr in (routing.get("approvers") or []):
            entry = {
                "channel": str(appr.get("channel") or "").strip(),
                "channel_account_id": str(appr.get("channel_account_id") or "default").strip(),
                "sender_id": str(appr.get("sender_id") or "").strip(),
            }
            if entry["sender_id"]:
                approvers.append(entry)
                key = f"{entry['channel']}:{entry['channel_account_id']}:{entry['sender_id']}"
                approver_index[key] = entry
        service_rows = (
            db.query(Service).filter(Service.system_name == system.name).order_by(Service.name).all()
        )
        services = sorted(svc.name for svc in service_rows)
        # 按次开关名（template_variables.env_flags）：agent 必须知道"哪个服务支持哪个开关、
        # 默认值是什么"，否则只会凭记忆猜变量名（如 system→SYSTEM_TRACE、transaction→TRANSACTION_TRACE）。
        service_env_flags: dict[str, dict[str, str]] = {}
        # 服务级目标服务器（servers_by_env）：SERVICE_CONTROL 的 targets 权威来源。
        # 不暴露它，agent 只能拿系统级环境并集——会把只部署在 A 机的服务推到 B 机。
        service_targets: dict[str, dict[str, list[str]]] = {}
        for svc in service_rows:
            tvars = svc.template_variables if isinstance(svc.template_variables, dict) else {}
            flags = tvars.get("env_flags")
            if isinstance(flags, dict) and flags:
                service_env_flags[svc.name] = {str(k): str(v) for k, v in flags.items()}
            per_env = tvars.get("servers_by_env")
            if isinstance(per_env, dict) and per_env:
                service_targets[svc.name] = {
                    str(env_name): _server_ids(raw if isinstance(raw, list) else [raw])
                    for env_name, raw in per_env.items()
                }
        systems.append(
            {
                "name": system.name,
                "services": services,
                "service_env_flags": service_env_flags,
                "service_targets": service_targets,
                "rooms": rooms,
                "approvers": [a["sender_id"] for a in approvers if a["channel"] == "matrix"],
                "routing_keywords": [str(k) for k in (routing.get("keywords") or [])][:20],
            }
        )
    try:
        environments = [
            str(row[0])
            for row in db.query(SystemEnvironment.name)
            .distinct()
            .order_by(SystemEnvironment.name)
            .all()
        ]
    except Exception:
        environments = []
    return {
        "systems": systems,
        "approvers": list(approver_index.values()),
        "environments": environments,
    }


def _assemble_capabilities(db, ctx) -> dict[str, Any]:
    """工具清单 + MCP annotations 映射（补充①：readOnly=!write、destructiveHint=risk=high）。"""
    from app.services.tool_registry import registry

    listed = registry.list_tools(db, ctx, include_disabled=False, include_schema=False, limit=2000)
    tools = []
    for tool in listed.get("tools", []):
        tools.append(
            {
                "name": tool["name"],
                "title": tool.get("title", ""),
                "risk": tool.get("risk", ""),
                "write": bool(tool.get("write", False)),
                "mcp_annotations": {
                    "readOnly": not bool(tool.get("write", False)),
                    "destructiveHint": str(tool.get("risk", "")) == "high",
                    "idempotentHint": str(tool.get("risk", "")) == "low",
                },
            }
        )
    return {
        "tool_count": len(tools),
        "tools": tools,
        "tolerances": TOLERANCES,
        "forbidden": FORBIDDEN,
    }


def _assemble_lessons(db) -> list[dict[str, Any]]:
    """教训库：DB（agent 回写 + 人工录入）优先，静态内置兜底合并。

    - DB active/superseded 记录取正文；pending 只计数不入正文（防污染）
    - 内置教训始终在场（代码演进的一部分）；DB 中存在同 pattern 的
      active/superseded 记录时以 DB 为准（内置项可被人工 supersede 覆盖）
    """
    lessons: list[dict[str, Any]] = []
    seen_patterns: set[str] = set()
    try:
        from app.db.models import AgentLesson

        rows = (
            db.query(AgentLesson)
            .filter(AgentLesson.status.in_(["active", "superseded"]))
            .order_by(AgentLesson.created_at)
            .all()
        )
        for row in rows:
            item = {
                "id": row.id,
                "pattern": row.pattern,
                "guidance": row.guidance,
                "status": row.status,
                "severity": row.severity or "info",
                "origin": row.origin,
            }
            if row.status == "superseded":
                item["superseded_note"] = row.superseded_note or ""
            lessons.append(item)
            seen_patterns.add(row.pattern.strip())
    except Exception:
        lessons = []
    for builtin in LESSONS:
        if builtin["pattern"].strip() in seen_patterns:
            continue  # DB 同 pattern 记录优先
        lessons.append(dict(builtin))
    return lessons


def save_lesson(
    db,
    *,
    pattern: str,
    guidance: str,
    evidence: str = "",
    severity: str = "info",
    agent_name: str = "unknown",
) -> dict[str, Any]:
    """agent 回写教训：默认 pending（管理端确认后 active 对所有 agent 生效）。

    幂等：同 pattern 的 pending/active 记录存在时更新而非新增。
    ID 分配：查 DB 与内置教训的最大 L 序号 + 1。
    """
    from datetime import datetime, timezone

    from app.db.models import AgentLesson

    pattern_clean = (pattern or "").strip()
    guidance_clean = (guidance or "").strip()
    if not pattern_clean or not guidance_clean:
        raise ValueError("pattern 与 guidance 均不能为空")

    existing = (
        db.query(AgentLesson)
        .filter(AgentLesson.pattern == pattern_clean, AgentLesson.status.in_(["pending", "active"]))
        .order_by(AgentLesson.created_at.desc())
        .first()
    )
    if existing:
        existing.guidance = guidance_clean
        existing.evidence = (evidence or "").strip() or existing.evidence
        existing.severity = severity if severity in {"info", "warning"} else existing.severity
        existing.agent_name = agent_name
        existing.updated_at = datetime.now(timezone.utc)
        db.commit()
        return {"lesson_id": existing.id, "updated": True, "status": existing.status}

    max_num = 0
    for row in db.query(AgentLesson.id).all():
        raw = str(row[0] or "")
        if raw.startswith("L") and raw[1:].isdigit():
            max_num = max(max_num, int(raw[1:]))
    for builtin in LESSONS:
        raw = str(builtin.get("id") or "")
        if raw.startswith("L") and raw[1:].isdigit():
            max_num = max(max_num, int(raw[1:]))
    new_id = f"L{max_num + 1:03d}"

    row = AgentLesson(
        id=new_id,
        pattern=pattern_clean,
        guidance=guidance_clean,
        evidence=(evidence or "").strip() or None,
        severity=severity if severity in {"info", "warning"} else "info",
        status="pending",
        origin="agent",
        agent_name=agent_name,
    )
    db.add(row)
    db.commit()
    return {
        "lesson_id": new_id,
        "updated": False,
        "status": "pending",
        "note": "已入待确认队列（pending）；管理端确认后进入 active 对所有 agent 生效",
    }


def build_context_pack(db, ctx, *, agent_name: str = "default", channel: str = "matrix") -> dict[str, Any]:
    """组装 AgentContextPack。revision = 全内容哈希，缓存协议的键。"""
    facts = _assemble_facts(db)
    capabilities = _assemble_capabilities(db, ctx)
    # 工具名 → 能力映射（capability_sequence join 用）
    tool_map = {t["name"]: t for t in capabilities["tools"]}
    flows = [
        {
            "flow_id": flow["flow_id"],
            "title": flow["title"],
            "trigger": flow["trigger"],
            "flow_revision": _sha256_of(flow),
            "capability_sequence": build_capability_sequence(flow, tool_map),
        }
        for flow in FLOW_GUIDES.values()
    ]
    pack = {
        "agent_name": agent_name,
        "channel": channel,
        "capabilities": capabilities,
        "facts": facts,
        "flows": flows,
        "lessons": _assemble_lessons(db),
    }
    if channel == "heartbeat":
        pack["heartbeat_ops"] = _assemble_heartbeat_ops(db)
    pack["pack_revision"] = _sha256_of(
        {k: v for k, v in pack.items() if k != "pack_revision"}
    )
    return pack


_PLACEHOLDER_PATTERN = re.compile(r"<(SYSTEM|SERVICE|FRONTEND_PACKAGE|TARGETS|DEPLOY_PATH)>")


def _server_ids(value: Any) -> list[str]:
    """把服务器清单规范化为 ID 字符串列表。

    数据库里同一字段存在两种历史写法——字符串列表（如 43.106.8.111-量化测试 - 2）
    与 dict 列表（如 [{"id": "..."}]）。两种都必须能解析：早期只认 dict，
    导致 SystemEnvironment 用字符串写法时 <TARGETS> 永远渲染不出来
    （agent 拿到字面量占位符，只能自己猜目标服务器）。
    """
    ids: list[str] = []
    for item in (value or []):
        if isinstance(item, dict):
            sid = str(item.get("id") or item.get("name") or "").strip()
        elif isinstance(item, str):
            sid = item.strip()
        else:
            sid = ""
        if sid:
            ids.append(sid)
    return ids


def _flow_binding_values(db, system_name: str, environment: str = "") -> dict[str, Any]:
    """按系统从 DB 解析占位符实值——服务名/部署路径/目标服务器全部实时读取，
    agent 永远拿不到 DB 里不存在的配置（与 facts 同一防线）。

    `environment` 非空时优先取该环境的目录与服务器（crypto-trader 的
    `test-real`：后端 `/data/crypto-trader-test-real`，前端仍在 `/data/web`
    但换跑 `./test-real.sh`）；为空保持旧行为。
    """
    from app.db.models import Service, System, SystemEnvironment
    from app.domain.environments import env_candidate_keys

    values: dict[str, Any] = {"SYSTEM": system_name, "SERVICE": "", "DEPLOY_PATH": "", "TARGETS": []}
    system = db.query(System).filter(System.name == system_name).first()
    if system is None:
        return values
    # SERVICE：系统内 name 含 "web"/"frontend"/"前端" 的服务，否则取 display_name
    # 含"前端"者；再退而取首个服务（模板流程的主目标）
    services = db.query(Service).filter(Service.system_name == system_name).order_by(Service.name).all()
    frontend = None
    for svc in services:
        if any(tag in svc.name.lower() for tag in ("web", "frontend")):
            frontend = svc
            break
    if frontend is None:
        for svc in services:
            if "前端" in (svc.display_name or ""):
                frontend = svc
                break
    if frontend is None and services:
        frontend = services[0]
    if frontend is not None:
        values["SERVICE"] = frontend.name
        template_vars = getattr(frontend, "template_variables", None) or {}
        if not isinstance(template_vars, dict):
            template_vars = {}
        deploy_path = template_vars.get("deploy_path") or ""
        if environment:
            env_overlay = (template_vars.get("environments") or {}).get(environment)
            if isinstance(env_overlay, dict) and env_overlay.get("deploy_path"):
                deploy_path = env_overlay.get("deploy_path")
        values["DEPLOY_PATH"] = str(deploy_path or "").rstrip("/")
        values["FRONTEND_PACKAGE"] = f"{frontend.name}.tar.gz"
        # TARGETS 三级回退：服务自身 servers → 服务 servers_by_env[<环境>]（本部署的
        # 权威清单）→ 系统环境 servers。每级都用 _server_ids 兼容字符串/dict 两种写法。
        values["TARGETS"] = _server_ids(getattr(frontend, "servers", None))
        if not values["TARGETS"]:
            per_env = template_vars.get("servers_by_env")
            if isinstance(per_env, dict):
                keys = env_candidate_keys(environment) if environment else []
                for key in keys + ["test", "prod"]:
                    picked = _server_ids(per_env.get(key) or [])
                    if picked:
                        values["TARGETS"] = picked
                        break
    if not values["TARGETS"]:
        env_query = db.query(SystemEnvironment).filter(
            SystemEnvironment.system_name == system_name
        )
        env_row = None
        if environment:
            # 按环境名精确命中（含历史别名写法）再回退 test。
            for key in env_candidate_keys(environment):
                env_row = env_query.filter(SystemEnvironment.name == key).first()
                if env_row is not None:
                    break
        if env_row is None:
            env_row = env_query.filter(SystemEnvironment.name == "test").first()
        if env_row is not None:
            values["TARGETS"] = _server_ids(env_row.servers)
    return values


def render_flow_guide(db, flow_id: str, system_name: str = "", environment: str = "") -> dict[str, Any] | None:
    """返回 flow guide 并按 system_name 实例化占位符。

    - 未传 system_name → 用 flow 的 default_system（向后兼容：zeroclaw 现行
      调用拿到的仍是 crypto-trader 实例）
    - 占位符全部从 DB 实时解析；系统不存在时占位符原样保留并附 hint
    - flow_revision 只对模板计算（实例化值不进 revision——配置变更由
      pack_revision 的 facts 区块感知）
    """
    guide = FLOW_GUIDES.get(flow_id)
    if guide is None:
        return None
    result = copy.deepcopy(guide)
    system_name = (system_name or guide.get("default_system") or "").strip()
    rendered_system = bool(system_name)
    if not result.get("parameterized"):
        # 无占位符的流程（service-restart/package-pull-release）原样返回
        result["flow_revision"] = _sha256_of(guide)
        return result

    values = _flow_binding_values(db, system_name, environment) if system_name else {}
    missing = not values.get("SERVICE")
    resolved_system = system_name if rendered_system and values.get("SERVICE") else ""

    def _sub(obj: Any) -> Any:
        if isinstance(obj, str):
            def _replace(m: "re.Match[str]") -> str:
                key = m.group(1)
                if key in values and values[key] not in ("", []):
                    if key == "TARGETS":
                        return json.dumps(values[key], ensure_ascii=False)
                    return str(values[key])
                return m.group(0)  # 未解析的占位符原样保留
            return _PLACEHOLDER_PATTERN.sub(_replace, obj)
        if isinstance(obj, list):
            return [_sub(x) for x in obj]
        if isinstance(obj, dict):
            return {k: _sub(v) for k, v in obj.items()}
        return obj

    result = _sub(result)
    # TARGETS 占位符是字符串，渲染后需要还原成 JSON 数组。
    # 2026-11-16：targets 现在可能出现在步骤顶层（FILE_UPLOAD 等），
    # 不再只出现在 SERVICE_CONTROL 的 action_parameters 里，改成逐步骤通用还原。
    template = result.get("steps_template") or {}
    for step_def in template.values():
        if not isinstance(step_def, dict):
            continue
        params = step_def.get("parameters") or {}
        for holder in (params, params.get("action_parameters")):
            if isinstance(holder, dict) and isinstance(holder.get("targets"), str):
                try:
                    holder["targets"] = json.loads(holder["targets"])
                except (ValueError, TypeError):
                    pass
    if resolved_system:
        result["rendered_for_system"] = resolved_system
    elif system_name:
        result["render_warning"] = (
            f"系统 {system_name} 未找到可发版的前端服务（服务表内无匹配），"
            "占位符原样保留——请核对 pack facts 区块的服务清单后重试。"
        )
    result["flow_revision"] = _sha256_of(guide)
    return result


def get_flow_guide(flow_id: str) -> dict[str, Any] | None:
    """返回流程编排定义（模板，未实例化）；不存在返回 None。"""
    guide = FLOW_GUIDES.get(flow_id)
    if guide is None:
        return None
    result = dict(guide)
    result["flow_revision"] = _sha256_of(guide)
    return result


# ──────────────────────────────────────────────────────────────
# 流程 ↔ MCP 能力序关联（2026-09-03 设计 ①②）
# ──────────────────────────────────────────────────────────────


def build_capability_sequence(flow: dict[str, Any], tool_map: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """把 flow 的步骤序与 registry 工具能力 join 成结构化能力序。

    设计原则：
    - 能力属性（write/risk/scopes）全部从 tool_map 实时取，绝不手工
      标注进 flow 定义——杜绝映射漂移（工具属性变化由 pack_revision 感知）
    - flow 定义只承载语义信息（phase/on_fail/auto_approve_class），这些
      是工具属性推导不出来的业务事实
    - 审批门自动识别：tool 以 "(matrix" 开头的步骤即人工审批门
    - 两层表达：本序描述 agent 每轮的工具调用层；计划动作层（真正的
      风险所在）由 sub_actions 携带，风险由审批短语+自审批动作集决定
    """
    seq: list[dict[str, Any]] = []
    for s in flow.get("steps", []):
        tool = str(s.get("tool") or "")
        entry: dict[str, Any] = {"n": s.get("n"), "tool": tool}
        if tool and not tool.startswith("("):
            t = tool_map.get(tool)
            if t is not None:
                entry["write"] = bool(t.get("write", False))
                entry["risk"] = t.get("risk", "")
                scopes = t.get("scopes") or []
                if scopes:
                    entry["scopes"] = scopes
            else:
                # 工具名不在 registry——标记漂移，CI 校验会逮住
                entry["drift"] = "tool not in registry"
        if s.get("phase"):
            entry["phase"] = s.get("phase")
        if s.get("on_fail"):
            entry["on_fail"] = s.get("on_fail")
        if tool.startswith("(matrix"):
            entry["approval_gate"] = True
            entry["note"] = "人工审批门：OPS 侧审批，非工具调用"
        if s.get("auto_approve_class"):
            entry["auto_approve_class"] = s.get("auto_approve_class")
        if seq:
            seq[-1].setdefault("next", s.get("n"))
        seq.append(entry)
    # 计划动作层（steps_template 的 action_type 序 + 依赖链）
    tmpl = flow.get("steps_template") or {}
    if tmpl:
        action_order = []
        for key, spec in tmpl.items():
            if not isinstance(spec, dict):
                continue
            action_order.append({
                "step_key": spec.get("step_key") or key,  # 依赖引用 spec 顶层 step_key
                "action_type": spec.get("action_type", key),
                "depends_on": spec.get("dependencies", []),
            })
        entry = {
            "n": "plan",
            "tool": "(execution_plan)",
            "note": "审批计划动作层：风险所在，由审批短语+自审批动作集把关",
            "sub_actions": action_order,
        }
        seq.append(entry)
    return seq


def list_flow_ids() -> list[str]:
    return sorted(FLOW_GUIDES)


# ──────────────────────────────────────────────────────────────
# Phase 3：契约自动化——样例与真实口径的机器校验
# ──────────────────────────────────────────────────────────────


def _step_param_reader_keys() -> dict[str, set[str]]:
    """各 action_type 执行器实际读取的参数键（含两级读取与别名）。

    与 plan_executor 的 _pick_step_param / handler 口径保持同步——
    这里是契约快照，测试用它对齐 steps_template，漂移即测试失败。
    """
    return {
        "MATRIX_PULL": {"room_id", "sender", "minutes", "filename", "system", "service", "overwrite"},
        "FILE_UPLOAD": {"package_name", "remote_path", "overwrite", "confirm_path", "local_path", "targets"},
        "SERVICE_CONTROL": {
            "control_action", "system_name", "system", "service_name", "service",
            "targets", "environment", "compose_dir", "compose_service", "compose_args", "env",
        },
        # RELEASE 的 system_name/service_name 是**逐步**读取的（plan_executor._release_handler：
        # params.get("service_name") or plan.service_name），因此一个计划可以按服务拆分多个
        # RELEASE 步骤，实现"一次审批、批量发版多个服务"。2026-09-11 前此处漏列，导致
        # 批量发版只能退化为"一个服务一个计划"。
        "RELEASE": {
            "package_name", "release_name", "rollback_point", "targets", "environment",
            "system_name", "service_name", "action_parameters",
        },
        "ROLLBACK": {"release_name", "rollback_point", "targets"},
        "HEALTH_CHECK": {"service_name", "system_name", "targets"},
        "DML": {"connection", "sql", "confirm_text"},
        "PACKAGE_CLEANUP": {"system_name", "service_name", "keep_last", "dry_run"},
    }


def validate_flow_guide_contract(db, ctx) -> dict[str, Any]:
    """机器校验 flow guide 契约（Phase 3 核心）：

    1. steps[].tool 引用的工具必须真实注册（消灭"按记忆调用不存在工具"）
    2. args_hint 的键必须是工具 input_schema 的 properties 子集
       （占位值 <xxx> 允许；schema 不含该键 = 漂移，报错）
    3. steps_template 的参数键必须是执行器读取口径的子集
       （消灭"样例参数与执行器读取不一致"的 C 类根因）
    返回 {"ok": bool, "violations": [...]}；CI/测试用它消灭样例漂移。
    """
    from app.services.tool_registry import registry

    violations: list[str] = []
    listed = registry.list_tools(db, ctx, include_disabled=False, include_schema=True, limit=2000)
    schema_by_name = {t["name"]: t.get("input_schema") or {} for t in listed["tools"]}

    def _registered_schema(tool_name: str):
        """返回工具的 input_schema；工具存在但当前策略下不可见时仍返回其 schema。

        ``list_tools`` 受策略过滤（例如管理员关闭某类别开关、或 EXEC_REMOTE 的
        kill switch 未开启时，工具不在可见列表内）。此时 flow guide 引用它是
        「当前不可用」而非「按记忆调用不存在工具」——前者是配置状态，后者才是
        契约漂移。用 ``registry.get``（只看 registered + enabled）区分两者，
        同时仍用真实 schema 校验 args_hint。
        """
        if tool_name in schema_by_name:
            return schema_by_name[tool_name]
        try:
            return registry.get(tool_name).input_schema or {}
        except Exception:
            return None

    reader_keys = _step_param_reader_keys()
    for flow_id, flow in FLOW_GUIDES.items():
        for step in flow.get("steps", []):
            tool_name = str(step.get("tool") or "")
            if not tool_name.startswith("ops."):
                continue  # (matrix 回复) 等非工具步骤
            schema = _registered_schema(tool_name)
            if schema is None:
                violations.append(f"{flow_id}#{step['n']}: 工具未注册 {tool_name}")
                continue
            props = set((schema.get("properties") or {}).keys())
            for key in (step.get("args_hint") or {}):
                if key not in props:
                    violations.append(f"{flow_id}#{step['n']}: args_hint 键 {key} 不在 {tool_name} schema")

        for action_type, template in (flow.get("steps_template") or {}).items():
            params = (template.get("parameters") or {})
            nested = params.get("action_parameters")
            keys = set((nested or params).keys())
            allowed = reader_keys.get(action_type)
            if allowed is None:
                continue
            for key in keys:
                if key not in allowed:
                    violations.append(
                        f"{flow_id} steps_template.{action_type}: 参数键 {key} 不在执行器读取口径 {sorted(allowed)}"
                    )
    return {"ok": not violations, "violations": violations}


def validate_capability_annotations(db, ctx) -> dict[str, Any]:
    """MCP annotations 与 registry risk/write 字段同步校验（补充① CI 化）。

    对比两份推导：pack 组装用的映射函数 vs registry 字段直接推导——
    两者不一致即漂移（映射函数被改坏/字段语义变化都会被逮住）。
    """
    from app.services.tool_registry import registry

    violations: list[str] = []
    listed = registry.list_tools(db, ctx, include_disabled=False, include_schema=False, limit=2000)
    for tool in listed["tools"]:
        name = tool["name"]
        write = bool(tool.get("write", False))
        risk = str(tool.get("risk", ""))
        # registry 字段直接推导（期望值）
        expected_readonly = not write
        expected_destructive = risk == "high"
        expected_idempotent = risk == "low"
        # pack 组装路径（_assemble_capabilities 的映射函数复算）
        actual = _annotation_for(tool)
        if actual["readOnly"] is not expected_readonly:
            violations.append(f"{name}: readOnly={actual['readOnly']} 但 write={write}")
        if actual["destructiveHint"] is not expected_destructive:
            violations.append(f"{name}: destructiveHint 与 risk={risk} 不符")
        if actual["idempotentHint"] is not expected_idempotent:
            violations.append(f"{name}: idempotentHint 与 risk={risk} 不符")
    return {"ok": not violations, "violations": violations}


def _annotation_for(tool: dict[str, Any]) -> dict[str, bool]:
    """与 _assemble_capabilities 完全相同的映射（复制即契约：改一处不改另一处
    会被 validate_capability_annotations 逮住）。"""
    return {
        "readOnly": not bool(tool.get("write", False)),
        "destructiveHint": str(tool.get("risk", "")) == "high",
        "idempotentHint": str(tool.get("risk", "")) == "low",
    }


def validate_capability_sequence(db, ctx) -> dict[str, Any]:
    """流程 ↔ MCP 能力序关联全面校验（设计 ③ CI 化）。

    四层校验，任何一层漂移都会被逮住：
    1. 名称 join：全部 FLOW_GUIDES 步骤工具名必须在 registry——
       新增/改名工具后忘更新 flow 会在这里暴露
    2. 能力一致性：capability_sequence 的 write/risk 与 registry 复算
       一致（build_capability_sequence 直接 join，此处独立复算防映射函数被改坏）
    3. 审批门唯一：每条 flow 恰好一个 approval_gate（(matrix 步骤）——
       多门=审批链断裂（agent 卡在中间），零门=风险未把关
    4. 动作层合法：steps_template 的 action_type 必须在 plan_executor
       STEP_HANDLERS 注册表内；依赖引用的 step_key 必须存在于模板内
    """
    from app.services.plan_executor import STEP_HANDLERS
    from app.services.tool_registry import registry

    listed = registry.list_tools(db, ctx, include_disabled=False, include_schema=False, limit=2000)
    tool_map = {t["name"]: t for t in listed["tools"]}

    violations: list[str] = []
    for fid, flow in FLOW_GUIDES.items():
        # 1+2 名称 join 与能力一致性
        seq = build_capability_sequence(flow, tool_map)
        gates = 0
        for s in seq:
            tool = s.get("tool", "")
            # 3 审批门计数（在 continue 之前——(matrix 步骤不查 registry）
            if s.get("approval_gate"):
                gates += 1
            if s.get("drift"):
                violations.append(f"{fid}#{s.get('n')}: 工具 {tool} 不在 registry")
                continue
            if not tool or tool.startswith("("):
                continue
            t = tool_map.get(tool)
            if t is None:
                continue
            if s.get("write") is not None and s.get("write") != bool(t.get("write", False)):
                violations.append(f"{fid}#{s.get('n')}: write={s.get('write')} 与 registry {t.get('write')} 不符")
            if s.get("risk") is not None and s.get("risk") != str(t.get("risk", "")):
                violations.append(f"{fid}#{s.get('n')}: risk={s.get('risk')} 与 registry {t.get('risk')} 不符")
        # 3 审批门唯一性
        if gates != 1:
            violations.append(f"{fid}: 审批门数量 {gates}（应为 1——零门=风险未把关，多门=审批链断裂）")
        # 4 动作层合法性
        tmpl = flow.get("steps_template") or {}
        known_keys = set()
        for key, spec in tmpl.items():
            if not isinstance(spec, dict):
                continue
            known_keys.add(spec.get("step_key") or key)
        for key, spec in tmpl.items():
            if not isinstance(spec, dict):
                continue
            at = spec.get("action_type", key)
            if at not in STEP_HANDLERS:
                violations.append(f"{fid}.{key}: action_type {at} 不在 STEP_HANDLERS")
            for dep in spec.get("dependencies", []):
                if dep not in known_keys:
                    violations.append(f"{fid}.{key}: 依赖 {dep} 不在模板 step_key 集合 {sorted(known_keys)}")
    # 5 流程管理 DB 关联：pipelines.flow_guide_id 必须 ∈ FLOW_GUIDES
    #    （软引用完整性——flow 被删/改名后 DB 残留指向会在这里暴露）
    try:
        from app.db.models import Pipeline

        for p in db.query(Pipeline).all():
            fgid = (p.flow_guide_id or "").strip()
            if not fgid:
                continue  # 未关联不违规（老数据可空），但关联了就必须合法
            if fgid not in FLOW_GUIDES:
                violations.append(f"pipeline[{p.name}]: flow_guide_id={fgid} 不在 FLOW_GUIDES")
    except Exception:
        pass  # Pipeline 表不存在（全新库首启前）时跳过
    return {"ok": not violations, "violations": violations, "flows_checked": len(FLOW_GUIDES)}


# ──────────────────────────────────────────────────────────────
# Phase 4：heartbeat_ops——审批催办闭环（openclaw 家族 HEARTBEAT.md/cron 消费）
# ──────────────────────────────────────────────────────────────


def _assemble_heartbeat_ops(db, *, approver_sender_ids: list[str] | None = None) -> dict[str, Any]:
    """组装定时巡检面数据：待审批/即将超时计划 + 巡检异常摘要。

    agent 把本区块写进宿主 HEARTBEAT.md / cron 任务，周期拉取后在需要时
    向房间催办——审批不再静默过期（15 分钟 TTL 一过就没人记得）。
    """
    from datetime import datetime, timedelta, timezone

    from app.db.models import ExecutionPlan

    # 数据卫生：先把过期未批的计划转终态 EXPIRED（expire_stale 幂等，无人
    # 周期调用时历史计划会一直挂在 PENDING_APPROVAL 里污染催办数据）
    try:
        from app.services.execution_plan import ExecutionPlanService

        ExecutionPlanService(db).expire_stale()
    except Exception:
        pass

    now = datetime.now(timezone.utc)
    pending_rows = (
        db.query(ExecutionPlan)
        .filter(ExecutionPlan.status == "PENDING_APPROVAL")
        .order_by(ExecutionPlan.created_at)
        .all()
    )
    items: list[dict[str, Any]] = []
    for plan in pending_rows:
        expires = plan.expires_at
        minutes_left = None
        if expires is not None:
            try:
                exp = expires if expires.tzinfo else expires.replace(tzinfo=timezone.utc)
                minutes_left = int((exp - now).total_seconds() // 60)
            except Exception:
                minutes_left = None
        created = plan.created_at
        try:
            age_minutes = int(
                (now - (created if created.tzinfo else created.replace(tzinfo=timezone.utc))).total_seconds() // 60
            )
        except Exception:
            age_minutes = None
        item = {
            "plan_id": plan.id,
            "system_name": plan.system_name,
            "service_name": plan.service_name,
            "environment": plan.environment,
            "room_id": plan.room_id,
            "age_minutes": age_minutes,
            "expires_at": expires.isoformat() if expires else None,
            "minutes_left": minutes_left,
        }
        if minutes_left is not None and minutes_left <= 0:
            item["state"] = "expired"
        elif minutes_left is not None and minutes_left <= 5:
            item["state"] = "expiring"
        else:
            item["state"] = "pending"
        if approver_sender_ids and plan.request_sender_id:
            item["requested_by"] = plan.request_sender_id
        items.append(item)

    pending = [i for i in items if i["state"] == "pending"]
    expiring = [i for i in items if i["state"] == "expiring"]
    expired = [i for i in items if i["state"] == "expired"]

    ops: dict[str, Any] = {
        "approval_reminders": {
            "pending": pending,
            "expiring_soon": expiring,
            "expired": expired,
        },
        "generated_at": now.isoformat(),
        "instructions": (
            "催办动作：在 plan 的 room_id 房间发一条提醒（@ 审批人 + 短语前8位 + 剩余分钟），"
            "expiring_soon 优先；expired 的计划不再催办（终态，等用户重新触发）。"
            "没有待审批计划时保持沉默——不要发空消息。"
        ),
    }
    try:
        from app.db.models import InspectionIssue

        critical_issues = (
            db.query(InspectionIssue)
            .filter(InspectionIssue.status.in_(["open", "acknowledged"]))
            .order_by(InspectionIssue.created_at.desc())
            .limit(10)
            .all()
        )
        ops["inspection_alerts"] = [
            {
                "issue_id": issue.id,
                "title": (issue.title or issue.description or "")[:80],
                "severity": issue.severity,
                "status": issue.status,
            }
            for issue in critical_issues
        ]
    except Exception:
        ops["inspection_alerts"] = []
    return ops
