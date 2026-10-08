# 安全日报：巡检项「服务器巡检结果」逐项明细

**日期**：2026-10-08 ｜ **触发**：用户反馈
「当前生成的巡检日报，增加 巡检项 服务器巡检结果 明细展示，当前汇总信息 无法详细区分具体 结果」

## 症状

安全日报 HTML（`security_daily_<date>_*.html`）只有两段：

1. 「📊 概览」：服务器 74 台 / 成功 74 / 中危 1 / 封禁IP 1 …
2. 「🖥️ 巡检到的服务器」：每台**一行**（状态 / 风险 / 巡检项数 / 登录失败数 / 封禁IP数 / 负载 / 风险原因）

问题：**有 1 台中危、1 个封禁 IP，但看报告无法知道是哪台、具体哪个巡检项**；
每台只给「巡检项 4」这种计数，登录记录 / 登录失败 / 账户变更 / fail2ban 封禁 / 系统负载的
逐项结果全部丢失（只在库里 `security_daily_reports.items` 里躺着）。

## 根因

| 层 | 现状 | 后果 |
|---|---|---|
| 渲染层 `report_center._security_daily_html` / `_security_daily_markdown` | 只渲染 `servers[].summary` 的计数列 | 明细列（items）根本没进模板 |
| 载荷层 `security_daily.aggregate_and_archive` | `payload["servers"] = results`，而 `results` 来自 `collect_server_report` 的**精简返回**（只有 items_count / summary） | 报告载荷里没有逐项明细 |
| 采集层 `collect_server_report` → `SecurityDailyReport.items` | 结构化 items（含 events/entities/ips/load_avg）**已入库** | 数据在，只是没被用起来 |

设计取舍：**不**把 items 塞进 `collect_server_report` 的返回值（那会经
`ops.inspection.run_security_daily` / `ops.security_report.collect` 的响应进入 Agent 会话上下文——
与「减少上下文膨胀」方向相反），而是在**归档时**按 `report_date` 从日报表回读 items 注入报告载荷。

## 实现

| 文件 | 改动 |
|---|---|
| `app/services/security_daily.py` | `aggregate_and_archive`：按 `report_date` 从 `security_daily_reports` 批量回读 `(server_name, items)`，注入 `payload["servers"][i]["items"]`（回读失败仅告警，报告降级为「无逐项明细」）；传入的 results dict 不被原地改写 |
| `app/services/report_center.py` | 新增 6 个 helper：`_security_daily_item_title/summary/detail`（按 kind 归一化：登录记录=成功 N 次+事件行、登录失败=N 次、账户变更=N 项+实体、封禁=N 个+IP、负载=1m/5m/15m+up）、`_security_daily_server_status`、`_security_daily_load_str`、`_security_daily_focus_rows`（风险非 LOW / 登录失败>0 / 封禁>0 / 采集失败），以及双渲染器 `_security_daily_detail_html` / `_security_daily_detail_markdown` |
| `app/services/report_center.py` | HTML：新增「🔍 服务器巡检结果明细」卡片 = **⚠️ 需关注速览**（服务器/状态/风险/登录失败/封禁IP/风险原因，服务器名锚点跳转）+ **🧾 逐台逐项结果**（每台一个 `.srv` 区块：表头摘要 + `巡检项 / 结果 / 明细` 三列表格）；概览表服务器名变为 `<a href="#srv-N">`；新增 `.srv / h3 / .muted / pre.detail / a` 样式 |
| `app/services/report_center.py` | Markdown：同结构（`## 服务器巡检结果明细` → `### 需关注` → 每台 `### <server>（状态/风险/巡检项/登录失败/封禁IP/负载）` + 逐项表） |
| `tests/test_security_daily_detail_render.py`（新增 5 例） | 逐项明细渲染、需关注速览、HTML 转义 + 超长截断（600 字）、Markdown 明细、归档载荷回读 items |

渲染口径：
- 明细正文优先结构化子项（登录事件行 / 账户变更实体 / 封禁 IP），退回原始 `detail` 文本；
  单条明细截断 **600 字**（追加「…（已截断）」），列表最多 10 条（追加「…（共 N 条）」）。
- 每台明细**默认全部展开**（不用 `<details>`）：用户诉求就是「看得见」，且便于整页检索/打印；
  74 台展开后报告约 100-150 KB，浏览器/邮件附件无压力。
- 全部明细与服务器名走 `_html_escape`；Markdown 侧走 `_table_value`（管道符/换行安全）。

## 测试

```text
pytest tests/test_security_daily_detail_render.py tests/test_security_daily_report_contract.py \
       tests/test_inspection_report_render_contract.py tests/test_iter39_report_center_contract.py \
       tests/test_security_daily_api_entry.py tests/test_security_daily_lock_retry.py \
       tests/test_server_security_hardening.py tests/test_round12_security_hardening_contract.py
→ 74 passed
```

## 线上验证（NAS ops-backend，2026-10-08 14:26-14:31）

部署（源码 -> 镜像 -> 容器）：

| 项 | 证据 |
|---|---|
| NAS 源码 md5 | `7d4a64ffd5e126a3fc15db956c617389 report_center.py` / `8926ef475ea322ca6dd3dc0984b65bd2 security_daily.py`（= 本地 md5） |
| 镜像/容器 | `docker compose build && up -d` → `ops-backend Up (healthy)`，容器内两个文件 md5 与本地一致 |
| 接口 | `/healthz` → `{"status":"ok","service":"ops-platform"}` |

**重建 2026-10-08 日报**（不重新 SSH 采集 74 台：直接按 report_date 从 `security_daily_reports` 回读）：

```text
ROWS=74 WITH_ITEMS=74
ARCHIVE={"summary": {"report_date": "2026-10-08", "server_count": 74, "ok_count": 74,
         "failed_count": 0, "high_count": 0, "medium_count": 1,
         "login_failures_total": 0, "banned_ips_total": 1},
         "archive": {"md": "f92805c88ab14062b91e911c8eeb9c18",
                     "html": "57535ecb4f574fc19a73accee9161b07"}}
HTML=/data/reports/security_daily_2026-10-08_20261008_063159_57535ecb.html 82258 bytes
```

效果对比：

| 指标 | 改前 | 改后 |
|---|---|---|
| 同日期 HTML 体积 | 13,857 B（只有汇总表） | **82,258 B** |
| 逐台明细区块 | 0 | **74 个**（`class="srv"`，= 74 台） |
| 「有 1 台中危 / 1 个封禁 IP」能否定位 | ❌ 只能看到计数 | ✅ 「⚠️ 需关注」直接点名 `T1-T2`｜ok｜MEDIUM｜登录失败 0｜封禁IP 1｜原因「封禁 IP 1 个」，锚点跳转 `#srv-44` |
| 每台巡检项结果 | 只有「巡检项 4」计数 | 逐项 `巡检项 / 结果 / 明细`（登录记录成功次数与事件行、登录失败次数、账户变更项与实体、封禁 IP 列表、负载 1m/5m/15m + uptime 原文） |

- 采回本地留档：`C:\\Users\\admin\\Downloads\\security_daily_2026-10-08_detail.html`（82,258 B，含 `服务器巡检结果明细` 与 74 个锚点）。
- **次日自动生效**：每日采集 `collect_all → aggregate_and_archive` 与本次重建走**同一条**归档路径（单测已覆盖 items 注入），无需再手工重建。
- 回滚物已就位：镜像 tag `ops-ai:pre-secdaily-detail-20261008-142552`（= 旧 `c66531ad59b9`）、
  源码包 `/vol1/@appdata/ops/backups/src_pre_secdaily_detail_20261008-142552.tgz`。

## 回滚

- 源码 tgz：`/vol1/@appdata/ops/backups/src_pre_secdaily_detail_<ts>.tgz`（两个文件）
- 镜像 tag：`ops-ai:pre-secdaily-detail-<ts>`（= 改动前 `ops-ai:private`）
- 回滚：`sudo docker tag ops-ai:pre-secdaily-detail-<ts> ops-ai:private && sudo docker compose ... up -d`

## 后续（已定 / 待定）

1. **不做**「按日期重建历史日报」的常驻工具（用户 2026-10-08 决定：不需要重建历史数据，
   后续日报按新逻辑自动带明细）。本轮重建只作为一次性验证手段，脚本未保留为常驻能力。
2. 待定：明细列是否需要把 `raw_md` 原文也附上（现在只给结构化结果，原文仍在库里/报告 JSON 里）。
