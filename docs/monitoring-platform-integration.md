# 资源监控平台接入（ServerStatus-Rust，只读补充信号）

## 背景

用户提出服务器已有资源监控平台，希望 OPS 不再自行做资源类 SSH 巡检、改为从平台取数。
平台为 ServerStatus-Rust，入口 `https://<host>/`，数据接口只有一个：

- `GET /json/stats.json`（HTTP Basic Auth）→ `{updated: unix_ts, servers: [...]}`
- 没有其它 API、没有历史序列、没有告警/操作接口；`/api/v1/*` 均 404。
- 前端 bundle 只调用 `json/stats.json`，为平台唯一数据源。

## 平台字段与单位（按上游 ServerStatus-Rust 源码核对）

| 字段 | 含义 | 单位 |
|---|---|---|
| `memory_total/used` | psutil virtual_memory total/used | MiB |
| `swap_total/used` | psutil swap_memory total/used | MiB |
| `hdd_total/used` | 所有有效本地文件系统（ext4/xfs/btrfs… 去重 device）合计，不含 overlay/tmpfs | GiB |
| `cpu` | psutil.cpu_percent(interval) 单次采样 | % |
| `load_1/5/15` | os.getloadavg | — |
| `network_rx/tx` | 当前收发速率 | bytes/s（`si=false` 时 KiB 口径换算前的原始值） |
| `network_in/out` | 累计流量 | bytes |
| `latest_ts` / 顶层 `updated` | 采集/快照时间 | unix 秒 |
| `online4/online6` | 连通性 | bool |

注意：平台 `servers[].name` 是哈希，无法由 OPS 名称/主机名推导；**匹配只使用显式 alias 映射**。

## 与 OPS 巡检的口径差异（为什么不能直接替换 SSH 巡检）

| OPS 巡检 | 平台 | 结论 |
|---|---|---|
| MEMORY：优先 /proc/meminfo MemAvailable 计算，阈值默认 95 HIGH / 85 MEDIUM，swap 80/50 | psutil used/total 百分比 | 百分比口径不同，只能作补充信号 |
| DISK：逐挂载点 + inode + 系统分区偏移 + NFS stale 规则；阈值 90/75 | 全本地挂载点汇总，无 inode / 无逐挂载点明细 | **不可替代** DISK 巡检 |
| PROCESS_PORT：cpu_sample_count 连续采样 + 进程/端口明细 | 单次 cpu + process_count/tcp_count/udp_count | 不可替代 |
| SERVICE_STATUS / BACKUP / 账号安全等 | 无 | 仍需 OPS 自行巡检 |

因此本接入**只读展示与评估**：

- 不写 `InspectionRun` / `InspectionIssue`
- 不修改 `inspection_tier_schedules`（daily-vitals 等保持原样）
- 不做定时拉取 / 持久化 / 告警，不新增 MCP 工具
- 评估阈值直接复用 OPS 现有 `InspectionItemConfig`（MEMORY/DISK）里的配置（`monitoring_platform.thresholds_for(db)`）

## 新增代码

- `app/services/monitoring_platform.py`
  - `get_config()`：读 `MONITORING_PLATFORM_URL / USERNAME / PASSWORD / TIMEOUT_SECONDS / STALE_SECONDS`
  - `fetch_snapshot()`：httpx GET + Basic Auth，归一化为带单位字段 + `memory_pct/swap_pct/disk_pct`；错误信息不含凭据
  - `normalize_server()`、`evaluate_server()`、`thresholds_for(db)`、`overview(db)`、`servers_report(db)`、`set_server_mapping(db, name, alias, username)`
  - `COVERAGE`：机器可读的覆盖范围/差异声明（`equivalent_replacements: []`）
- `app/api/monitoring_platform.py`（router prefix `/api/v2/monitoring`，已在 `main.py` 注册）
  - `GET /api/v2/monitoring/overview`（`require_auth`）：配置状态、平台快照新鲜度、映射覆盖率、阈值、覆盖范围、评估等级汇总；平台未配置或不可达时仍 200，错误在 `data.error`
  - `GET /api/v2/monitoring/servers`（`require_auth`）：逐台 OPS 服务器 → 显式映射的 alias、平台归一指标、评估信号；平台不可达返回 503
  - `PUT /api/v2/monitoring/servers/{name}/mapping`（`require_admin`，body `{"alias": "alias" | null}`）：写入 `servers.metadata_json.monitor_alias`，校验别名存在于当前快照且未映射到另一台服务器（400/404/409），写 `monitoring.mapping.update` 审计；`null` 清除映射
- `.env.example` 增加可选监控配置项（注释形式，不含真实值）
- `tests/test_monitoring_platform.py`：归一化/阈值/映射/API 测试

## 启用

1. 在 `.env` 填 `MONITORING_PLATFORM_URL=https://ssr.attahub.com`、`MONITORING_PLATFORM_USERNAME`、`MONITORING_PLATFORM_PASSWORD`（凭据不入库、不提交）。
2. 重启 OPS 读取 env。
3. 管理员通过 `PUT /api/v2/monitoring/servers/{name}/mapping` 为服务器显式设置 alias。
4. `GET /api/v2/monitoring/overview` 查看 `ops.mapped_count / resolved_count / missing_alias_count` 与 `evaluation_summary`。

## 后续可选（本次未做，需另行确认）

- 定时拉取 + 告警/风险台账去重
- 在巡检中心 UI 展示平台信号
- 经用户确认映射后，对可替代项（如仅内存）调整 daily-vitals；DISK/PROCESS_PORT 仍需 SSH 巡检
- 若平台未来提供历史序列接口，可做趋势/持续告警
