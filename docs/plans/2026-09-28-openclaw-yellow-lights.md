# openclaw 双黄灯体检与处置（2026-09-28）

## 背景
NAS 侧 openclaw 自检报两盏黄灯（称不影响功能）：
1. 今日 memory pressure 告警 1015 条（最新 rss 1.68 GiB / 阈值 1.5 GiB = 111.7%）；
2. 本会话上下文 130k/128k（102%），已压缩 3 次。

## 结论
### 黄灯①：阈值硬编码，非真实内存压力（无需处置）
- 告警来自网关日志子系统 `gateway/diagnostics/memory`，落盘 `/tmp/openclaw/openclaw-YYYY-MM-DD.log`，保留 2 天：
  09-27 286 条 + 09-28 190 条 = 476 条（机器人报的 1015 条是它自己的更长统计窗口）。
- 单条样本形如 `memory pressure: level=warning reason=rss_threshold rss=1.78 GiB heap=435.6 MiB threshold=1.5 GiB thresholdRatio=118.7%`。
- 阈值来源：openclaw 内部默认 `1536 * MB`。**openclaw.json 的 2.4 MB 配置 schema（`openclaw config schema`）中不存在任何 memoryPressure / 阈值相关键** → 不能通过配置调整。
- 宿主实测：总内存 9867 MiB，free 5.6 GiB，swap 4095 MiB 使用 0，dmesg 无 OOM → **没有真实内存压力**，仅阈值偏低导致的噪声。

### 黄灯②：真实问题，已处置
- 主房间会话 `agent:main:matrix:channel:!LZmupTKKHXJwRvomBE:hubtel.xyz`：`139k/200k (70%)`，而机器人自检用的是有效预算 128k → 102%。
- 另见会话 `!LXnIFCTfJIqeErqyaf` 115k（58%）、`agent:main:main` 59.5k。

## 已执行
| 项 | 动作 | 结果 |
|---|---|---|
| B 会话轮换 | `openclaw sessions archive --agent main <key>` → `openclaw sessions delete --yes --agent main <key>` | live 会话已删除；两份 transcript 归档为 `.jsonl.deleted.<ts>.zst`（仍可被 memory search 检索）；会话列表 8 个、139k 条目消失，房间下条消息即新建会话 |
| C 网关重启 | **未执行**（通道受限，见下） | 网关 PID 509278 未变、RSS 1.77 GiB、`gateway health` OK、Matrix healthy |

## 网关重启的正确通道（本轮实测）
| 通道 | 结果 |
|---|---|
| `openclaw gateway restart` | ❌ 只管理 launchd/systemd/schtasks；本机 systemd disabled → 报 `Foreground Gateway owner pid 509278 no longer listens on port 14781`（实测无副作用，PID 未变） |
| 应用监控 socket `/vol1/@appcenter/trim.openclaw/trim.openclaw.sock`（**本地免 token**） | `GET /app/trim-openclaw/api/status\|health\|process-governor` → 200 JSON；`POST .../api/gateway/restart` → 404（该路由不在 app 服务内） |
| `POST http://127.0.0.1:5666/app/trim-openclaw/api/gateway/restart`（fnOS 应用中心代理） | **需要 fnOS 会话 token**（无 token → `invalid token`）；`info.log` 显示该接口历史真实调用过 2 次 |
| app center socket `/var/run/com.trim.app.center{,.web}.sock` | 404 page not found |
| 网关自身 HTTP 14781 | `/app/trim-openclaw/api/gateway/*` → 404 |

→ 结论：重启只能由 **fnOS 应用中心 openclaw 应用页「重启」**（或 openclaw 应用设置页的「重启网关」按钮，走浏览器 token）触发。网关进程树：`openclaw-gateway(509278) ← node openclaw gateway run(509266) ← bun server/index.js(3925) ← trim_app_center(1511)`。

## 建议
1. 黄灯①：忽略即可；若要根治，需上游把阈值做成配置项，或让机器人自检只在 `level=critical`/增长趋势明显时才报，避免每日刷屏。
2. 黄灯②：已轮换；另一个房间 `!LXnIFCTfJIqeErqyaf`（115k/58%）接近预算，必要时同样 `sessions delete --yes` 轮换。
3. 重启网关属可选动作（内存非真实压力，重启只换来约 1–2 天告警静默）；需要时在 fnOS 应用中心点一次「重启」。

## 回滚
- 会话轮换不可逆，但 transcript 归档保留在 `/vol1/@apphome/trim.openclaw/data/home/.openclaw/agents/main/sessions/*.jsonl.deleted.*.zst`；如需清除该会话的长期记忆索引：`openclaw memory forget --agent main --session '<key>'`（本轮**未**执行）。
- 本轮未改任何 openclaw 配置文件、未改 OPS 代码/数据库。
