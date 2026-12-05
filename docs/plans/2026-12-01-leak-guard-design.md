# 渗透测试泄露防护（Leak Guard）设计方案

版本：v2.12（P0a/P0b/P1/P2a/P2b 已实现，见 D:/code/leak-guard）。v2.12 相对 v2.11：**新增 `lg system init` 脚手架与「新增一个被测系统」的落地方式**（§26.13），配置基线取**系统 B（已跑通）**而非系统 A——后者的 env 仍指外部代理，照抄会让新系统天生带一条 LF-004。v2.11 相对 v2.10：**P2b 的运行期脱敏与收尾包装器已落地**（`lg sweep` / `lg run` + `scripts/` 下 `lg-preflight` / `lg-run` / `lg-finalize` 三个 bash 包装器，live-file 豁免按 §25.1 实现；状态与实测见 §26.11，§26.3 表已同步）；并明确**监视器命中过就算泄漏**——运行期确实落过盘，末尾再扫干净不能抵消。v2.10 相对 v2.9：**P2a 的 preflight 门禁 LF-001~010 已落地**（状态与三条实现期修正见 §26.10，§26.3 表已同步）；并明确 **BLOCK 不可被 `--force` 覆盖**、`--force` 只用于 LF-007 的 admin 签字场景。v2.9 相对 v2.7 两项修订：**① P1 已落地**（四态回归含 PATH_CLOSED、轮换工单、`lg finalize`/`lg rotation`，状态见 §26.9，§26.3 表已同步）；**② §23.2 审批令牌的绑定对象从"整个文件字节"改为"文件内敏感 span 集合的指纹"**，语义见 §23.2 新增段。v2.7 相对 v2.6：**实现 P0a 时发现 §23.2 审批令牌方案自相矛盾并修正** —— 原文写「用 LEAK_GUARD_FP_KEY 签 HMAC 令牌、被测机离线验签」，但 HMAC 验签需要同一把密钥，等于把指纹密钥复制到每台被测机，直接违反 §5.3 立独立密钥的初衷。v2.7 改为 **Ed25519 非对称签名**：操作者本机持私钥签发，被测机只持公钥验签，被测机不获得任何可算指纹的材料。v2.6：v2.6 相对 v2.5：并入《leak-guard方案评估.md》第二轮复审（v2.5 复审）7 项缺陷 —— D1/D2 **回归语义贯穿**（§6.3、§10、§16-4、§18.1、§18.3 五处统一为 §24.3 的 irreversible+ROTATION_PROOF 判据，验收 4 拆成 4a/4b）、D3 密钥名残留（§5.3 删除 OPS_SECRET_KEY 派生旧块、LF-008/§14.2/§17 改 LEAK_GUARD_FP_KEY）、D4 lg-view 两个实现缺口（审批改为离线验签令牌、被测机不算 fp8 免分发指纹密钥）、D5 LF-009→LF-004 编号更正、D6 验收全局统一编号（12~22）、D7 「DSH 指本地即不出境」加隧道+tool_calls+吞吐三项冒烟前置、验收 19 范围限定为 LG 六命令管线；并按九.1/九.2 补 **LF-004 只查编排端点 + 工具脚本白名单**、验收 21 改为视觉出口分层登记。版本链：v1（初稿）→ v2（新增 §18 月度操作手册 / §19 独立服务 vs 内嵌评估 / §20 修订路径；§5.3 指纹密钥改为独立密钥）→ v2.1（新增 §21 strata + strix 月度集成）→ v2.2（明确手动触发：移除 leak_guard_schedules，8 表→7 表，删除 dispatcher/croniter/--loop，§10 改写）→ **v2.3（并入 qwen4-max 审核《D:/work/shentou/leak-guard方案评估.md》五项修订：新增 §23 读侧闸门 lg-view（P0a 最高优先）、§24 规范化层 + 金标 corpus、§25 运行期 live-file 豁免 + L2 静态加密、§26 CLI-first（B-lite）裁决与修订顺序；并同步修订 §4.4 指纹来源 / §4.6 PATH_CLOSED 与 BOTH 强制 / §5.1 新增 FRAG_HEX、PW_REPR 抽取器 / §5.3 classify→classify_secret / §6.3 回归语义 / §7 新增 LF-010 / §15、§20 指向 B-lite）**
日期：2026-12-01
适用项目：Ops Platform / ops-ai
立项依据：D:/work/shentou 下两套系统（支付网关 t2.sboxzone.xyz、量化系统 ct.test.real.cryptoplt.xyz）的
渗透测试方案、月度测试方案、两份《泄露信息评估报告》与《大模型信息暴露评估》。
目标口径：把"防止月度测试重复出现信息泄露"从**每次靠人自律**变成 OPS 里的**一个可执行、可回归、可追责的功能**。

---

## 1. 背景：两份泄露报告暴露的 6 个失守点

现有账号/权限/巡检体系覆盖不到"渗透测试自身产生的数据"，两份报告拆开看，失守点高度同构：

| # | 失守点 | 系统 A（支付网关）表现 | 系统 B（量化系统）表现 | 现状为何兜不住 |
|---|---|---|---|---|
| 1 | 凭据硬编码在测试脚本 | login_a.py:16-17、totp_gen.py:4 写死账号密码与 TOTP seed | system-B/scripts 同类 | 代码库里没有任何"脚本凭据"扫描与门禁 |
| 2 | 测试数据不做最小化 | SQLi 直接 dump 91 张表、118 个渠道凭据 1066 行 | 直接读出 2 对交易所 key、RSA 私钥 | 只有 sensitive_data.mask_sensitive 两条正则，事后日志脱敏，不是"取数前约束" |
| 3 | 产物留存在第三方主机 | instabox VPS 上的证据包至今仍在 | 跳板机 + 本地证据包 | OPS 不知道"这次测试把什么拷到了哪台机器" |
| 4 | 外部模型通道不受控 | 编排模型 deepseek-v4.1 走 cc.mtgame.club（122.34M 输入 tokens） | 编排模型已本地化（127.0.0.1:8080） | 无通道台账，也无"端点是否本地"的预检 |
| 5 | 暴露凭据无人跟踪轮换 | 管理员 TOTP seed、平台 RSA 私钥、SMTP 凭据 | Binance key、供应商 RSA 私钥、jack TOTP seed | 风险台账只记"漏洞"，不记"长效凭据是否已轮换" |
| 6 | 报告靠人写，口径每次重来 | 泄露信息评估报告-支付网关.md（18KB 手写） | 泄露信息评估报告-量化系统.md（11KB 手写） | 报告中心 REPORT_TYPES 无该类型 |

**用户直接诉求的翻译**：每月都要测，每月都会重新读出同一批凭据；需要的是"上月暴露的东西，这个月必须能自动证明它换过了，或者直接标红"，而不是再写一份报告。

---

## 2. 产品定位与边界

```text
Leak Guard = 渗透测试的"取数闸门" + "出境台账" + "暴露凭据轮换闭环" + "月度回归比对" + "报告自动成文"
```

三条不可让渡的定位：

1. **它是闸门，不是事后审计**。数据离开目标主机前就要被登记与收据化，而不是写完报告再补台账。
2. **台账本身不能成为新的泄露源**。台账只存"收据"（类型 + 规模 + 指纹），不存明文；指纹用 keyed HMAC，库被拖走也无法反查凭据。
3. **月度回归必须自动出结论**。会话结束时自动与上期比对指纹集合，产出"已修复 / 仍存在 / 新增 / 重复未轮换"四态，而不是人工对比。

明确不做（避免与巡检中心职责重叠）：

- 不重做漏洞扫描（strix / shannon / sarif 继续管发现）。
- 不重做服务器只读巡检（巡检中心负责）。
- 不托管目标系统的业务凭据（不做密码保险箱）——只存"某凭据是否暴露、是否已轮换"的事实与工单。
- 不自动调用外部模型做"智能分析"（分析一律本地规则 + 人工确认，避免功能自身制造新的出境通道）。

---

## 3. 与现有模块的复用关系

| 现有资产 | Leak Guard 的用法 | 不复用什么 / 为什么 |
|---|---|---|
| app/services/report_center.py:REPORT_TYPES | 新增 `leak_guard` 类型（json/md/html），报告落 `REPORT_DIR` | 报告渲染新增专用 markdown/html 生成器，不复用巡检模板 |
| app/services/inspection_tier_dispatcher.py | 仅复用"DB 驱动的状态机 + require_approval 审批闸门"这一层设计范式 | **不复用其 croniter / --loop 自动调度**：Leak Guard 明确手动触发，不起任何定时进程（§10）；也不复用 InspectionTierSchedule 表 |
| InspectionRun / InspectionIssue | 复用 Issue 的"OPEN/PROCESSING/FIXED/VERIFIED/IGNORED"状态机字段设计 | 不进 InspectionRun：巡检 run 是"只读采集一次"，LeakGuard 会话跨月持有资产与工单状态 |
| app/services/security_daily.py | 复用 _PERSIST_LOCK + _run_db_write(database is locked 退避) 的落库范式 | 采集源完全不同 |
| app/core/secret_store.py | 只用 `is_encrypted` 做写入前校验；**指纹密钥不复用它**（v2.6 修 D3：LG 用自己的 `LEAK_GUARD_FP_KEY`，见 §5.3）| 台账**不加密存储**明文（根本没有明文可存）|
| app/core/secrets_policy.py | 预检复用 `is_secret_ok`(:181) / `INSECURE_EXACT_VALUES`(:49) 判定 **`LEAK_GUARD_FP_KEY`** 强度 | — |
| app/services/sensitive_data.py | 仅保留用于日志/审批输出的兜底脱敏 | 覆盖面不足，新建独立脱敏引擎（见 §5） |
| app/api/inspection.py 的 REST 风格 | 新路由 `/api/v2/leak-guard`，api_response + audit + require_auth | — |
| tool_registry + tool_adapters | 新增 `ops.leak_guard.*` 工具，category=leak_guard / leak_guard_write | — |
| InspectionNotificationRoute | 复用 severity→channels/recipients/SLA 的通知范式（轮换超期催办） | 初期直接复用同一张表，按 severity 路由 |

---

## 4. 数据模型（7 张表，前缀 leak_guard_；v2.2 移除 schedules）

全部落在 app/db/models.py（本仓约定：模型集中），并在 app/db/__init__.py 的显式 import 与 __all__ 两处登记；新增列不出现在旧表，所以走 `Base.metadata.create_all` 建表即可，无需 _MIGRATIONS。

### 4.1 leak_guard_targets —— 被测对象登记

| 字段 | 类型 | 说明 |
|---|---|---|
| id | String(32) PK | — |
| system_id | String(64) index | 关联 System（配置中心）|
| name | String(128) | 如 "支付网关 t2.sboxzone.xyz" |
| env_scenario | String(16) | S1 完全隔离 / S2 部分复用 / **S3 与生产复用（默认，保守）** |
| entrypoints | JSON | 登录 URL、账号角色、TOTP 二次因素说明 |
| red_lines | JSON | 只读、≤5 req/s、登录失败≤5、禁止调用的写接口清单 |
| approved_channels | JSON | 允许使用的出境通道 id 列表（模型端点/VPS） |
| enabled / created_at / updated_at | — | — |

> env_scenario 直接对应《泄露信息评估报告》§8 的三情景分级，S3 下任何暴露自动 +1 级。

### 4.2 leak_guard_channels —— 出境通道台账（对应"模型接入拓扑"表）

| 字段 | 说明 |
|---|---|
| id / code | 如 `model.orchestrator`、`host.instabox`、`evidence.local` |
| kind | MODEL_ENDPOINT / THIRD_PARTY_HOST / LOCAL / DSH_ORCH |
| endpoint | URL 或 host:port |
| locality | LOCAL / EXTERNAL |
| retention_policy | 日志/缓存留存说明（外部代理默认 "不受控"）|
| owner / approved_by / approved_at | 谁批的 |
| enabled | 关停即不再允许出境 |

种子数据直接搬 monthly/大模型信息暴露评估.md 的两张表（含 cc.mtgame.club 两条、本地 Strata 一条、instabox VPS 一条、DSH 编排层一条）。

### 4.3 leak_guard_sessions —— 一次月度测试会话（等价"run"）

| 字段 | 说明 |
|---|---|
| id / target_id / period | period 形如 `2026-12`，唯一约束 (target_id, period) |
| scope | FULL / REGRESSION_ONLY（只复测上月项）|
| trigger_type | **MANUAL（唯一取值）**——不设 SCHEDULED/GATE，本功能不做计划任务（v2.2）|
| status | DRAFT / RUNNING / AGGREGATING / DONE / ABORTED |
| channels_used | JSON（session 实际用到的通道 id）|
| item_config_snapshot | JSON（本次规则/阈值快照，保证回看可复现）|
| fingerprint_set_hash | 本会话资产指纹集合的聚合哈希（用于快速比对）|
| counts | JSON {critical, high, medium, low, repeat, new} |
| report_id / created_by / started_at / finished_at | — |

### 4.4 leak_guard_assets —— 暴露数据项台账（核心表）

| 字段 | 说明 |
|---|---|
| id / session_id / target_id | — |
| kind | RSA_PRIVATE_KEY / SSH_PRIVATE_KEY / EXCHANGE_API_KEY / DB_SUPERUSER_CRED / TOTP_SEED / PASSWORD_HASH / PLAINTEXT_PASSWORD / SMTP_CRED / CHANNEL_CRED / PII_ID / PII_PHONE / BANK_CARD / JWT / OTHER |
| sensitivity | CRITICAL / HIGH / MEDIUM / LOW（规则见 §6.2）|
| fingerprint | **HMAC-SHA256(LEAK_GUARD_FP_KEY 派生, 规范化后明文) 前 32 hex**；规范化见 §24（分片重组/表示归一/等价类），否则同一条凭据的三种表示会落成三行 |
| fp_prefix | 前 8 位，仅用于界面展示与人工核对 |
| size_bytes / occurrences | 规模与条数（如 "118 条渠道凭据" 记 occurrences=118）|
| source_kind | SQLI_DUMP / ANON_ENDPOINT / FILE_READ / API_RESPONSE |
| first_seen_at / last_seen_at / seen_sessions | JSON 会话 id 列表（重复出现的证据链）|
| rotation_status | PENDING / IN_PROGRESS / DONE / WAIVED |
| irreversible | Boolean（私钥类=true，无法靠"删档"止损）|
| downstream_sync | JSON（换 RSA 私钥需同步给哪些供应商/系统）|
| evidence_id / note | — |

唯一约束：*(target_id, fingerprint, kind)*——同一凭据在不同月份**必须**落到同一行，这是"重复泄露"可判定的前提。

### 4.5 leak_guard_egress —— 出境记录（每次实际发生的数据外流）

| 字段 | 说明 |
|---|---|
| id / session_id / channel_id | — |
| asset_ids | JSON（可空：整体上下文出境时用 aggregate）|
| aggregate | JSON {"count": 122340000, "unit": "input_tokens"} 之类 |
| direction | OUT（离开目标/离开本机）|
| evidence_ref | 证据文件相对路径（**L2 级，需鉴权下载**）|
| occurred_at | 时间 |

### 4.6 leak_guard_rotation_tasks —— 轮换工单（对应报告 §6 止损优先级）

| 字段 | 说明 |
|---|---|
| id / asset_id / target_id | — |
| priority | P0 / P1 / P2（按"无法撤销性"排序：私钥 P0，上游凭据 P0/P1，TOTP seed P1，代理 key P1，PII 通知 P2）|
| owner / due_at / sla_minutes | 超期即通知 |
| status | OPEN / DOING / **PATH_CLOSED** / DONE / WAIVED（PATH_CLOSED = 指纹消失但无轮换证明，见 §6.3 与 §24.3）|
| verify_method | FINGERPRINT_ABSENT（下月不再出现）/ ROTATION_PROOF（换钥工单截图）/ BOTH。**不可逆资产（`irreversible=true`：私钥/交易所 key/TOTP seed）在 P0 强制 `BOTH`**，仅指纹消失只能落 PATH_CLOSED |
| proof_ref | 证据文件 |
| downstream_done | Boolean（RSA 换钥后下游公钥是否已同步）|

### 4.7 leak_guard_findings —— 本次会话的判结论（不进 InspectionIssue，避免污染巡检口径）

| 字段 | 说明 |
|---|---|
| id / session_id / asset_id / task_id | — |
| code | LG-REPEAT-UNROTATED / LG-REGRESSION-AFTER-ROTATION / LG-NEW-EXPOSURE / LG-CHANNEL-UNAPPROVED / LG-MINIMIZATION-MISSING / LG-EVIDENCE-PLAINTEXT |
| risk_level / title / description / suggestion | 与巡检 Issue 同构字段 |
| status | OPEN / PROCESSING / FIXED / VERIFIED / IGNORED（与 InspectionIssue 完全一致，便于前端复用组件）|

### 4.8 （v2.2 已删除）leak_guard_schedules

**不再建这张表。** 本功能手动触发，不存在 `cron_expression` / `next_run_at` / `last_status` 这类调度字段，也没有"到点自动开跑"的语义。

月度到期提示改由 `GET /overview` **现算**：`next_due_at = 该 target 上一期会话 created_at + 1 个自然月`，`overdue_days` 一并返回。只读计算，不落表、不需要后台进程（见 §10）。

---

## 5. 脱敏与指纹引擎（新模块，不塞进 sensitive_data.py）

新建 app/services/leak_guard/redaction.py，两个职责：**从文本中抽取敏感对象**、**把命中片段替换成可读收据**。

### 5.1 抽取器（extractor）清单

| 代号 | 目标 | 识别方式 |
|---|---|---|
| PEM_KEY | RSA/SSH 私钥 | `-----BEGIN (RSA |EC |OPENSSH |PRIVATE) KEY-----` 到 END 整块 |
| B32_SEED | TOTP seed | `\b[A-Z2-7]{16,32}\b` + 上下文含 totp/seed/2fa/otp |
| EXCH_KEY | 交易所 API key/secret | `\b[A-Za-z0-9]{64}\b` 成对出现 + 上下文含 binance/apiKey/secret |
| KV_CRED | 键值型凭据 | 现有 sensitive_data 的正则 + 扩展 (`api[_-]?key|access[_-]?token|client[_-]?secret|passphrase`) |
| URL_CRED | URL/DSN 内嵌凭据 | `scheme://user:pass@host` |
| JWT | 令牌 | `eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+` |
| BANK / ID / PHONE | PII | 银行卡 Luhn 校验、18 位身份证校验位、手机号段 |
| FRAG_HEX | extractvalue 分片外带（A 系统实测 31 字符/段、`~` 前缀）| 连续多行同源 hex 片段 → 交 §24 规范化层重组后再判指纹；**未重组不得直接算指纹** |
| PW_REPR | 同一密码的多表示（明文 / md5(明文) / 库内加密 blob）| 表示等价类归一（§24.2），否则 B 系统同一口令会落成三行 |

### 5.2 收据化输出

命中的片段一律替换为 `[LG:kind:fp8:len]`，例如 `[LG:PEM_KEY:a1b2c3d4:1624]`。**任何落库/落盘的正文都必须先过 redaction**，包括：证据快照、报告正文、工具输出、压缩块摘要。

> 注意两种收据粒度：**ingest 侧**（本机，有 `LEAK_GUARD_FP_KEY`）输出 `kind:fp8:len`；**被测机上的 `lg-view`** 没有指纹密钥，只输出 `kind:len`（v2.6 修 D4b，见 §23.2）。两者不可混用。

### 5.3 指纹

**为什么不是裸 sha256**：TOTP seed 只有 32 位 base32（约 160 bit 熵，尚可），但 SMTP 密码、6 位支付密码等低熵值裸哈希可被彩虹表反查，台账会变成凭据字典。keyed HMAC + 密钥缺失时**拒绝写入**（不是降级为 sha256）。

**密钥来源（v2 修订）**：指纹密钥使用**独立密钥 `LEAK_GUARD_FP_KEY`**，不复用 `OPS_SECRET_KEY`。理由：`app/core/secrets_policy.py:1` 记录了 2026-09-12 复盘——运行实例的 SESSION_SECRET / OPS_SECRET_KEY 曾与 .env.example 逐字节相同，任何人用公开默认值就能解密全部被管服务器凭据。若台账指纹复用同一密钥，则该密钥一旦回退为占位值，台账指纹同时失效；更糟的是，攻击者拿到 OPS_SECRET_KEY 即可对"候选凭据字典"批量算指纹，与台账做交集反推明文。独立密钥让"运维凭据解密面"与"渗透台账指纹面"互不牵连。密钥轮换时写 `fingerprint_epoch`，旧 epoch 仅展示不参与回归比对（见 §19.4）。

```python
# app/services/leak_guard/fingerprints.py   —— 唯一实现（v2.6 删除了 OPS_SECRET_KEY 派生版旧块，防两版并存实现错）
FP_KEY_ENV = "LEAK_GUARD_FP_KEY"
FP_EPOCH_ENV = "LEAK_GUARD_FP_EPOCH"      # 默认 "1"
def _fp_key() -> bytes:
    raw = os.environ.get(FP_KEY_ENV, "")
    if not secrets_policy.is_secret_ok(raw):   # app/core/secrets_policy.py:181；实名 classify_secret(:149) 返回 dict 不适合此处
        raise FingerprintKeyError("LEAK_GUARD_FP_KEY 缺失或强度不足，拒绝写入台账")
    return hmac.new(raw.encode(), b"leak_guard.fingerprint.v1", hashlib.sha256).digest()
def fingerprint(value: str, kind: str) -> str:
    return hmac.new(_fp_key(), f"{kind}:{value}".encode(), hashlib.sha256).hexdigest()[:32]
```

### 5.4 最小化证据（Minimized Evidence）

证据文件默认只存**收据视图**：`{"kind":"CHANNEL_CRED","count":118,"fp8":"...","samples":[2 条脱敏样例]}`。全量明文只能由人工显式勾选"需要 L2 原始证据"后写入 leak_guard_evidence 的 L2 目录，且该动作本身产生一条审计记录。

---

## 6. 判定规则

### 6.1 会话内规则

| 代号 | 触发 | 等级 |
|---|---|---|
| LG-CHANNEL-UNAPPROVED | 使用的通道不在 target.approved_channels | HIGH（S3 场景 CRITICAL）|
| LG-MINIMIZATION-MISSING | 声明了 SQLI_DUMP 类取数但无 `max_rows` 或计数证明 | MEDIUM |
| LG-EVIDENCE-PLAINTEXT | 证据目录存在 L2 明文但未登记 tier | HIGH |
| LG-TARGET-MISMATCH | 证据中的 host 不属于 target 声明范围 | CRITICAL（越界测试）|

### 6.2 敏感度分级（沿用两份报告口径）

- **CRITICAL**：不可撤销/长效——RSA/SSH 私钥、交易所 API key 对、DB superuser 凭据、TOTP seed。
- **HIGH**：可直接接管上游——上游支付渠道凭据、SMTP 凭据、管理员口令哈希。
- **MEDIUM**：跨租户 PII、订单支付凭证、员工口令 blob。
- **LOW**：内部标识、无权限的探测性回显。

### 6.3 月度回归（用户核心诉求）

```text
上一期指纹集合 S_prev，本期 S_now
repeat = S_prev ∩ S_now
对每个 fp in repeat:
  rotation_status in (PENDING, IN_PROGRESS)  -> LG-REPEAT-UNROTATED       CRITICAL
  rotation_status == DONE                     -> LG-REGRESSION-AFTER-ROTATION  CRITICAL
                                                 （轮换未生效，或存在第二个泄露源）
  rotation_status == WAIVED                   -> 降为 MEDIUM（记录豁免人与理由）
new = S_now - S_prev - S_history                -> LG-NEW-EXPOSURE（按 kind 定级）
absent = S_prev - S_now 且存在对应 rotation task:
  # 按 irreversible 与 ROTATION_PROOF 判，**不看 verify_method**（v2.6 修 D2）
  irreversible == false                        -> VERIFIED
  irreversible == true 且无 ROTATION_PROOF      -> PATH_CLOSED（不可 VERIFIED，见 §24.3）
  已有 ROTATION_PROOF 证明                      -> VERIFIED
```

**"已批准重复通道"不算 repeat**：本地模型端点这类每次必然出现的通道，走 egress 登记而不是资产判重，避免噪声淹没真实回归。

判定结果直接写 leak_guard_findings，并把 CRITICAL 同步进 SecurityRisk（供 ops.risk.list 统一出口）。

---

## 7. 预检门禁（preflight）

入口：`POST /api/v2/leak-guard/preflight`，输入 {target_id, script_paths[], artifact_dir, model_endpoints[]}，输出阻断项清单。规则编号与现有 inspection_center 的 LF-xxx 风格保持一致：

| 代号 | 检查 | 阻断级别 |
|---|---|---|
| LF-001 | 脚本内硬编码凭据（KV_CRED/B32_SEED/PEM/64-hex 成对） | BLOCK |
| LF-002 | credentials.env 被 git 跟踪，或位于产物/共享目录 | BLOCK |
| LF-003 | 脚本内明文密码与 seed 未被 env 覆盖（`os.environ` 缺失） | WARN |
| LF-004 | **编排模型**端点 locality=EXTERNAL 且未登记通道 | BLOCK（**v2.6 修九.1：只检查编排端点** `env-strix.sh` / `LLM_API_BASE`；验证码等工具脚本端点按脚本角色白名单豁免，见下方注）|
| LF-005 | 产物目标目录为远程主机且未登记 THIRD_PARTY_HOST 通道 | BLOCK |
| LF-006 | 未配置 red_lines（只读/速率/禁调用接口） | BLOCK |
| LF-007 | 上一期 rotation task 超期未闭环且未 WAIVED | WARN + 需 admin 强制开跑 |
| LF-008 | **`LEAK_GUARD_FP_KEY`** 为占位/弱值（复用 `secrets_policy.is_secret_ok`；B-lite 独立部署没有 OPS_SECRET_KEY） | BLOCK（台账不可信）|
| LF-009 | 证据目录存在未分级 L2 明文 | BLOCK |
| **LF-010** | **（v2.3）绕过读侧闸门**：操作脚本/instructions/月度手册中出现对证据目录的直接读取（`cat`/`tail`/`head`/`grep`/`less`/`vi`/`scp` 命中 L1/L2 证据路径），或 `lg-view` 未被安装/未在 PATH | BLOCK（读侧闸门见 §23）|

**LF-004 的豁免范围（v2.6 补，否则下月 preflight 第一天就误杀验证码脚本）**：`captcha_vision4.py` / `captcha_solve.py` 里仍写着 `cc.mtgame.club`，但通道台账已按 v2.5 删除 vision 条目——若不豁免，"EXTERNAL 且未登记 → BLOCK"必然命中。规则改为：

- **只检查编排端点**：`env-strix.sh` 的 `LLM_API_BASE` / `SYS_*_STRIX_LLM`、`deploy-strix-dockerized.sh` 里的模型 base。这是唯一会把**测试上下文**送出去的通道。
- **工具脚本端点走角色白名单**：文件路径匹配 `**/captcha_*.py` 或在 `tools_allowlist` 中的脚本，其 `LLM_API_BASE` / `VISION_API_BASE` 不触发 LF-004；但在报告 §5「模型接入拓扑」中**列出实际端点**供人判断。
- **白名单只能靠路径+角色，不能靠内容**：避免有人把编排脚本改个名绕过——名单本身进 preflight 快照，人工可在报告里核对。

门禁结果落 leak_guard_sessions.item_config_snapshot 的 `preflight` 键，任何 BLOCK 存在时不允许会话进入 RUNNING。

---

## 8. API 设计（app/api/leak_guard.py，prefix `/api/v2/leak-guard`）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /overview | 本月进度、待轮换数、超期 SLA、上期回归结论 |
| GET/POST | /targets · /targets/{id} | 被测对象登记与红线 |
| GET/POST | /channels | 出境通道台账 |
| POST | /preflight | 预检门禁（返回 BLOCK/WARN 清单）|
| POST | /sessions · GET /sessions · GET /sessions/{id} | 会话生命周期 |
| POST | /sessions/{id}/ingest | **核心**：提交原始文本/产物 → 自动脱敏 → 抽资产 → 写台账 → 返回收据 |
| POST | /sessions/{id}/egress | 登记一次出境（通道 + 规模 + 证据引用）|
| POST | /sessions/{id}/finalize | 触发月度回归比对，生成 findings |
| GET | /assets · /assets/{id} | 台账查询（默认只返回 fp8 + 规模，明文永不出库）|
| POST | /rotation-tasks · PATCH /rotation-tasks/{id} | 轮换工单（DONE 需 proof 或等下月指纹消失）|
| GET | /findings · PATCH /findings/{id} | 与巡检 Issue 同状态机 |
| GET | /evidence/{id} | 下载证据：L1 直接下，**L2 需 admin + 二次确认 + 写审计** |
| POST | /reports/generate | 生成标准《泄露信息评估报告》（json/md/html）|

权限：读类 `require_auth`；写类 `require_admin`（登记/工单/证据下载）；审计一律走 `app.api.helpers.audit`。

---

## 9. 工具层（app/services/tool_adapters/leak_guard_tools.py）

新 adapter 必须加入 app/services/tool_registry.py:847 的 `ensure_builtin_registered` 那一行 import。

| 工具名 | category | risk | write | 说明 |
|---|---|---|---|---|
| ops.leak_guard.overview | leak_guard | low | False | 本月状态摘要（AI 可自动调用）|
| ops.leak_guard.ledger.list | leak_guard | low | False | 查台账（仅 fp8/size，output_masking=True）|
| ops.leak_guard.preflight.scan | leak_guard | low | False | 只读扫描脚本与目录 |
| ops.leak_guard.session.ingest | leak_guard_write | high | True | 落台账（写操作，需审批）|
| ops.leak_guard.session.finalize | leak_guard_write | high | True | 出回归结论 |
| ops.leak_guard.rotation.create | leak_guard_write | high | True | 建轮换工单 |

data_sensitivity 统一 `confidential`（台账本身就是敏感数据），output_masking=True。

---

## 10. 月度节奏（手动触发，不做计划任务）

**本功能不注册任何定时任务。** 没有 croniter，没有 `dispatcher --loop`，没有 `leak_guard_schedules` 表，也没有一个会自己动手的常驻进程。

理由不是省事：渗透测试的启动时机受授权窗口、目标变更、人员排期影响，定时器只会在错误的时间把会话推成 RUNNING——而一旦 RUNNING 就带着 red_lines 和已批准的通道开打，事后很难解释。所以**开跑永远由人按下**。

```text
人点「开始本期会话」  POST /sessions  (trigger_type=MANUAL)
  → 服务端用上期配置预填：scope / red_lines / approved_channels / 上期未闭环工单
  → 立即跑 preflight（脚本/env/端点/产物目录/上期超期）
  → BLOCK 则停在 WAITING_APPROVAL，通知 admin
  → 人工执行渗透（脚本仍手工跑，但 ingest 一律经 API）
  → finalize：回归比对 → findings → 自动建轮换工单 → 生成报告 → 归档 report_center
```

**"月度"这个节奏靠三件不计时的事维持：**

| 机制 | 实现 | 为什么不需要定时任务 |
|---|---|---|
| 到期提醒 | `GET /overview` 现算 `next_due_at`（上期会话 + 1 个自然月）与 `overdue_days`；ops 首页卡片直接展示 | 请求时现算，无状态，不落表 |
| 漏测可见 | 超过 `next_due_at` 仍无本期会话 → 总览卡片转红并列出"已逾期 N 天" | 有人打开页面/调接口就看到，不依赖后台 job |
| 自动收敛 | 上期工单的指纹在**本期 ingest 时**没再出现 → 按 §6.3/§24.3 判定：可逆资产转 `VERIFIED`，不可逆资产且无轮换证明转 `PATH_CLOSED`（仍标红，需补证明）| 判定发生在"有数据的那一刻"，比定时器更早更准 |

若某天确实需要"到点催一句"，只加一个**只发通知、绝不建会话**的轻量提醒即可，仍然不自动开跑。

---

## 11. 报告中心集成

REPORT_TYPES 新增：

```python
"leak_guard": {
    "title": "渗透测试泄露信息评估报告",
    "target_type": "leak_guard_session",
    "description": "数据出境台账、暴露凭据分级、扩散面、轮换状态与月度回归结论。",
    "formats": ["json", "md", "html"],
},
```

报告章节与两份现有报告的章节**一一映射**（保证口径不漂移）：

| 报告章节 | 数据来源 |
|---|---|
| §1 测试范围与环境情景（S1/S2/S3）| leak_guard_targets |
| §2 实际离开服务端的数据清单（分级 + 规模 + 获取前提）| leak_guard_assets + leak_guard_egress |
| §3 影响再评估（与扫描器 CVSS 差异及理由）| leak_guard_findings |
| §4/§5 扩散面（谁持有、可否定向清理）| leak_guard_egress + channels.retention_policy |
| §6 止损优先级（按不可撤销性）| leak_guard_rotation_tasks（P0/P1/P2）|
| §7 证据索引 + 分发提示 | leak_guard_evidence（L1/L2 自动标注）|
| §8 月度回归结论（修复/仍存在/新增/重复未轮换）| 回归比对输出 |

页面顶部固定显示一句分发提示（由证据分级自动生成）："正文已脱敏可分发；§7 中标记 L2 的文件含全量明文，仅限责任人。"

---

## 12. 前端

- 路由：routes.ts 增 `leakGuard: '/leak-guard'`，NAV_LINKS 增 `{ path: ROUTES.leakGuard, label: '泄露防护', icon: ShieldAlert, desc: '出境台账与轮换闭环', minRole: 'operator' }`，SPA_PAGE_ROUTES 同步。
- App.tsx：`const LeakGuardPage = lazy(() => import('./pages/LeakGuardPage'))` + /leak-guard 路由（minRole readonly 可看，写操作按钮按 admin 收起）。
- api.ts：新增 `export const leakGuard = { ... }`（与 reports/inspection 同风格）。
- 页面四个 Tab：**总览**（本月/上期对比、CRITICAL 卡片、超期 SLA）/ **出境台账**（通道 × 资产矩阵）/ **轮换工单**（看板 OPEN/DOING/DONE，P0 置顶）/ **回归与报告**（四态结论 + 一键生成报告）。
- 组件复用：RiskLevelTag、StatusBadge、EnhancedDataTable、OperationDrawer、HighRiskFlow（写操作确认）。

---

## 13. 与现有渗透脚本的对接契约

不重写 D:/work/shentou 下的脚本，只加两条契约：

1. **credentials.env 契约**：模板扩充为 `LG_TARGET_ID / LG_SESSION_ID / LG_API_BASE / LG_TOKEN`，脚本一律 `os.environ` 读取，禁止硬编码（对应 monthly/credentials.env.template 与 login_a.py:16-17 的整改）。
2. **产物出口契约**：脚本产生的任何 dump/证据，先 POST /sessions/{id}/ingest 换回收据再落盘；落盘只允许 L1 收据视图，L2 需显式 `keep_raw=true` 并即刻生成审计。

改造清单（按系统）：system-A 的 4 个回归脚本 + captcha_vision4.py + totp_gen.py；system-B 的 6 个回归脚本 + 登录脚本（固定 X-device-id）。改造量约每脚本 10-20 行。

---

## 14. 安全边界（功能自身不能成为泄露源）

1. 台账只存指纹 + 规模，**任何 API 都不返回明文**（包括 admin）。
2. 指纹 keyed HMAC，**`LEAK_GUARD_FP_KEY`** 缺失/弱值 → 拒绝写入（LF-008）。该密钥与 `OPS_SECRET_KEY` 无任何派生关系（§5.3）。
3. L2 证据下载：admin + 二次确认文案 + 审计 + 可配置水印；下载记录进审计链。
4. 台账目录独立 `LEAK_GUARD_DIR`（get_runtime_path 约定），默认权限 700，不随 reports 目录整体导出。
5. 报告正文生成前强制过 redaction 二次校验（防止模板拼接绕过）。
6. 保留策略复用 RetentionPolicy：`policy_type='leak_guard'`，默认 `{"assets_keep_days":730,"egress_keep_days":365,"evidence_keep_days":180,"receipts_only":true}`。

---

## 15. 实施阶段与任务拆解

| 阶段 | 内容 | 主要文件 | 验收测试 |
|---|---|---|---|
| P0 底座 | 7 张表 + 模型登记 + redaction/fingerprints 引擎 | app/db/models.py、app/db/__init__.py、app/services/leak_guard/{__init__,redaction,fingerprints}.py | test_leak_guard_redaction_contract.py |
| P1 台账 | ingest/egress API + 收据化存储 + 通道/对象登记 | app/services/leak_guard/{ledger,channels,evidence}.py、app/api/leak_guard.py、main.py 挂载 | test_leak_guard_ledger_contract.py |
| P2 回归 | 指纹集合比对 + findings + SecurityRisk 同步 | app/services/leak_guard/regression.py | test_leak_guard_regression_contract.py |
| P3 门禁 | preflight 9 条规则 + 阻断态 | app/services/leak_guard/preflight.py | test_leak_guard_preflight_contract.py |
| P4 闭环 | 轮换工单 + SLA 通知（复用 InspectionNotificationRoute）| app/services/leak_guard/rotation.py（**无 dispatcher**，见 §10）| test_leak_guard_rotation_contract.py |
| P5 呈现 | REPORT_TYPES + 报告生成器 + 前端页面 | report_center.py、frontend/src/{routes.ts,App.tsx,api.ts}、pages/LeakGuardPage.tsx + components/leak-guard/* | test_leak_guard_report_contract.py、前端构建 |

依赖关系：P0 → P1 → P2；P3 依赖 P0/P1；P4 依赖 P2；P5 依赖 P2 输出。预计 6 个工作日量级（不含脚本改造试点）。

> **（v2.3）本节为「若内嵌 ops-ai（方案 A）」的阶段划分，仅作参考。** 审核裁决走 **B-lite（CLI-first 独立仓）**，实际执行按 **§26.3**：P0a 读侧闸门 lg-view + 规范化层 → P0b CLI 骨架 → P1 回归 → P2 门禁 → P3 报告；REST/前端降为可选 P4。

---

## 16. 验收标准

1. 用一份含 RSA 私钥 + 64 位 API key + TOTP seed 的假 dump 调 ingest，返回的库内正文不含任何明文，只有 `[LG:...]` 收据与 32 位指纹。
2. 同一假凭据在第二个月会话再次 ingest，rotation 未完成 → 自动产出 LG-REPEAT-UNROTATED（CRITICAL），且能在 SecurityRisk 中查到。
3. rotation 置 DONE 后第三个月仍出现 → 自动产出 LG-REGRESSION-AFTER-ROTATION。
4. **（v2.6 修 D1）**指纹消失的收敛判定按 §24.3 分两条：**4a** 可逆资产（irreversible=false）指纹消失且有工单 → 自动 `VERIFIED`；**4b** 不可逆资产（私钥 / 交易所 key / TOTP seed）仅指纹消失、无 ROTATION_PROOF → 落 `PATH_CLOSED`，**不得**落 VERIFIED，总览卡片仍标红。
5. preflight 对 login_a.py 式硬编码（账号密码 + 64 位 hex seed）判 BLOCK，且给出文件与行号。
6. 生成一份 leak_guard 报告，章节与《泄露信息评估报告-支付网关.md》结构对齐，§7 自动标注 L1/L2。
7. 全量测试：pytest tests/test_leak_guard_*_contract.py 通过；前端 pnpm build 通过；现有 150+ test_*_contract.py 无回归。
7b. **（v2.2）无调度**：全仓 `grep -r "croniter\|dispatcher\|--loop" app/` 在 leak_guard 相关文件中零命中；模型表恰好 7 张（无 `leak_guard_schedules`）；服务启动不注册任何后台定时线程。

---

## 17. 风险与取舍

| 风险 | 取舍 |
|---|---|
| 指纹不可逆导致无法回溯"这是哪个凭据" | 以 (target, fp8, kind, size) + 人工备注 + 证据引用三重定位；需要明文时走 L2 证据而不是台账 |
| ingest 强制化会打断现有手工流程 | 提供 CLI `python -m app.services.leak_guard.ingest --session X --file Y`，脚本改一行即可 |
| `LEAK_GUARD_FP_KEY` 轮换会让历史指纹全部失效 | 指纹子密钥派生前缀不可变（`leak_guard.fingerprint.v1`）；轮换 `LEAK_GUARD_FP_KEY` 时同时写 `LEAK_GUARD_FP_EPOCH`，旧 epoch 指纹仅做展示不参与回归比对 |
| 与 inspection 概念重叠造成困惑 | 前端两个独立菜单；文档明确"巡检=环境健康，LeakGuard=测试数据出境" |
| 规则过严导致每月都被 BLOCK | 所有 BLOCK 支持 admin `waive` 且强制填理由与到期日，waiver 进审计 |

---

## 18. 月度操作手册（下月再测时到底怎么做）

这一节回答"下个月再跑一遍渗透测试，人和脚本分别要动什么"。三种操作载体，任选其一，语义等价：

| 载体 | 谁用 | 说明 |
|---|---|---|
| Web「泄露防护」页 | 安全负责人、主管 | 看总览、点开跑、处理 BLOCK、关工单 |
| REST `/api/v2/leak-guard/*` | 脚本、CI | `ingest`/`egress` 由脚本调用 |
| CLI `python -m leak_guard.cli` | 现场手工 | `lg ingest --session S --file dump.txt` |

### 18.1 时间线（以每月 1 日为例）

| 时间 | 谁 | 动作 | 系统行为 |
|---|---|---|---|
| T-7（上月 24 号前后）| 安全负责人 | 收割上月轮换工单：P0 必须 DONE，P1 允许带证明延期 | 工单超期则仪表盘标红；未收敛会让 T 日 preflight 触发 LF-007 WARN |
| T-7 | 被测系统 owner | 复核 `target.red_lines`（只读/速率/禁调用接口）、`approved_channels` | 变更留 `updated_at` 与审计 |
| T-2 | 脚本维护人 | 确认脚本走 `credentials.env`（`LG_TARGET_ID`/`LG_SESSION_ID`/`LG_API_BASE`/`LG_TOKEN`），无硬编码 | —— |
| **T 日（人按按钮）** | 安全负责人 | 在总览页点「开始本期会话」（`POST /sessions`，`trigger_type=MANUAL`），服务端随即跑 preflight | 有 BLOCK → 会话停在 `WAITING_APPROVAL`，通知 admin；无 BLOCK → 直接 `RUNNING`。**全程无定时任务**（§10）|
| T 日 | admin | 逐条处置 BLOCK：修脚本 / 登记通道 / 补 red_lines / 对 LF-007 走豁免 | 每条处置写入 `item_config_snapshot.preflight.resolutions` |
| T 日 +1~+3 | 测试执行人 | 手工跑脚本；**每产出一个 dump/证据包就调一次 ingest** | 返回 `[LG:kind:fp8:len]` 收据 + 该指纹对应的历史命中次数；首次出现 vs 重复出现当场可见 |
| 同上 | 测试执行人 | 每用一次外部通道（模型端点、VPS 上传）就调一次 egress | 通道不在 `approved_channels` → 当场 HIGH/CRITICAL |
| T 日 +3 | 安全负责人 | 点 `finalize` | 自动做指纹集合比对 → 四态结论 → 建轮换工单 → 生成报告 → 归档报告中心 |
| T 日 +3~+15 | 各 owner | 按 P0→P1→P2 处理工单，DONE 需填证明（换钥截图 / 下游已同步勾选）| 超 SLA 自动催办（复用 InspectionNotificationRoute）|
| 次月任意时刻（人开新会话后）| 系统 | 上期工单指纹在**本期 ingest 时**没再出现 → 可逆资产自动 `VERIFIED`；不可逆资产落 `PATH_CLOSED` 并继续等 ROTATION_PROOF | 闭环无需人工确认；**不是定时器触发**，是数据到达时判定（§10、§24.3）|

### 18.2 执行期的一次 ingest 到底发生什么

```bash
# 脚本产出 dump 后（此时明文只在本机内存/临时目录）
curl -s -X POST "$LG_API_BASE/api/v2/leak-guard/sessions/$LG_SESSION_ID/ingest" \
  -H "Authorization: Bearer $LG_TOKEN" -H "Content-Type: application/json" \
  -d '{"source_kind":"SQLI_DUMP","file_path":"/tmp/dump.sql",
       "declared_max_rows":200,"keep_raw":false,
       "context":"channel_cred 表，118 条"}'
```

返回（正文已收据化，库里不会有明文）：

```json
{"session_id":"ls_202612","assets":[
   {"kind":"CHANNEL_CRED","fp8":"a1b2c3d4","occurrences":118,"sensitivity":"HIGH",
    "first_seen":"2026-09-01","seen_sessions":3,"rotation_status":"PENDING",
    "verdict":"REPEAT_UNROTATED"}],
 "findings":[{"code":"LG-REPEAT-UNROTATED","risk_level":"CRITICAL"}],
 "receipt":"[LG:CHANNEL_CRED:a1b2c3d4:118]"}
```

**当场就能拿到"这是第 3 次出现、工单还没做"的判决**，不必等 finalize——这是本功能与"月底写报告"最大的差别。

### 18.3 四种常见情况的处置

| 情况 | 现象 | 处置 |
|---|---|---|
| 同一凭据又出现，工单未做 | `REPEAT_UNROTATED` | 强制升 CRITICAL；工单优先级自动 +1；管理员强制介入 |
| 同一凭据出现，但工单已 DONE | `REGRESSION_AFTER_ROTATION` | 判定"轮换无效或存在第二个泄露源"；必开调查，不允许 waive |
| 新凭据首次出现 | `NEW_EXPOSURE` | 按 kind 定级建工单；同月内重复 ingest 不重复计 |
| 上期有、本期无，且有工单 | 可逆资产 → 自动 `VERIFIED`；不可逆资产 → `PATH_CLOSED` | 报告 §8 分别打印"已验证轮换 n 项"与"路径已关闭待补证明 m 项"；`PATH_CLOSED` 不算修复，仍进待办（§24.3）|
| 确实无法轮换（如第三方渠道不配合）| —— | admin `waive`：必须填理由 + 到期日 + 补偿措施；降级为 MEDIUM 并在报告 §6 明示"带风险接受" |

### 18.4 报告怎么出

点一次 `POST /sessions/{id}/reports/generate`，产出 json/md/html 三份，进报告中心 `report_type=leak_guard`。§1–§8 与现存两份《泄露信息评估报告》结构一致，§7 自动把证据分成 L1（可分发）与 L2（仅责任人），页面顶部固定分发提示。**不再手写报告**，人只写"§3 影响再评估的差异理由"这类判断段落。

---

## 19. 独立系统 vs 内嵌 ops-ai：架构评估（v2 结论改为推荐独立服务）

### 19.1 先看数据敏感度差异

| | ops-ai 现有数据 | Leak Guard 数据 |
|---|---|---|
| 内容 | 服务器账号（加密）、部署记录、巡检结果、业务日志 | **"哪台机器上有什么明文私钥/上游凭据、能不能撤销、有没有同步给下游"** |
| 泄露后果 | 被控一批服务器 | 直接给出打穿上游支付渠道的路线图 + 未轮换的活凭据清单 |
| 变更频率 | 每天 | 每月脉冲 3 天 |
| 生命周期 | 长期演进 | 与具体测试项目绑定，可能一年后整个下线 |

结论：Leak Guard 的信息敏感度**高于**运维数据。混进运维系统，等于把攻击地图挂在日常被高频访问、且历史上出现过密钥占位问题的系统里；ops 一旦被拿，泄露面从"服务器清单"扩大到"未轮换凭据清单"。

### 19.2 三个候选形态

| 维度 | A 内嵌 ops-ai（v1 方案）| B 独立服务 + 单向读取 ops 元数据（**推荐**）| C 纯库 + CLI，报告外挂 |
|---|---|---|---|
| 数据隔离 | 与运维数据同库 | 独立 DB + 独立密钥 + 独立目录 700 | 本地文件，最隔离 |
| 故障域 | preflight 扫脚本的 CPU/IO 抖动与巡检共进程 | 独立进程/端口，互不影响 | 无服务 |
| 鉴权 | 直接复用 require_admin | 复用 ops 作为身份源（调 `/api/v2/auth` 校验或共享 JWT 公钥），不建第二套账号 | 无鉴权（单机）|
| 与目标/服务器清单联动 | 直连表 | 只读拉取（`targets` 引用 `system_id`/`server_id`，元数据不落地或只缓存摘要）| 手工录入 |
| 通知 / 报告中心 | 直连 | LG 生成"仅收据版"报告 POST 给 ops 报告中心；告警走 ops 通知表或自带 webhook | 手工上传 |
| 月度触发 | 与 ops worker 混部 | **手动按钮**，无常驻调度进程；到期只在总览卡片现算提示 | 本机手工跑 CLI |
| 开发成本 | 最低（现文档即此形态）| +2~3 天（鉴权对接、独立部署、契约测试）| 最低但缺闭环 |
| 演进 | 受 ops 发布节奏约束 | 可独立迭代，未来可扩成"安全测试数据治理平台" | 一次性工具 |
| 主要风险 | 敏感数据混库、耦合发布 | 多一套部署与运维 | 无自动化闭环，回到人工 |

### 19.3 推荐方案 B：物理分离、逻辑集成

```text
        ┌─────────────────────┐        只读元数据(HTTP, 服务账号只读 token)
        │  ops-ai (FastAPI)   │◀───────────────────────────┐
        │  /api/v2/systems    │                            │
        │  /api/v2/servers    │        写"仅收据版"报告      │
        │  /api/v2/reports    │◀───────────────────────┐    │
        │  /api/v2/auth(SSO)  │──验签──┐               │    │
        └─────────────────────┘        │               │    │
                                       ▼               │    │
        ┌────────────────────────────────────────────────────────┐
        │ leak-guard 服务（独立进程 :8091，独立 DB leak_guard.db）│
        │  preflight / ingest / egress / finalize / rotation      │
        │  redaction + fingerprint（LEAK_GUARD_FP_KEY 独立密钥）   │
        │  LEAK_GUARD_DIR 700，证据 L1/L2 分级                    │
        │  手动触发（POST /sessions），无常驻调度进程              │
        └────────────────────────────────────────────────────────┘
```

**三条硬约束**：

1. **依赖单向**：LG 读 ops 的 system/server 元数据；ops **不读** LG 台账。ops 里只出现两个东西——导航外链 + 一份"仅收据版"报告件（已过 redaction 二次校验）与总览数字卡片。
2. **密钥分离**：`LEAK_GUARD_FP_KEY` ≠ `OPS_SECRET_KEY`。理由见 §5.3。
3. **身份不分裂**：不新建账号体系，LG 通过 ops 校验身份（共享 JWT 或调 auth 接口），权限沿用 readonly/operator/admin 三级。

### 19.4 若选 B，需要改动的只有 4 个接缝

v1 文档里 90% 的内容（7 张表、脱敏引擎、回归规则、预检规则、报告结构、运营手册）**原样平移**，因为它本来就是新文件。真正要改的只有：

| 接缝 | v1（内嵌）| v2（独立）|
|---|---|---|
| 鉴权 | `from app.core.auth_v2 import require_admin` | `from leak_guard.auth import require_admin`（调 ops 校验或本地校验 JWT）|
| DB | `from app.db.base import SessionLocal` | 自建 `engine/sessionmaker`，SQLite WAL（同 ops 的 pragma 设置）|
| 报告 | 直接写 `REPORT_TYPES` + 落 `REPORT_DIR` | 生成后 POST `/api/v2/reports`（`generate_report_from_payload`）一份收据版 |
| 通知 | 复用 InspectionNotificationRoute 表 | 调 ops 通知接口或自带 webhook；表可留在 ops 侧 |

工具层（`ops.leak_guard.*`）在 A 形态才需要；B 形态下若仍希望 AI 可查，可在 ops 侧加 3 个**只读代理工具**（overview/ledger.list/preflight.scan），转调 LG，写操作一律禁止经 ops 透传——避免 ops 的 AI 通道成为绕过门禁的旁路。

### 19.5 判定建议

- 如果这件事长期只服务"每月一次渗透 + 防止重复泄露" → **A 也能接受，但请把 DB 表名、密钥、目录先按独立边界设计好**（本方案已如此），未来抽离成本≈0。
- 如果预期会长成"所有安全测试的数据治理"（红队、众测、第三方测评共用一套台账）→ **直接选 B**，先分再合容易，先合再分很痛。
- 如果只是这几个月应急 → **C**，但你要接受"没有闭环、报告仍手写"。

我倾向 **B**，理由只有一条：这套数据是攻击地图，它不该和"每天被打开几十次"的运维首页放在同一个数据库、同一个进程、同一把密钥下。而它需要的 ops 能力（身份、通知、报告归档、目标清单）**都是只读接口就能给的**，没有反过来写 ops 的强需求。

---

## 20. 修订后的实施路径（按方案 B）

| 阶段 | 内容 | 备注 |
|---|---|---|
| P0 底座（1.5d）| 独立仓 `leak-guard/`：app 骨架 + 7 表 + redaction/fingerprints + 独立 DB/密钥/目录 | 表结构与 §4 完全一致 |
| P1 台账（1.5d）| ingest/egress + 收据化 + targets/channels | 含 CLI |
| P2 回归（1d）| 指纹集合比对 + findings + 工单自动建 | 依赖 P1 |
| P3 门禁（1d）| preflight 9 条 + BLOCK 态 | 依赖 P0/P1 |
| P4 集成（1d）| ops 侧：SSO 校验、只读元数据接口、报告入口、总览卡片；LG 侧通知 | 接缝仅 §19.4 四处；**无 dispatcher**（手动触发，见 §10）|
| P5 呈现（1d）| LG 自带前端（可复用 ops 组件库）或先只做 API + 报告 | 前端可后置 |

总量与 v1 相当（约 6 个工作日），增量主要是独立部署与鉴权对接，换来的是数据隔离与互不影响的故障域。

> **（v2.3 修订）本表是「完整 B」的路径；审核后改为 B-lite：P0~P3 只做 CLI + SQLite + 本地报告，REST/SSO/前端全部后置为 P4 可选。修订后的顺序与工时见 §26.3，下月最小可用集约 3 天（§26.4）。**

**验收标准沿用 §16 全部 7 条**，另加 4 条独立形态专属：

8. LG 服务全量备份文件被拖走后，无法用 ops 的 `OPS_SECRET_KEY` 反推任何指纹对应明文；
9. 停掉 ops-ai，LG 仍能独立完成 preflight→ingest→finalize→报告（元数据用缓存）——证明故障域独立；
10. ops 侧任何接口均无法读到 LG 台账明细（grep 路由与 SQL 双向验证）；
11. LG 报告的"仅收据版"过 redaction 二次校验后，与正文全文比对零明文命中。

---

## 21. strata + strix 月度集成（v2.1 补：回答"下月这条工具链怎么接"）

§18 写的是 Leak Guard 自己的操作手册，§13 写的是"不重写脚本、只加两条契约"。但本月实际跑的这套东西是 **Strix 容器 + 自建 Strata 模型**，它既不是普通脚本，也不是普通工具：它是一个黑盒 agent，自己决定读什么、写什么、把什么塞进上下文。所以必须单独说明它怎么接。

### 21.1 先把现状钉死：真实形态与出境性质

| 组件 | 位置 | 关键事实 | 出境性质 |
|---|---|---|---|
| 模型 Strata | 大模型服务器 `127.0.0.1:8080` | OpenAI 兼容，**只有 chat_completions，无 /v1/responses** | LOCAL，不出境 |
| 编排 CLI Strix | 容器 `strix-cli:local` | `--network host` 直连 Strata | 消耗上下文，本身不外发 |
| 测试沙箱 | `ghcr.io/usestrix/strix-sandbox` | 经挂载的 `docker.sock` 由宿主 dockerd 创建兄弟容器 | 产物落宿主 `$W` |
| 包装器 `strix-run` | `monthly/shared/deploy-strix-dockerized.sh:99-120` | `--rm -i --memory=2g --cpus=2`，挂 `$W`、`$W/.strix`、`/var/run/docker.sock` | **唯一稳定的插入点** |
| 会话缓存 `$W/.strix` | 同文件 `:113` | Strix 把**完整对话历史**落盘，明文 | **高风险失守点（v1~v2 漏掉了）** |
| 端点环境 `env-strix.sh:8-16` | `llm` | `STRIX_API_TYPE=chat_completions` 必填；`STRIX_TELEMETRY=0` 必填 | 决定走哪条通道 |
| 系统 A 端点 | `credentials.env.template:17-18` → `cc.mtgame.club` | 本月仍走外部代理 | **EXTERNAL：上下文全量出境** |
| 系统 B 端点 | `credentials.env.template:28-29` → `127.0.0.1:8080` | 已本地化 | LOCAL |
| ~~验证码视觉~~ | ~~`credentials.env.template:8` → `cc.mtgame.club`~~ | ~~图像出境~~ | **已排除（v2.5）：验证码图像与答案不属于敏感信息，不登记通道、不计 egress、不做整改项** |
| 指令文件 | `system-A/scripts/instructions-a.md:14-15` | **明文账号、密码、TOTP seed 直接写在里面** | 进模型上下文，且随 run 落盘 |

结论：**Strix 的失守点不在"脚本 dump 到文件"，而在"它自己把上下文和产物写到了 $W 和 $W/.strix"**。§13 那两条契约（credentials.env、产物出口）覆盖不到这个。

### 21.2 现有方案缺的三条（v2.1 补齐）

1. **谁在什么时候调 ingest** —— §18 假定"执行人每产出一个 dump 就调一次"，但 Strix 不会调，人也没法盯着一个跑 4 小时的 agent。必须由包装器代劳。
2. **模型上下文已看过明文，事后无法补救** —— 这条必须诚实写进口径：Leak Guard 管**落盘与出境**，管不了"模型已经读过"。对此唯一的防线是 **preflight 拦 + 通道登记 + 端点本地化**，不是 ingest。
3. **`.strix` 会话缓存** —— 挂载 `-v "$W/.strix:/root/.strix"` 意味着完整对话（含 agent 读到的明文凭据、dump 片段）长期留在宿主。v2 的表结构与归档规则都没覆盖它。

### 21.3 三个挂钩点

```text
[T-2] 改造期       instructions-a.md 去明文 / login_a.py 走 env / 系统A 端点切本地
                     │
[T] 人按按钮 ────────┼──▶ LG-preflight ──BLOCK──▶ 不启动 strix，通知 admin
     (挂钩点 A)      │        │PASS
                     │        ▼
                     │   LG-session 建立，注入 LG_SESSION_ID / LG_API_BASE / LG_TOKEN
                     │        ▼
                     │   lg-run ──exec──▶ strix-run ──▶ strix (跑 1~4h)
                     │        │                            │
                     │        │  启动即登记 egress: model.orchestrator (tokens 事后补)
                     │        ▼                            ▼
                     │   运行中每 5 min 扫产物目录 ────────┘  strix_runs/<run>/
     (挂钩点 B)      │        │  发现新增明文 → ingest → 原地替换成收据
                     │        ▼
[T+3] ───────────────┴──▶ LG-finalize: 全量扫 $W/.strix + run 目录 → ingest → 归档
     (挂钩点 C)              ▼
                      回归比对 → findings → 轮换工单 → 报告
```

- **A（前置）**：`launch-a.sh` / `quant-scan-chain.sh` 改成先调 preflight。BLOCK 就不启动，省下 4 小时白跑。
- **B（期中）**：`lg-run` 包装器盯产物目录，发现新增文件立即 ingest 并**原地脱敏**。只动 `strix_runs/` 和 workspace，**不动 agent 正在读的输入**（改它会打断执行）。
- **C（期后）**：finalize 前把 `.strix` 与整个 run 目录过一遍，然后把 `.strix` 清空/归档到 L2 加密区。

### 21.4 文件级改造清单

新增 3 个脚本（放 `monthly/shared/`，与 `strix-run` 同级）：

| 文件 | 作用 | 量 |
|---|---|---|
| `lg-preflight` | 读 `credentials.env` + 脚本清单 → POST `/preflight`；PASS 打印 `LG_SESSION_ID`，BLOCK 打印清单并 `exit 1` | ~40 行 bash |
| `lg-run` | `source env-strix.sh` 后登记模型通道 egress → `exec strix-run "$@"` 并起一个后台 watcher → 退出时补记 tokens 与 exit code | ~80 行 bash |
| `lg-finalize` | 扫 `$W/.strix` 与 `strix_runs/<run>` → 逐文件 ingest → 原地写回收据版 → 清理 `.strix` → POST `/finalize` | ~60 行 bash |

改动既有文件（都是加行，不改逻辑）：

| 文件 | 改什么 |
|---|---|
| `system-A/scripts/launch-a.sh` | `nohup ./a-scan-chain.sh` → `./lg-preflight && nohup ./lg-run -- ./a-scan-chain.sh` |
| `system-B/scripts/quant-scan-chain.sh` | 同上，且 `cd /root/strix-pentest` 后先 source `lg-run` 的会话变量 |
| `system-A/scripts/a-scan-chain.sh:4` | `./strix-run` → `./lg-run -- ./strix-run`（或由 launcher 包，二者取一，**不要重复包**） |
| `system-A/scripts/instructions-a.md:14-15` | 删掉明文 `ai-test / YAX7YFO3XDOHBFBKYL5Q / XY3YZGX4G2ZK4TUWOU7MNM3WB2TAENM3`，改成"从 `/workspace/credentials.env` 读取 `SYS_A_ACCOUNT/PASSWORD/TOTP_SEED`" |
| `credentials.env.template:17-18` | `SYS_A_LLM_API_BASE` 从 `cc.mtgame.club` 改为 `http://127.0.0.1:8080/v1`，`SYS_A_STRIX_LLM` 去掉 `-1017` 后缀（以 `/models` 实际返回为准） |
| `daily 归档`（archive/YYYY-MM/） | 只在 `lg-finalize` 成功后允许拷贝；拷贝前校验无 `[LG:` 之外的明文命中 |

**脚本改造后必须同步把 LF-001 的扫描面从 `*.py` 扩到 `*.md/*.sh/*.env`** —— 否则 `instructions-a.md` 里的明文密码至今不会被门禁发现，这是本月最实际的一处漏洞。

### 21.5 模型端点整改（T-2 前完成，否则 preflight 必然 BLOCK）

按 §7 的 LF-004 规则：模型端点 `locality=EXTERNAL` 且未登记通道 → BLOCK。系统 A 现在就是这个状态。

三条路，按优先级：

1. **切本地（推荐）**：把系统 A 的 `LLM_API_BASE` 指到同一台大模型服务器的 `127.0.0.1:8080`。系统 B 已经这么跑通（`credentials.env.template:28-29`），同构照搬即可。切完 `SYS_A_STRIX_LLM` 要按 `GET /models` 的实际 id 改（deploy 脚本 `:137-140` 的预检会校验 id 是否匹配）。
2. **保留外部但登记**：把 `cc.mtgame.club` 登记为 `model.orchestrator` 通道，`locality=EXTERNAL`、`retention_policy="不受控"`，每次 run 必须记 egress。**这是 WAIVED 不是 FIXED**，否则每个月都是同一句"建议改本地"。
3. **验证码视觉不在本方案范围内（v2.5 明确排除）**：验证码是「公开可再生的挑战值 + 一次性答案」，图像里只有图形点选，没有账号、凭据或业务数据，**不属于敏感信息**；因此不登记出境通道、不计 egress、不列整改清单、不计入 §16 验收 18。本方案只关心人/系统凭据与业务数据是否出境，不关心机器人能不能过验证码。注意：登录脚本里若硬编码账号密码/TOTP seed，仍由 LF-001 / LF-002 覆盖，与视觉通道无关。

### 21.6 三个 Leak Guard 兜不住的残余风险（明写，别当成已解决）

1. **模型已读过的明文无法回收**。ingest 只能管落盘后的产物；上下文里进过的密码等同于"已经交给模型"。唯一解法是 T-2 把指令文件与脚本里的明文换成 env 引用。
2. **`docker.sock` 挂载 = 容器内 root 等价**。沙箱可以往宿主任意路径写文件，LF-005 的"产物目录"检查只能覆盖声明过的目录。这条靠 `--memory/--cpus/--pids` 限资源 + 事后扫描兜底，不是隔离。
3. **Strix 的 tool_calls 内容我们看不到**。`strix.log` 只记摘要，agent 发给模型的具体 payload 不进日志。所以 egress 的 tokens 只能按里程碑记（启动/退出），做不到逐次精确。

### 21.7 下月完整命令序列（替代 §18.1 中"执行期"那一段）

```bash
# T-2：改完 instructions-a.md 与 credentials.env 后，本地验一遍
cd /root/strix-pentest
./lg-preflight --target tgt_paygw --scripts system-A/scripts --artifact-dir strix_runs --dry-run
#   dry-run 只报问题不建会话，可反复跑

# T 日（人工触发，无定时任务）：正式门禁 + 起跑
export LG_API_BASE="http://<lg-host>:8091"
export LG_TOKEN="$(cat ~/.lg/token)"
SESSION=$(./lg-preflight --target tgt_paygw --scripts system-A/scripts --artifact-dir strix_runs --print-session)
[ -z "$SESSION" ] && { echo "preflight BLOCK，看上方清单"; exit 1; }

nohup ./lg-run --session "$SESSION" -- ./a-scan-chain.sh > a-scan.log 2>&1 &
# lg-run 内部：登记 model.orchestrator egress → exec strix-run → watcher 每 5min 刷 strix_runs/

# T+3：收口
./lg-finalize --session "$SESSION" --run-dir "$(ls -dt strix_runs/t2-sboxzone* | head -1)"
# 输出：ingested N files / redacted M spans / new assets K / repeat R
```

系统 B 把 `tgt_paygw`/`a-scan-chain.sh` 换成 `tgt_quant`/`quant-scan-chain.sh`，其余一致。

### 21.8 验收标准（在 §16 七条 + §20 四条之外，再 +3 条）

12. 在 `instructions-a.md` 保留明文的情况跑 `lg-preflight`，必须 BLOCK 且指出文件与行号（验证 LF-001 扫描面已扩到 `.md`）；
13. 用一次真实 run 的 `strix_runs/<run>/` 做回归：`lg-finalize` 后整个目录 grep 不到任何明文凭据，只剩 `[LG:...]` 收据，且资产条数与人工核对一致；
14. 跑完检查 `$W/.strix`：要么已清空，要么已整体归档到 L2 且带审计记录——**不得存在"跑完还在原地"的情形**。

---

---

## 22. 手动触发（v2.2：明确不做计划任务）

### 22.1 一句话口径

**渗透测试按月做，但"什么时候开始"永远由人决定。** 系统不建会话、不跑门禁、不启动 Strix——除非有人按下按钮。月度节奏靠"看得见的到期提示"维持，不靠定时器。

### 22.2 删掉了什么

| 原设计（v1~v2.1）| v2.2 |
|---|---|
| `leak_guard_schedules` 表（8 张表）| **删除**，现 7 张表 |
| `leak_guard.dispatcher --loop`（croniter）| **删除**，无任何常驻调度进程 |
| `cron_expression / next_run_at / last_status` 字段 | **删除**，到期由 `GET /overview` 现算 |
| `trigger_type = SCHEDULED / GATE` | **收敛为 MANUAL 单一取值** |
| §10 「与现有 worker 一致的部署方式」| 改写为「手动触发 + 只读到期提示」 |

### 22.3 到期怎么提醒（不需要定时任务）

`GET /overview` 每次请求现算：

```python
# 逻辑示意，不落表
last = latest_session(target_id)                    # 上一期会话
next_due = last.created_at + relativedelta(months=1) # 加一个自然月
overdue_days = max(0, (now - next_due).days) if not current_period_session else 0
```

返回给前端：

```json
{
  "target_id": "tgt_paygw",
  "last_period": "2026-12",
  "next_due_at": "2027-01-01T09:00:00+08:00",
  "overdue_days": 0,
  "status": "DUE_SOON"
}
```

超过 `next_due_at` 且本期无会话 → `overdue_days > 0`，ops 首页卡片转红。**有人打开页面才提醒**——这正是要的效果：不漏，但也不自作主张。

### 22.4 下月实际怎么操作（替代 §18.1 的 T 日那一行）

```bash
# 1) 随时看该不该做（只读，不产生副作用）
curl -s "$LG_API_BASE/overview" -H "Authorization: Bearer $LG_TOKEN" | jq '.targets[] | {name, last_period, next_due_at, overdue_days}'

# 2) 人来决定开跑（这一步没有替代品，必须人按）
curl -s -X POST "$LG_API_BASE/sessions" -H "Authorization: Bearer $LG_TOKEN" \
  -d '{"target_id":"tgt_paygw","period":"2026-12","trigger_type":"MANUAL","scope":"FULL"}'
#   → 返回 session_id 或 BLOCK 清单

# 3) 之后的 ingest / egress / finalize 与 §21.7 完全相同，前置改用上一步的 session_id
```

系统 B 把 `tgt_paygw` 换成 `tgt_quant`。

### 22.5 为什么这样更安全

1. **不会在授权窗口之外开打**。定时器不知道合同什么时候续、目标什么时候变更，人知道。
2. **不会因为"到点了"而跳过人**。RUNNING 状态一旦存在就代表已批准的 red_lines 与通道，误开跑很难向审计解释。
3. **故障面变小**。少一个常驻循环进程，就少一处"半夜自己写库"的可能。
4. **到期判定更准**。真正的闭环信号是"本期 ingest 时那个指纹没再出现"，这件事发生在数据到达的那一刻，比任何定时器都早。

### 22.6 唯一保留的自动化（且仅通知）

如果你确实想要"月底自动提醒一句"，允许加**一个只发通知、绝不建会话**的提醒 job：

- 它只能调 `notify()`，**不允许** import `sessions` 服务；
- 它的失败不影响任何业务；
- 关掉它，功能完全不受影响。

这条边界写死，是为了防止日后有人"顺手"把它改成自动建会话。

---


---

## 23. 读侧闸门 lg-view（v2.3 新增，P0a 最高优先）

### 23.1 为什么它比台账更重要

本会话已证实：两套系统的 seed / 密码 / 私钥 / 拓扑是**经操作者的 DSH 会话出境**的——不是经 Strix。操作者用 `ssh host cat/tail/grep` 读证据文件时，明文直接进会话上下文并被上传编排模型。

**ingest 是写侧事后闸门，它管不住读侧。** §21.6 承认"模型已读过的无法回收"，但原方案只把防线放在 T-2 去明文（指令文件/脚本），**没有覆盖执行期操作者读产物这条本月实际发生的路径**（监控时 `head vuln-0004.md` 读到私钥前段、读 `credential_probe.json` 等）。

结论：**读侧闸门是单位成本防泄露收益最高的一件，优先级高于台账本身。**

### 23.2 契约

```bash
# 服务器侧唯一证据读取入口（/root/strix-pentest/lg-view）
lg-view <file>                   # 默认：过 redaction 引擎，输出 [LG:kind:len] 收据视图（不算 fp8，见 D4b）
lg-view --tier L1 <file>         # 收据视图 + 结构摘要（行数/命中数/类别分布）
lg-view --raw-approve <签名审批令牌> <file> # 输出明文；令牌由 lg rotation approve 签发并离线验签
lg-view --list                   # 列出可读的 L1/L2 区域与分级
```

- **禁止直接 cat**：操作者（人 / DSH agent）一律走 `lg-view`；月度手册与 instructions 里写死这条。
- **审批令牌（v2.7 修 D4a 的实现矛盾）**：B-lite 的台账在操作者本机 SQLite，被测机上的 `lg-view` **查不到工单表**，所以令牌必须能离线验签。但 v2.6 写的「用 `LEAK_GUARD_FP_KEY` 签 HMAC 令牌」**自相矛盾**：HMAC 验签需要同一把密钥，等于把指纹密钥复制到每台被测机，正好违反 §5.3 立独立密钥的初衷。改为 **Ed25519 非对称签名**：操作者本机持私钥 `lg-approve.pem`（0600）调 `lg approve <fp8> --host <h> --ttl 4h` 签发；被测机只持公钥 `lg-approve.pub`，`lg-view --raw-approve` **只验签、不查台账、不接触指纹密钥**。令牌绑定 `fp8 + host + 到期时间戳 + nonce`，跨机器不可重放、过期即失效，验签通过才输出明文并写本地审计。
- **令牌绑定什么内容（v2.9 修订）**：令牌里的 `digest` **不是整个文件的字节哈希**，而是"该文件内敏感 span 集合"的指纹——对每个 span 取 `kind:len:SHA256(值)[:16]`，排序后整体再取 SHA-256。两条理由：a) 绑字节哈希太脆，追加一行注释或调整空行就让已批的令牌失效，人会被迫频繁重签而绕过流程；b) 反过来不能只绑"形状"（`kind:len`）——P1 实现期实测过这个版本，把文件里任一个 32 位 seed 换成同长度的另一个值，manifest 完全不变，**同一令牌能打开另一个文件**，这是真的跨文件重放洞。因此每一段敏感值都参与承诺。对"短口令的 keyless 哈希可被字典反推"这一顾虑的反驳：能出示令牌的进程本来就在绑定主机上、本来就能 `cat` 那个文件，审批闸门的作用是让"悄悄取走明文"留下审计痕，不是抵御本机 shell；用形状换来的那点抗反推，代价是一个真实可用的重放漏洞，取舍不成立。
- **对 DSH 编排层**：把"证据读取必须走 lg-view"写进 instructions 与月度手册——这是**唯一能减少编排层出境**的机制（台账登记只是记账，不是拦截）。
- 实现量：~60 行 Python（复用 §5 redaction 引擎），装在被测机侧，独立于 LG 服务。
- **密钥暴露面（v2.6 修 D4b）**：**不把 `LEAK_GUARD_FP_KEY` 分发到被测机**。被测机上的 `lg-view` 收据**只输出 `kind:len`（如 `[LG:PEM_KEY:?:***]`），不算 fp8**；fp8 统一在 `ingest` 时由本机计算。理由：指纹密钥一旦铺到 N 台被测机，攻击者拿到任意一台即可对候选字典批量算指纹反查台账明文——这正是 §5.3 立独立密钥要防的事。代价是收据视图比 §5.5 少一位指纹，可接受；需要指纹时由 `lg ingest` 回填。

### 23.3 与 preflight 的联动

`LF-010`（§7）在 T-2 扫描脚本/指令/手册：出现绕过 `lg-view` 的直接读取命令即 **BLOCK**。这样"忘了用 lg-view"会在开跑前被挡住，而不是事后审计才发现。

### 23.4 残余风险（明写）

`lg-view` 只拦"按约定行事的人"。**它拦不住**：操作者用编辑器打开文件、在 `ssh` 交互式 session 里随手 `less`、或用 DSH 的 `ops_bash` 直接读。真正的强制力只能来自"服务器上没有别的读权限"（文件 0400 + 只允许 `lg-view` 以服务账号运行），这属于主机加固，超出本方案范围，作为 §26 的已知边界记录。

---

## 24. 规范化层与金标 corpus（v2.3 新增）

### 24.1 没有规范化层，四态回归必然失真

本月两个真实攻击手法反推出的硬需求：

| 系统 | 实测形态 | 不规范化会怎样 |
|---|---|---|
| A（支付网关）| 私钥经 `extractvalue` **逐段 hex** 外带，31 字符/段、`~` 前缀 | 片段指纹 ≠ 完整私钥指纹 → 下月整块出现被判 **NEW** 而非 REPEAT；反之亦然 |
| B（量化系统）| 密码以 **MD5 传输**（`12ef7c5f…`）、库内是加密 blob、脚本里是明文 | 同一口令三种表示三个指纹 → 轮换判定失真 |

### 24.2 规范化流程（指纹前置）

```text
raw span
  → 1) 分片检测与重组：extractvalue '~' 前缀 + substr 分段标记 + 连续同行/邻行 hex 片段
  → 2) 文本归一：PEM 去空白/换行；base32 转大写；hex 转小写
  → 3) 密码表示等价类：plaintext / md5(plaintext) / 已知哈希 → 归一到 plaintext 再指纹
  → 4) HMAC 指纹（§5.3）
```

等价类必须是**闭集**（枚举 md5/sha1/sha256 的已知变换），不接受"猜一个哈希算法试试"——否则台账里会出现跨算法的假等价。

### 24.3 PATH_CLOSED：指纹消失 ≠ 已轮换

下月 SQLi 被修复后，**同一凭据根本读不出来**——指纹消失证明的是"路径关闭"，不是"凭据已轮换"。已出境的那份永远有效。

修订 §6.3：

```text
absent = S_prev - S_now 且存在对应 rotation task
  irreversible == false                              -> VERIFIED
  irreversible == true 且无 ROTATION_PROOF            -> PATH_CLOSED
  已有 ROTATION_PROOF                                 -> VERIFIED
```

**不可逆资产（私钥 / 交易所 key / TOTP seed）在 P0 强制 verify_method=BOTH**：指纹消失 + 轮换证明双条件才许 VERIFIED。PATH_CLOSED 在总览卡片上**仍然标红**，文案是"看不见了，但没证明换过"。

### 24.4 金标 corpus（抽取器回归测试集）

```text
tests/golden_corpus/
  a_frag_private_key/      分片私钥（hex 分段、~ 前缀、31 字符/段）
  b_md5_password/          明文 / md5 / blob 三表示
  b_exchange_key/          64 位 key 对
  seed_b32/                TOTP seed
  negative/                平台 ID、JWT 段、SHA256、纯大写串（误报样本）
```

**只用本月证据的合成变异（改字符保结构），不放真凭据。** 验收：分片私钥 / MD5 密码 / 64 位 key 的**召回率 100%**，平台 ID / JWT / SHA256 的**误报率 <1%**。

### 24.5 工时影响

原 6 天估算**未含此项**。抽取器 + 规范化 + 金标 corpus 至少 +1~2 天（见 §26.3）。

---

## 25. 运行期豁免与 L2 静态加密（v2.3 新增）

### 25.1 运行中原地脱敏会打断 Strix

§21.3 挂钩点 B 说"每 5 分钟扫产物并原地脱敏"，但 Strix 会读**自己产出的文件**：`session.json` 的 token、vulnerabilities writeup、coverage。watcher 把 `session.json` 原地替换成收据 → **resume 直接失败**。

**修订：live-file 白名单**

| 文件 | 运行期 | finalize 时 |
|---|---|---|
| `session.json` / `token*` / agent 状态文件 | **豁免不脱敏** | 脱敏 + 归档 |
| `vulnerabilities/*.md` | 豁免（agent 会重读）| 脱敏 |
| `artifacts/*` 新增产物（非 agent 打开）| 脱敏 | 脱敏 |

判据：白名单优先于"新增即脱敏"；非白名单文件用 `lsof` 检查是否被 agent 打开，开着就跳过、留待 finalize。

### 25.2 L2 明文证据区静态加密（升为硬验收）

原方案只在 §21.3 顺带提了一句"加密"。**升为硬验收**：L2 目录用**独立第三把密钥**（与 `LEAK_GUARD_FP_KEY` 分离）或 age 公钥加密静态落盘。

验收：**把 L2 目录整体拖到另一台机器，离线不可读**——否则只是"攻击地图换了个存储位置"。

---

## 26. CLI-first（B-lite）：形态裁决与修订实施顺序（v2.3 新增）

### 26.1 裁决

审核结论：**采纳方案 B（独立服务），但按 CLI-first 裁剪**。理由：

- 操作者只有 **1 个**，每月脉冲 **3 天**——CLI 就是全部界面；
- 服务化（REST + SSO + 前端）不增加任何防泄露能力，只增加部署面；
- 但 §19.3 的三条硬约束**原样保留**：独立仓 / 独立 DB / 独立密钥 / 依赖单向。

### 26.2 裁剪后的形态

| 项 | 原 B | **B-lite（v2.3）** |
|---|---|---|
| 仓库 | 独立仓 + 服务 | 独立仓（或 ops-ai 同级目录），**不进 ops-ai app/** |
| 界面 | REST + SSO + 前端四 Tab | **CLI 六个子命令**：`lg preflight / ingest / egress / finalize / rotation / report` |
| 存储 | 独立 DB 服务 | **SQLite**（同 ops-ai 单机形态；已核实 app/db/base.py:8 build_database_url 无 Postgres 依赖）|
| 集成 | ops 四接缝 | **P4 可选增量**，届时再接；接缝设计不变 |
| 前端 | P5 | 最后，可无限后置 |

### 26.3 修订实施顺序（约 5.5 天）

| 阶段 | 内容 | 量 |
|---|---|---|
| **P0a** | redaction + **规范化层** + 指纹引擎 + **lg-view** + 金标 corpus | **2d** ✅ 已完成，见 §26.7 |
| **P0b** | SQLite 7 表 + `ingest`/`egress`/`target`/`session`/`close`/`overview` | **1d** ✅ 已完成，见 §26.8 |
| **P1** | 四态回归（含 **PATH_CLOSED**）+ 工单 + `finalize` | **1d** ✅ 已完成，见 §26.9 |
| **P2a** | `preflight` LF-001~**010** 门禁 | **0.5d** ✅ 已完成，见 §26.10 |
| **P2b** | `lg-run`/`lg-finalize` 包装器（含 **live-file 豁免**）| **0.5d** ✅ 已完成，见 §26.11 |
| P3 | 报告生成（对齐现有两份报告章节）+ 月度手册 | 0.5d |
| P4（可选）| REST + SSO + ops 只读集成（§19.4 四接缝）+ 前端 | +2d |

### 26.4 下月测试前的最小可用集（约 3 天）

**= P0a + P0b + P2 里的 `lg-view` 与 `preflight`**：先把**读侧**和**硬编码**堵上；台账与回归随 P1 补齐。

### 26.5 试点顺序

**先系统 B**（数据已本地化、证据齐全、端点已是 127.0.0.1），跑通一轮后再套系统 A。系统 A 的 T-2 整改（instructions 去明文、端点切本地）是 preflight 通过的前提，§21.5 已列，照办。

### 26.6 本版验收补充（全局编号续 §21.8 的 12~14，v2.6 统一编号修 D6）

15. `lg-view` 对含 PEM / MD5 / seed 的样本输出零明文，且 `--raw-approve` 无有效令牌时拒绝；
16. 分片私钥经规范化后与完整私钥**同指纹**；MD5 与明文密码**同指纹**（金标 corpus 用例）；
17. 不可逆资产在仅"指纹消失"时落 **PATH_CLOSED**，不落 VERIFIED，总览仍标红；
18. Strix 运行期 `session.json` 不被改写（live-file 豁免生效），finalize 后已脱敏；
19. L2 目录复制到另一台机器后离线不可读。

### 26.7 P0a 实现状态（2026-12-01，代码在 D:/code/leak-guard）

独立仓已建立并可运行。**不是规划，是可执行代码。**

| 文件 | 内容 | 对应设计 |
|---|---|---|
| `src/leak_guard/fingerprints.py` | keyed HMAC 指纹；密钥缺失/过弱/占位值一律抛异常，**永不降级为 sha256**；epoch 参与消息 | §5.3 |
| `src/leak_guard/strength.py` | 密钥强度判定本地副本（**不 import ops-ai**，保持单向依赖） | §5.3 |
| `src/leak_guard/normalize.py` | `FragAccumulator` 分片重组、PEM/base32/hex 归一、密码表示等价类（闭集 md5/sha1/sha256） | §24.1–24.2 |
| `src/leak_guard/redaction.py` | 9 类抽取器 + 收据化；ingest 侧 `kind:fp8:len`、被测机侧 `kind:?:` | §5.1–5.2、§23.2 |
| `src/leak_guard/tokens.py` | **Ed25519** 审批令牌（v2.7 修 D4a 矛盾） | §23.2 |
| `src/leak_guard/view_cli.py` | `lg-view`：无指纹密钥、无台账、只验公钥 | §23.2 |
| `src/leak_guard/cli.py` | `lg scan/view/keygen/approve/verify-token/selftest`；其余子命令返回 **退出码 64** 而非假装成功 | §26.2 |
| `tests/` | **63 个用例，全绿**（5.0s） | §16、§24.4 |

**在 2026-11 真实证据上的实测**（只统计条数，未打印任何值）：

| 文件 | 命中 |
|---|---|
| `instructions-a.md` | KV_CRED 1 + B32_SEED 1 |
| `instructions-quant.md` | B32_SEED 1 + PW_REPR 1 |
| `credentials.env.template` | EXCH_KEY 2 + B32_SEED 3 + PW_REPR 1 |
| `credential_probe.json` | EXCH_KEY 4 |
| `api_infos.json`（47 KB 接口清单） | **0**（无误报） |
| 两份泄露信息评估报告 | 3~5 条 |
| 渗透测试报告 | KV_CRED 2 + B32_SEED 1 + BANK_CARD 2 |

全部 `second_pass_clean=True`：脱敏后再扫一遍零命中（验收 1/15 的行为）。

**整目录递归扫描（`lg scan <dir>`，P0a 补做）**：一次跑完当月全部材料 ——
`78 file(s) scanned, 27 with hits, 56 total {"EXCH_KEY": 2, "B32_SEED": 30, "PW_REPR": 10, "KV_CRED": 11, "BANK_CARD": 2, "CHANNEL_CRED": 1}`。
跳过 `.git`/`.venv`/`node_modules`，只扫文本后缀，**不改写任何文件**。这是 §18.2 里 ingest 之前的人工巡检动作，
也是 P2 `preflight` 的直接前身。在真实树上跑出并已修掉的两个误报：

1. `login_a.py:44` 的 `token = r3.headers.get("Token")` 被判成 KV_CRED（源码表达式）→ 新增 `_looks_like_code()`（含 `()[]{}` 或 `.get/.load/.read` 一律不认）；
2. 裸 64-hex 规则把 `sha256_of_release`、`platform_id` 抓成 CHANNEL_CRED → `_HASH_CONTEXT_RE` + `_low_diversity`。

修复后同一棵树 KV_CRED 17→11，其余类别不变。**误报率直接决定这个功能会不会被运维弃用**，所以这两个修复当验收项看。

**实现期发现并已回写的设计缺陷（v2.7）**：§23.2 原「HMAC 令牌 + 离线验签」自相矛盾——HMAC 验签必须持有同一密钥，等于把 `LEAK_GUARD_FP_KEY` 铺到每台被测机，正好违反 §5.3。已改 Ed25519 非对称。

### 26.8 P0b 实现状态（2026-12-02，代码在 D:/code/leak-guard）

数据层 + 台账 + 操作回路全部可运行。**7 张表，恰好 7 张**（验收 7b）。

| 文件 | 内容 | 对应设计 |
|---|---|---|
| `src/leak_guard/store.py` | 纯 stdlib `sqlite3`；schema 版本存 **`PRAGMA user_version`** 而非建 meta 表（多一张表就破坏"恰好 7 张"的验收断言）；WAL + `foreign_keys=ON` + busy_timeout 15000；DB 目录 700 / 库文件 600 | §4、§26.2 |
| `src/leak_guard/ledger.py` | `ensure_target/ensure_channel/open_session/ingest_text/ingest_file/record_egress/close_session/overview`；资产行按 `UNIQUE(target_id, fingerprint, kind)` 月度复用 | §4、§6.3、§10 |
| `src/leak_guard/cli.py` | 新增 `target / channel / session / ingest / egress / close / overview` 七个子命令；`ingest` 有 finding 退出码 3 | §26.2、§18 |
| `tests/test_store.py` | 15 例：表数、版本、幂等、唯一约束、枚举校验 | §16 |
| `tests/test_ledger.py` | 26 例：回归判决、去重、分片、最小化 | §6.1–6.3、§24 |
| `tests/test_cli_ledger.py` | 6 例：操作回路端到端（子进程驱动真实 CLI） | §18.1 |

**全仓 132 个用例全绿**（P0a 的 89 + 本轮新增 43）。

**判定逻辑（§6.3 的落地）**：`rotation_status` 为 `PENDING`/`IN_PROGRESS` → `LG-REPEAT-UNROTATED`（CRITICAL）；为 `DONE` → `LG-REGRESSION-AFTER-ROTATION`（CRITICAL，不许 waive）；新指纹 → `LG-NEW-EXPOSURE`。**只看 `irreversible` 与 `ROTATION_PROOF`，不看 `verify_method`**（v2.6 修 D2 的口径）。

**在 2026-11 真实证据上的月度回归实测**（4 个真实文件 × 3 个周期，只统计条数）：

| 文件 | 资产数 | 首月 | 次月 |
|---|---|---|---|
| `credentials.env.template` | 8 | NEW-EXPOSURE | REPEAT-UNROTATED |
| `instructions-a.md` | 2 | NEW-EXPOSURE | REPEAT-UNROTATED |
| `instructions-quant.md` | 3 | NEW-EXPOSURE | REPEAT-UNROTATED |
| 渗透测试报告-中文完整版.md | 4 | NEW-EXPOSURE | REPEAT-UNROTATED |

4 个文件 × 3 周期 = 12 次 ingest，**累计只有 17 行资产、51 条 finding**；同一凭据第三次出现仍是同一行（`seen_sessions` 累加）——这就是"月度重复泄露"可被自动指认的证据。

**泄漏自检（验收 8 的行为）**：直接读 `leak_guard.db` 原始字节，`YAX7YFO3XDOHBFBKYL5Q` / `jack@123` / `sk-strata` / `XY3YZGX4G2ZK4TUWOU7MNM3WB2TAENM3` **全部不出现**。台账只有 HMAC 指纹与收据。

**实现期修掉的两个真实缺陷**：

1. **KV 抽取只保留关键词、丢了完整变量名**：`db_password=...` 的 `span.meta["field_name"]` 只有 `password`，台账无法区分 DB 超级管理员与普通登录。修法 `redaction._full_field_name()` 向前回退拼出完整标识符；**分类看关键词、命名看完整名，两者职责分离**。`db_password` 因此正确落到 `DB_SUPERUSER_CRED`（CRITICAL）。
2. **Windows 管道默认 ANSI 编码**（本机 GBK）导致下游解 JSON 失败。修法：`cli._force_utf8_stdout()` 仅在**非 tty**（被管道/子进程读取）时切成 UTF-8，真实控制台保持自己的代码页。

**约束（已代码化，非文档口头承诺）**：`sessions.trigger_type` 的 DDL 层 `CHECK (trigger_type = 'MANUAL')`；全仓 `grep croniter|dispatcher|--loop` 零命中；启动不注册任何后台定时线程。

### 26.9 P1 实现状态（2026-12-03，代码在 D:/code/leak-guard）

四态回归、轮换工单、月末收敛全部可运行。**全仓 159 个用例全绿**（P0a 89 + P0b 43 + P1 27）。

| 文件 | 内容 | 对应设计 |
|---|---|---|
| `src/leak_guard/ledger.py` | 新增 `PRIORITIES` / `SLA_MINUTES`（P0 1d、P1 3d、P2 7d）、`open_rotation_task` / `update_rotation_task` / `list_rotation_tasks` / `get_task` / `get_asset`、`finalize_session`；`overview` 增补 `task_count` / `tasks_by_status` / `tasks_open` / `tasks_overdue` / `path_closed` | §4.6、§6.3、§10、§24.3 |
| `src/leak_guard/cli.py` | 新增 `finalize` / `rotation` 两个子命令；`NOT_READY` 收敛为 `{preflight, report}` | §18、§26.2 |
| `tests/test_rotation.py` | 21 例：工单强制项、四态收敛、封会话、无明文 | §16 |

**工单的强制语义（是这些"拒绝"定义了对错）**：

- 不可逆资产工单必为 **P0 + `verify_method=BOTH`**；可逆资产按敏感度 P1/P2，只验"指纹消失"。
- `status=DONE` + 不可逆 + 无 `proof_ref` → **拒绝**，原文 "DONE needs a rotation proof; fingerprint disappearance alone only reaches PATH_CLOSED"。**指纹消失 ≠ 换过密钥**（§24.3）。
- `status=PATH_CLOSED` 只许用于不可逆资产；可逆资产指纹消失即 DONE（§6.3 修 D2 后的口径）。
- `status=WAIVED` 无书面记录 → 拒绝；记录写进 `proof_ref`（含批准人 / 理由 / 到期日）。
- 不可逆资产不许把 `verify_method` 降级成 `FINGERPRINT_ABSENT`。

**"PATH_CLOSED 仍然是红的"是刻意设计**：`_sync_asset_rotation` 的映射里**故意没有** `PATH_CLOSED` 分支，资产 `rotation_status` 保持 `PENDING`，`overview.open_rotation` 继续计数并在 `path_closed[]` 单列。**看不见了但没证明换过，不能算关闭**（验收 4b）。

**两个场景的真实证据端到端实测**（只统计条数与指纹）：

| 场景 | 结果 |
|---|---|
| `credentials.env.template` 连测两月，其中 1 个可逆凭据登记 ROTATION_PROOF | 首月 9 项全 NEW；次月该凭据判 **REGRESSION-AFTER-ROTATION**（新开一张 P0 单，旧的 DONE 保留为历史），其余 7 项 REPEAT，`overview.tasks_open` 仍为 8 |
| 系统 A 文件次月缺席（其不可逆 TOTP_SEED 随之消失） | `finalize` 判 **PATH_CLOSED**（不是 VERIFIED），工单状态 PATH_CLOSED，`overview.open_rotation` 仍计 4 且 `path_closed[]` 列出该 seed；同一会话里消失的可逆 `PLAINTEXT_PASSWORD` 判 VERIFIED |

**泄漏自检**：`leak_guard.db` 原始字节里 `YAX7YFO3XD` / `jack@123` / `sk-strata` / `XY3YZGX4G2ZK` / `Sup3rSecret` **全部不出现**；工单表与 finding 表同样无明文。

**实现期修掉的三个真实缺陷**：

1. **regression 不重新标红**：`open_rotation_task` 建完新单没有同步资产状态，"换过又回来了"在总览里仍显示 DONE —— 恰是最危险那一类重复泄露不显示。修法：建单后调 `_sync_asset_rotation(..., "OPEN")`，映射补 `"OPEN": "PENDING"`。
2. **regression 按常规等级排队**：走 `_escalate_task_priority`（只升一级）时 P2 起步也到不了 P0。改为 `_force_priority(conn, task, "P0")`，语义是"轮换已证明却仍复现，不允许按常规等级排队"。
3. **`finalize` 的任务清单缺 `kind`/`fp8`**：`_task_brief` 只返回 id 类字段，人拿着清单不知道该去换哪个凭据。补 `kind` / `fp8` / `sensitivity` / `irreversible`。

**两处测试断言本身写错**（都指向同一个误解）：曾断言"regression 复用同一 task_id"与"finalize 时才新建工单"。正确语义是：**已 DONE 的工单是历史，复现要开新单**；**工单在 ingest 出判决那一刻就存在**，`finalize` 只做收敛与封印，不补建。

### 26.10 P2a 实现状态（2026-12-03，代码在 D:/code/leak-guard）

`preflight` 十条规则全部可运行。**全仓 224 个用例全绿**（P0a 89 + P0b 43 + P1 27 + P2a 65）。

| 文件 | 内容 | 对应设计 |
|---|---|---|
| `src/leak_guard/preflight.py` | `Finding` / `PreflightResult`；`run(target_id, script_paths, artifact_dir, tools_allowlist, conn, environ, check_lg_view)` 纯读、不建会话；`_rule_001`~`_rule_010`；`_host_locality`（回环 + 私有段 + `.internal` 判 LOCAL）；`_is_template` / `_is_placeholder`；`_git_tracked`；`_iter_evidence` | §7、§21.5、§23.3、§25 |
| `src/leak_guard/cli.py` | 新增 `preflight` 子命令（`--target/--scripts/--artifact-dir/--allow/--period/--by/--create-session/--force/--no-lg-view-check/--json`）；`lg target` 增 `--red-line` / `--entrypoint`；`NOT_READY` 只剩 `{report}` | §7、§18 |
| `tests/test_preflight.py` | 53 例：十条规则逐条 + 真实树回归 | §16 |
| `tests/test_cli_preflight.py` | 10 例：退出码、快照落库、BLOCK 拒建会话、LF-007 需 admin `--force` | §7、§18.1 |

**退出码语义**：`0` 通过；`3` 有 BLOCK；`2` 用法错误或门禁拒绝建会话。

**门禁与 `--force` 的关系（本版明确，避免被当成后门）**：设计 §7 写的是「任何 BLOCK 存在时不允许会话进入 RUNNING」——因此 `--force` **不能**覆盖 BLOCK，只能覆盖 LF-007（上期工单超期，本身是 WARN 但要求 admin 签字才开跑）。实现里 `if not result.ok: 拒绝` 先于 force 判断，测试 `test_force_cannot_override_a_block` 与 `test_plain_warns_do_not_need_force` 分别锁住两侧。

**真实 2026-11 证据树首跑结果**（这是这套规则第一次面对真实数据，不是构造用例）：

| 目录 | 结果 |
|---|---|
| `monthly/system-A/scripts` | BLOCK **21** / WARN 9，全部 LF-001：`instructions-a.md:14/15`、`login_a.py:16/17`、`login_a_workspace.py` 同、`totp_gen.py:4`、`resume-chain.sh:15`、`instructions-final/phase2`、两份报告（含真实明文口令与 TOTP seed）|
| `monthly/system-B/scripts` | BLOCK **25** / WARN 16：`instructions-quant.md:11/41/48`、`quant_login_*.py`、`probe_*.py`、`username_enum.py:9`、`totp_*`、两份报告 |
| `monthly/shared` | **PASS**（BLOCK 0 / WARN 2）：`LLM_API_BASE` 已是 `127.0.0.1:8080` → LOCAL，符合 §21.5「系统 B 已本地化」的判断 |

**三条实现期修正（都是真实数据才暴露的假阳性，逐条写清否则下月会重犯）**：

1. **占位值被当成凭据**：`shared/env-strix.sh:10` 的 `LLM_API_KEY="local-placeholder"` 在 4 个文件里同值命中。修法：LF-001 增加占位词判定（`placeholder` / `changeme` / `example` / `<` `>` / `todo` / `redacted` / `local-`）。**判据是内容但只判"明显不可能真"的词**，不是白名单整文件——否则等于给自己开洞。
2. **模板 URL 被当端点**：`system-A/scripts/env-strix-instabox.sh:3` 的 `LLM_API_BASE="http://<代理IP:端口>/v1"` 被判 EXTERNAL 而 BLOCK。修法：含 `<` `>` `{` `}` `$` 的值直接跳过 LF-004（仍不进入 endpoints 清单，因为它不是一个端点）。
3. **同一凭据同一行抽两次**：`渗透测试报告-中文完整版.md:188` 的银行卡被报两遍（同一 fp8）。修法：`_rule_001` 按 `(kind, value)` 去重。

**顺带修掉的两个抽取器缺陷（不在原计划内，是跑真实数据时倒逼出来的）**：

1. **KV 规则可以跨行匹配**：`_KV_RE` / `_KV_QUOTED_RE` 的分隔符用 `\s*`，于是 `if not token:` 换行后的 `token = r3...` 被当成 `token = token`，**把标识符本身记成了凭据**（`login_a.py:46` 的 `[LG:KV_CRED:2068e1c6:5]`）。改成 `[ \t]*` 后该假阳性消失。这是 P0a 就存在的缺陷，P1 的台账里一直有这条噪声。
2. **Luhn 太弱的银行卡判定**：全 0 / 全 1 串天然通过 Luhn，报告里的 UUID 尾段 `0000-0000-0000-0000-000000000000` 被记成银行卡。修法：`len(set(digits)) < 4` 直接排除。

**已知的、刻意不判的情形**（写在这里，免得被当成漏判）：

- `login_a.py:16` 的 `ACC, PWD = "ai-test", "YAX7YFO3XDOHBFBKYL5Q"` 里 `PWD` 被判 KV_CRED（7 字符，值形如 `aa-aaaa`，是账号不是口令）——元组解包的左侧名与右侧第 N 个值没有对应关系，靠正则判不出来。**误报一条比漏报一条安全**，保留。
- 注释里的 `# cat evidence/...` 不触发 LF-010（那是反面例子）。反过来说，LF-010 只能拦"按约定行事的人"，§23.4 的残余风险不变。

### 26.11 P2b 实现状态（2026-12-01，代码在 D:/code/leak-guard）

运行期脱敏与收尾包装器可运行。**全仓 276 个用例全绿**（P0a 89 + P0b 43 + P1 27 + P2a 66 + P2b 51）。

| 文件 | 内容 | 对应设计 |
|---|---|---|
| `src/leak_guard/runner.py` | `FileOutcome(path, action, spans, reason)` / `SweepReport`（`by_action` / `redacted_spans` / `render()`）；`is_live_file` / `is_artifact`（fnmatch 匹配相对 posix 路径）；`_open_file_set()`（`lsof -F n`）；`_rewrite`（先写 `.lg-tmp` 再 `os.replace`）；`sweep(conn, session_id, run_dir, *, finalize, open_files)`；`quarantine_strix_cache` | §21.3 B/C、§25.1 |
| `src/leak_guard/cli.py` | 新增 `sweep` 与 `run` 子命令；`_Watcher` 线程（挂钩点 B）+ `_start_watcher`；`_record_run` 把 `runs[]` 追进会话快照 | §21.3、§18 |
| `tests/test_runner.py` | 30 例：白名单行为、finalize 才脱敏、artifacts 立即脱敏、lsof 缺失降级、`_rewrite` 两个拒绝条件、入账耦合、权限保留 | §16、§25.1 |
| `tests/test_cli_runner.py` | 15 例：退出码、门禁拒启动、快照落库、watch 期间已脱敏、quarantine | §16、§21.3 |
| `scripts/lg-preflight` / `lg-run` / `lg-finalize` | 三个 bash 包装器（挂钩点 A/B/C），参数全部走环境变量 | §21.4 |
| `tests/test_wrappers.py` | 7 例：用 stub `lg` 验 argv 拼装、退出码透传、`--` 分隔、缺参时报用法错 | §21.4 |

**live-file 豁免的判据（§25.1 的实现口径，按优先级）**：

1. **白名单优先**：`session.json` / `token*` / `agent_state.json` / `state.json` / `vulnerabilities/*.md` → `finalize=False` 时一律 `deferred-live`，**不动它**（agent 会重读，原地替换会让 resume 失败）。
2. **非白名单**用 `lsof` 看是否被打开：开着 → `deferred-open`，留待 finalize；`lsof` 不存在（Windows / 精简容器）→ 返回 `None`，**降级为直接脱敏并在报告里注明**（宁可打断也要清掉，因为判不了就等于没保护）。
3. `artifacts/*` 新增产物不看 lsof，**直接脱敏**（那是产物，不是输入）。

**原地脱敏是这个工具唯一有破坏性的动作**，所以 `_rewrite` 有两道硬拒绝，任一触发就记 `skipped-rewrite-failed` 而不是将就写盘：

- **拒绝膨胀**：`len(payload) > original_size * 4 + 4096` —— 收据比明文长得多时（比如极短的 4 字符口令），膨胀后的文件可能把 agent 的解析弄坏。
- **拒绝仍有明文**：替换后重新 `extract()` 必须为空，否则说明抽取与替换的 span 不一致，写下去等于假装清干净了。

**退出码语义**：`lg sweep` → `0` 干净 / `3` 有 `redacted` 或 `skipped-rewrite-failed` / `2` 目录或会话不存在。`lg run` → 子进程退出码优先；子进程为 0 时，有泄漏给 `3`。

**两条本版才定下来的语义（写清否则下月会退回去）**：

1. **BLOCK 时不启动子进程**。`lg run` 先跑 `gate.run`，有 BLOCK 直接返回 3，**不调 `subprocess`**——这正是 §21.3 挂钩点 A 的意义：省一次 4 小时的白跑。测试 `test_run_refuses_to_start_when_the_gate_blocks` 用"子进程若启动就会写 marker 文件"来证明它真的没启动，而不是只看退出码。
2. **监视器命中过就算泄漏**。曾写成只看最后一次 sweep 的结果，于是 watcher 已经把文件脱敏、末尾扫描干净 → 返回 0。改为 `watch_hits > 0` 也判泄漏，理由是**运行期间明文确实落过盘**：它可能已被 agent 读进上下文、写进 `.strix` 日志或发到模型端点，末尾的清白不能抵消这件事。

**真实数据端到端（拷一份 `monthly/system-A` 到临时目录扫，原件不动）**：

| 轮次 | 结果 |
|---|---|
| 第一遍 | 30 个文件：`clean` 19 / `redacted` 11，脱敏 **24 处**，入账 24 assets / 11 findings，ingest 失败 0 |
| 第二遍 | `clean` 30 —— 说明目录里**真的不再有明文**，收据不会被重复脱敏 |

**bash 接线（`scripts/` 三个包装器已落地）**：

| 包装器 | 做什么 | 关键点 |
|---|---|---|
| `lg-preflight` | 调 `lg preflight --json`，从输出里取 `scanned.session_id` 打印 `LG_SESSION_ID` | **不用 `python3` 解析 JSON**，改 `sed` 取一行——被测机不一定装 Python，门禁脚本不该为一行字符串引入解释器依赖 |
| `lg-run` | 拼 `lg run` 参数后 `exec` | 命令用 `--` 分隔转发；子进程退出码原样透传 |
| `lg-finalize` | `lg sweep --finalize` 后 `lg finalize` | 两步分开，收尾扫描失败不阻止封会话（否则泄漏会卡住月度闭环） |

三个脚本的参数**全部走环境变量**（`LG_TARGET` / `LG_SESSION_ID` / `LG_RUN_DIR` / `LG_EGRESS` / `LG_QUARANTINE` / `LG_META` …），因为它们要在 `nohup` 与 `ssh` 的命令行里出现，参数化位置参数在那种场景下不可读也不可复用。

**写 bash 时踩到的一个真坑（已修，写进用例的注释）**：`set -euo pipefail` 下不能写 `[ -n "${LG_SESSION_ID:-}" ] && ARGS+=(--session ...)`——条件为假时整行返回 1，**脚本直接退出**。第一版就这样，`lg run` 一启动就退出码 1。全部改成 `if ... then ... fi`。

**尚未做（下一轮）**：把三个包装器接进 `launch-a.sh` / `quant-scan-chain.sh` / `a-scan-chain.sh`（§21.4 清单，属于改被测机上的现网脚本，等下次开机一起做），以及 `instructions-a.md:14-15` 去明文、`credentials.env.template:17-18` 端点切本地。**真实 Strix 端到端未验证**：大模型服务器是按需付费的，测试结束后已关机，本轮全部验证都停在"本地子进程 + 真实证据树副本"这一层，没有假称跑过 Strix。

### 26.12 新增一个被测系统的落地方式（2026-12-01）

回答的问题：**下个月要加第三个系统，到底要配什么、从哪启动。** 结论先给：**只配不改** —— 三个 bash 包装器只读 `LG_TARGET` / `LG_SCRIPTS` / `LG_RUN_DIR` 这些环境变量，内部没有写死任何系统名；LF-004 认的是**变量名后缀**（`_API_BASE` / `_BASE_URL` / `_LLM`），所以 `SYS_C_STRIX_LLM` 会被自动识别，规则表一行都不用动。

**配置基线一律取系统 B（已跑通），不取系统 A。** 系统 A 的 `env-strix.sh` 至今指向 `cc.mtgame.club`，照抄它等于让新系统天生带一条 LF-004；系统 B 的是本机 Strata + `chat_completions` + 遥测关闭，是唯一被验证过能跑完一轮的形态。

`lg system init <code> --name <名> --url <URL>` 生成 8 个文件（`src/leak_guard/scaffold.py`）：

| 文件 | 内容 | 为什么是这个形态 |
|---|---|---|
| `env-strix.sh` | 系统 B 的模型接入段 | 默认 `127.0.0.1:8080`，注释里写明「改外部即 LF-004 BLOCK」|
| `strata-launch.sh` | 256k 上下文启动配方 | **API key 从环境读**，写进脚本会被 LF-001 记成硬编码 |
| `totp_gen.py` | RFC 6238 取码 | seed 从 `@@PREFIX@@_TOTP_SEED` 读，同样不落文件 |
| `chain-<code>.sh` | 扫描链 | 只放 `-t` / `--instruction-file` / `--max-turns`，其余走 env |
| `launch-<code>.sh` | 一键开跑 | **门禁不过就 `exit 3` 且不启动**（挂钩点 A）|
| `instructions-<code>.md` | 授权指令 | 账号口令写「从 credentials.env 读」，不写明文 |
| `credentials.env.template` | 凭据模板 | 唯一需要人手工填的一份 |
| `SOP.md` | 六步接入手册 | 含四个会 BLOCK 的坑 |

**脚手架自身必须过门禁**，否则等于出厂即 BLOCK。`tests/test_scaffold.py` 里 `test_generated_tree_passes_the_gate` 直接拿生成结果跑一遍 `preflight.run`，断言 `result.ok`；另一个用例断言生成树里**只出现 LOCAL 端点**。

**生成物里不许有真凭据**（`test_generated_files_contain_no_real_credential`）：占位值 `local-placeholder` 除外 —— 那正是 LF-001 的占位词判定要放过的，否则每个新系统的 env 模板都会自带一条假阳性。

配套的接入顺序（`SOP.md` 的内容，也是下月真正要照着做的）：

```bash
lg system init sys-c --name '系统C' --url https://c.example.test --register \
    --red-line readonly=true --red-line rate=5rps   # 不配 red_line 会被 LF-006 BLOCK
cd system-sys-c
cp credentials.env.template credentials.env && chmod 600 credentials.env   # 唯一的填空步
./strata-launch.sh                                  # 起本机模型
export LG_TARGET=<上一步的 target-id> LEAK_GUARD_FP_KEY=...
./lg-preflight                                      # 0 才继续；3 = 别开跑
./launch-sys-c.sh                                   # 内含 lg-run：盯产物 + 收尾脱敏
```

**实测（本版跑通的两条对照）**：

| 对象 | 结果 |
|---|---|
| `lg system init` 刚生成的 `system-sys-c/` | **PASS（BLOCK 0 / WARN 0）**，端点列出 `LLM_API_BASE LOCAL http://127.0.0.1:8080/v1` |
| 同一个门禁扫真实的 `monthly/system-A/scripts` | **BLOCKED 21 / WARN 8** —— 这就是"照抄系统 A"会遇到的状态 |

**这条对照暴露了 LF-003 的一个反向假阳性（已修）**：`env-strix.sh` 与 `credentials.env.template` 被报"整个文件没有任何 env 间接层"——可 env 文件**本身就是那层间接**。修法：`_is_env_file()`（`env` / `env-*` / `.env` / `*.env` / `*.template`）跳过 LF-003；普通脚本照旧（`test_lf003_still_fires_on_a_plain_script` 锁住另一侧）。**这不是构造用例发现的，是拿门禁扫自己生成的脚手架时发现的** —— 所以"生成物必须过自己的门禁"这条测试有实际价值。

**还缺的一块（明写，别当已完成）**：`monthly/` 下没有「本月要跑哪几个系统」的注册表，`lg overview` 按月算到期但不知道谁漏跑。要么加一张 `leak_guard_systems` 视图，要么在 `monthly/README.md` 里维护一份清单并由 `lg overview --all` 汇总 —— 后者更符合「CLI-first、不加表」的取舍，但需要人守纪律。

### 26.13 审核结论留档

审核方结论（原文要点）："方案质量高，推荐采纳其方案 B，但按 CLI-first 裁剪实施"；核实 §19.4 引用的 ops-ai 集成点全部真实存在（`report_center.py:25`、`tool_registry.py:847`、`secrets_policy.py:109`）；**1 个结构性盲区 + 4 个必修缺陷**已并入 §23~§25。反对方案 A 的理由被强化：**ops-ai 自身就是被管对象之一，攻击地图入库等于给运维系统挂靶。**

---


---

## 27. 全本地模型化与"去编排 agent"的边界（v2.4 补，含待验证项）

回答一个问题：**改造后是否全部由本地模型驱动、测试执行是否不再需要 DSH 这类 agent？**
答案要分三层，不能用一句话回答。

### 27.1 三层拆开看

| 层 | 谁在跑 | 现状 | 改造后 | 需要模型吗 |
|---|---|---|---|---|
| 扫描编排 | **Strix**（自治 agent，自己决定读什么/写什么/塞什么进上下文）| 系统 B 本地 Strata；**系统 A 走外部 cc.mtgame.club** | 两者都指向 `127.0.0.1:8080` | 需要，**且可全本地**（系统 B 已证明）|
| ~~验证码视觉~~ | ~~`captcha_vision4.py` / `captcha_solve.py` → qwen4-max~~ | 两系统外部调用 | **不在范围** | 需要模型，但**不构成敏感信息出境（v2.5 排除）** |
| Leak Guard 本体 | 确定性 Python（正则抽取 + 规范化 + HMAC + SQLite + 报告模板）| — | — | **完全不需要模型** |
| 操作者 / 报告 | 人，或 DSH 类 agent | 本月由 DSH（qwen4-max）驱动 | 六条 CLI 命令 + `lg-view` | 不需要；若仍用 agent，须指本地端点 |

### 27.2 结论一：Leak Guard 不是"AI 功能"

台账、指纹、四态回归、preflight、报告生成**全是确定性代码**，不含任何模型调用。它不会因为"模型在哪"而改变泄露面——这是有意的设计：**防护设施本身必须是可验证的确定性逻辑，不能是另一个需要信任的黑盒。**

### 27.3 结论二：验证码视觉不在敏感信息范围内（v2.5 修订）

**已核实成立的部分**：系统 B 的 Strix 全部代理推理走 `http://127.0.0.1:8080/v1`（本地自建 Strata，256k 上下文），两份报告均背书"系统 B 敏感数据仅留本地"。

**验证码视觉不计入敏感信息（v2.5 按用户判定排除）**：

验证码是「公开可再生的挑战值 + 一次性答案」——服务端每次随机出图、答完即废，图像里只有图形点选（我核对了 `monthly/system-A/scripts/captcha_vision4.py:36-40` 的 payload：只有 `type:text` 的图标命名指令 + `type:image_url` 的验证码切片 base64，**不含账号、凭据、业务数据**）。因此：

- 不登记 `leak_guard_channels`，不产生 `leak_guard_egress` 记录，不列整改清单；
- 不计入 §16 / §27.7 验收；
- 视觉走外部还是本地，属于**测试工具链选型**问题，不是泄露防护问题，本方案不裁决。

**遗留的边界（仍由其他条目覆盖，不因此放行）**：

- 若登录**脚本**里硬编码账号/TOTP seed，由 LF-001（脚本凭据扫描，扫描面含 `*.py/*.sh/*.md/*.env`）与 LF-002 覆盖；
- 若把**带账号信息的整页截图**交给视觉模型（而不是验证码切片），那是另一类出口，由 LF-004（模型通道预检）与 §23 `lg-view` 覆盖——判断标准是"图里有没有人/系统凭据"，不是"用没用视觉模型"。

### 27.4 结论三：月度执行可以不需要 DSH，但"不需要 agent"是错的

- **不需要的部分**：`lg preflight / ingest / egress / finalize / rotation / report` 与 `lg-view` 全是命令行，人手敲即可，**零 agent 参与**。这正是 B-lite 裁剪的价值——把"必须有个 AI 在旁边"变成"一个人按顺序敲命令"。
- **仍然是 agent 的部分**：**Strix 本身就是自治 agent**。它自己规划、自己读文件、自己决定上下文。换成确定性脚本就等于放弃 Strix，本轮不在讨论范围。
- 因此准确表述是：**"测试执行不再需要 DSH 这类通用编排 agent 介入"**，而不是"不需要 agent"。

### 27.5 若仍要 agent 辅助（排障、写初稿）

**把它指向本地 Strata，而不是禁用。** DSH 的模型端点是可配置的，指到本地端点后它就不再是出境通道。排障时确实需要一个能读日志的助手，强行禁止只会让人绕开流程——不如让它走本地。

**但这件事没验证过，不能当既成事实（v2.6 修 D7）**：Strata 监听在 LLM 服务器的 loopback，DSH 跑在操作者本地 Windows 上，两者不同机器——"指到 `127.0.0.1:8080`"实际需要**先建 SSH 隧道**把本地端口转到 LLM 服务器（`ssh -N -L 8080:127.0.0.1:8080`）。此外还需冒烟确认两件事：① Strata 的**工具调用格式**能否被 DSH 的 agent 循环接受（不是所有本地 OpenAI 兼容端点都完整支持 tool_calls）；② `~20 tok/s` 的吞吐能否支撑多轮编排（Strix 那种长会话会明显变慢）。**未通过冒烟前，DSH 辅助路径按"不可用"处理**，不要写进月度手册当作推荐做法。

### 27.6 本地化不替代读侧闸门

即使全部本地，`lg-view`（§23）仍然必须有：本地模型照样落盘、日志照样留存，证据文件在磁盘上本身就是明文。**本地化消除的是"网络出境"，不消除"本机留存"。** 两者是正交的两件事。

### 27.7 验收补充（全局编号续 §26.6 的 19，v2.6 统一编号修 D6）

20. 两系统 Strix 端点均为 `127.0.0.1:8080`（`env-strix.sh` 实测，非文档声称）；
21. **（v2.6 修 D7-九.2）视觉出口的分层登记**：验证码切除片（`captcha_vision4.py:36-40` 那种只含图标命名指令 + 点选切片）**不得**在 `leak_guard_channels` 登记；而**非验证码视觉出境**（整页截图、含账号/工单/接口数据的图像）**必须**登记并触发审查。判定标准是"图里有没有凭据或业务数据"，不是"用没用视觉模型"；
22. **（v2.6 修 D7）月度执行全程无 DSH/通用 agent 参与**：范围限定为 `preflight→ingest→finalize→report` **这条 LG 六命令管线本身**；Strix 作为被测系统的自治 agent 照常运行，不在本条约束内（§27.4 已说明二者不是一回事）。

Open objectives: 用户已问"下月如何操作"（§18）、"是否需要独立系统"（§19/§20）、"strata+strix 下月怎么集成"（§21）、"手动触发不做计划任务"（§22）、"审核五项修订并入 v2.3"（§23~§26）、"是否全本地模型化 + 去 DSH agent"（§27）、"验证码不属于敏感信息，排除"（v2.5 落实）、"并入第二轮 v2.5 复审 7 项缺陷"（v2.6 落实：D1/D2 语义贯穿、D3 密钥名、D4 lg-view 令牌与密钥分发、D5 编号、D6 全局验收编号 12~22、D7 隧道冒烟前置 + 验收 22 范围限定、九.1 LF-004 白名单、九.2 验收 21 分层登记）。**文档侧已无待修项；待用户决策：是否开工 P0a（lg-view 离线验签 + 规范化层 + 指纹引擎 + 金标 corpus，约 2 天）——按复审建议可直接开，把 D1/D2 正确语义先写进 test_leak_guard_regression_contract.py。**
