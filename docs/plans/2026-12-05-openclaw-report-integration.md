# 巡检报告接入 openclaw 定时任务（替代 Telegram 推送）

- 变更时间：2026-12-05
- 目标：**巡检报告不再推送 Telegram**，由 NAS 上的 openclaw 定时任务按 F1 流程主动拉取。

---

## 一、结论：openclaw 走 OPS 工具即可，不依赖服务器落盘文件

OPS 提供的 `ops.inspection.run_security_daily` 在采集时会 **SSH 到目标机现场执行生成脚本**（`app/services/security_daily.py` 的 `GENERATE_REPORT_CMD`），
不读取 `/var/log/security-daily/` 下的文件。所以：

| 路径 | 是否可用 | 说明 |
|---|---|---|
| openclaw → OPS `ops.inspection.run_security_daily` | ✅ 推荐 | 现场生成 + 落库 + 归档报告中心，一条链路完整 |
| openclaw → 直接 SSH 读 `/var/log/security-daily/report-*.md` | ✅ 可行 | 需要 openclaw 有该机 SSH 权限 |
| openclaw → OPS HTTP `/api/inspection/security_daily/reports` | ✅ 可行 | 读已归档的历史 |

---

## 二、openclaw 侧的调用方式

按 `fnos-migration/agent-rules.md` 的 **F1 `security-daily-report` 流程**：

```
1. 调用 ops.inspection.run_security_daily
     - confirm_text: "CONFIRM ops.inspection.run_security_daily"
     - report_date: 缺省=今天
     - persist_risks: true
2. wait_job 等待任务完成（该工具 force_taskize=true，会返回 job id）
3. 取结果里的 results[] / summary / archive
4. 如要发附件：先把内容落到 /tmp/openclaw/（R1 规则，host-local 闸门只信任该目录）
5. 发送 → 清理（R2 不做长期保留）
```

### 返回字段

```json
{
  "ok": true,
  "report_date": "2026-12-05",
  "server_count": 79,
  "ok_count": 78,
  "failed_count": 1,
  "high_count": 0,
  "medium_count": 0,
  "login_failures_total": 0,
  "banned_ips_total": 0,
  "summary": {...},
  "results": [ {"server": "...", "ok": true, "max_risk": "LOW", "reasons": [...]} ],
  "archive": {"report_id": "...", "path": "..."}
}
```

---

## 三、服务器端（47.237.183.87）已做的配合改动

### 3.1 每日 cron 改为只落文件

```
/etc/cron.d/security-monitor
0 0 * * * root /usr/local/bin/security-daily-summary.sh >/dev/null 2>&1
```

不推送 Telegram（`DAILY_REPORT_PUSH` 默认 0）。报告写到 `/var/log/security-daily/report-YYYY-MM-DD.md`（644）。

### 3.2 三种取报告方式

| 方式 | 命令 | 输出 |
|---|---|---|
| 落盘文件 | `cat /var/log/security-daily/report-$(date +%F).md` | 8 节增强版 |
| 直接打印 | `security-daily-summary.sh --stdout` | 8 节增强版（重新采集） |
| 临时推送 | `DAILY_REPORT_PUSH=1 security-daily-summary.sh` | 原版 5 节 → Telegram |

### 3.3 报告内容（8 节增强版）

```
1. 昨日登录记录（USER_START，含密钥登录，已排除 cron，相同来源聚合）
2. 昨日登录失败次数
3. 昨日账户变更
4. fail2ban 封禁状态
5. 系统负载与资源（含阈值判定）
6. 异常进程与 CPU 占用（含挖矿进程名检测）
7. 新增可执行文件 与 SSH 密钥指纹（基线比对）
8. systemd unit / cron 变更（基线比对）
```

---

## 四、本轮修复的 OPS 侧 bug

### 4.1 `GENERATE_REPORT_CMD` 语法错误（致命）

原代码最后一行：

```python
echo "  行数: $(wc -l < /root/.ssh/authorized_keys 2>/dev/null || echo 0)"""
```

行尾把 `"""` 当成了字符串内容，实际的 shell 命令缺少闭合引号 → 远端 `bash` 报：

```
unexpected EOF while looking for matching `"'
```

**整条采集命令语法错误，OPS 采集必然失败。** 已修为该行结尾 `)"` + 换行 + `"""`，`bash -n` 通过。

### 4.2 登录行聚合（避免刷屏）

原来 25 次同源登录会刷 25 行，改为 awk 聚合：

```
  129.226.161.248 -> root (ssh)  (共 25 次)
```

---

## 五、验证结果

直接调用 `read_daily_markdown()`（即 OPS 采集走的同一条路径）实测：

```
ok = True
capable = True
md_len = 1097
sections = 8
```

输出首节：

```
--- 成功登录 (USER_START, 已排除 cron; 相同来源已聚合) ---
  129.226.161.248 -> root (ssh)  (共 25 次)
```

---

## 六、要让 openclaw 生效还需要做的

1. **重启 OPS 后端** —— `app/services/security_daily.py` 与 `main.py` 的改动需要重启才加载。
2. **确认 openclaw 的定时任务配置**里调用的是 `ops.inspection.run_security_daily`（而不是旧的 HTTP 路径）。
3. 如果 openclaw 直接读文件，需给它到 47.237.183.87 的 SSH 权限，或让 OPS 暴露报告下载接口。

---

## 七、回滚

```bash
# 服务器端
cp /root/incident-20261201/security-daily-summary.sh.bak-* /usr/local/bin/security-daily-summary.sh

# OPS 平台
git -C D:/code/ops-ai checkout app/services/security_daily.py main.py
```
