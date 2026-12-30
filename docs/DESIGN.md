# TokenMonitor 设计文档

> 本文描述当前仓库的总体架构、数据模型与关键设计决策，供维护与二次开发参考。
> 使用说明见 [使用手册](USAGE.md)，项目介绍见 [README](../README.md)。

## 1. 项目定位

TokenMonitor 是一个**本地运行的多提供商 Token 额度监控面板**：

- 从各 Provider 官方 API、官方 CLI 或本机客户端数据读取额度/用量/余额；
- 在浏览器中单屏展示，支持阈值告警、通知、报表与历史趋势；
- 设计初衷是放在副屏常年固定显示，因此**强制一屏、无滚动、无遮挡**是硬约束。

明确不做的事：

- 不做模型请求代理或聚合网关；TokenMonitor 只观察，不转发推理请求。
- 不做官方账单核算；余额差值、折算消耗等估算值会在界面明确标注。
- 不内置账号体系或公网鉴权；默认只服务本机单用户。

## 2. 总体架构

```text
sources/*.py      适配器层：每个 Provider 一个适配器，输出统一 Result
      ↓
tm/scheduler.py   调度与状态：串行轮询、状态缓存、健康度、活动归因
tm/store.py       SQLite：快照 / 心跳 / 活动 / 按日报表 / 余额日表 / 耗尽记录
tm/alerts.py      告警引擎：判定、持久化去重、异步推送
tm/web.py         HTTP 路由、静态资源、配置读写/导入导出
tm/report.py      报表聚合与 CSV 导出
tm/quota_feed.py  配额快照导出（可选，供 LiteLLM 网关消费）
server.py         入口：命令行、进程启动、装配各层
web/              前端：原生 HTML/CSS/JS 单页应用，无框架、无外部 CDN
```

分层原则：**适配器只负责取数并归一化；调度层只负责调度、状态与判定；前端只负责展示**。新增一个 Provider 通常只需新增适配器、在 `tm/config.py` 的 `SOURCE_DEFS` 与 `tm/registry.py` 注册，并补测试与文档。

## 3. 统一数据模型（Result）

适配器统一返回 `sources.Result`：

| 字段 | 说明 |
|---|---|
| `ok` / `status` / `error` | 采集是否成功、状态语义与可读错误 |
| `fetchedAt` / `latencyMs` | 拉取时间与耗时 |
| `windows[]` | 额度窗口：`key` / `label` / `used` / `limit` / `unit` / `percent` / `remaining` / `resetAt` / `subscribeAt` 等 |
| `balances[]` | 余额：`label` / `amount` / `currency` / `detail[]` / 可选 `dailySpend` |
| `usages[]` | 模型级用量（token、请求数、时间等） |
| `bills[]` | 官方账单（与余额、用量分域） |
| `quality` | 数据质量/置信度/依据 |
| `extras` | 套餐名、档位、活动归因、展示决策、原始诊断信息等 |

状态语义约定：

- `ok`：采集成功；
- `stale` / `partial` / `rate_limited`：部分可用或数据陈旧；
- `blocked`：缺少前置条件或本地数据不可用；
- `unconfigured`：缺少用户可修复的凭据/配置（不计入失败退避）；
- `unsubscribed`：官方明确返回账号未开通/未订阅（终端账号状态，不计入失败退避）；
- `error`：接口/网络/结构解析等采集故障。

账号状态与采集故障必须区分：账号状态卡不展示 24h 成功率，也不反复报红重试。

## 4. 调度与状态构建

- **串行轮询**：调度器按实例依次执行，实例间保留最小间隔，避免同时打多个上游。
- **刷新档位**：按卡片计算实际间隔——10 分钟内有真实调用 → 2 分钟；桌面主卡 → 5 分钟；聚合卡/其余 → 10 分钟。失败退避上限 10 分钟，并保留稳定相位与抖动。
- **状态缓存**：`/api/status` 结果带代次（generation）缓存；配置变更、轮询落库等会触发失效；构建过程用独立锁串行化，避免并发重复构建与旧构建回写。
- **健康度单一判定**：`health_of()` 统一产出 正常/额度紧张/接近上限/部分可用/获取失败/待配置，卡片状态点、顶部摘要与告警统计共用同一结果。
- **燃速与预计用尽**：基于近几小时快照序列计算窗口消耗速率与预计耗尽时间；快照不足时不显示。
- **活动归因**：不同来源按实际链路读取本机客户端日志/网关 SpendLogs/Key 配置，并取最新时间；没有显式记录的来源才用额度变化事件兜底。探测/测速/自检类事件不计为真实调用。
- **多 Key / 多实例隔离**：除 SCNet 两张卡按设计合并外，其余来源每个实例独立成卡；网关活动归因按部署标签/Key 环境变量精确切分，缺标签时 fail-closed。

## 5. 存储与保留期

SQLite 数据库位于 `data/monitor.db`（WAL 模式），`tm/store.py` 集中管理表结构与清理：

| 表 | 保留期 | 用途 |
|---|---|---|
| `snapshots` | 7 天 | 近几小时燃速与活动检测（入库前瘦身，不存 raw/rawText） |
| `heartbeats` | 7 天 | 24h 成功率/平均延迟聚合 |
| `activity` | 30 天 | 活动流事件 |
| `report_daily` | 30 天 | 按日用量/账单聚合 |
| `balance_daily` | 30 天 | 余额日表与消耗估算 |
| `exhaustions` | 按实例保留最新 | OpenCode 免费池确认耗尽记录 |

所有历史数据最长保留 30 天。`config.json` 保存实例配置、告警设置与凭据；它和 `data/` 均在 `.gitignore` 中。

## 6. 前端

- 原生 JS 单页应用（`web/app.js`），无框架、无构建步骤；`web/boot.js` 做 Safari 12 特性检测，必要时加载 esbuild 转译的 `web/app.legacy.js`。
- 只维护两套版式：桌面（最多 8 张卡：7 主卡 + 1 聚合卡）与 iPad mini 2 横屏（一屏 4 张：3 主卡 + 1 聚合卡，含 679 降档）。
- 三个主题：深色、浅色、墨水屏；墨水屏只是配色档，数据轮询照常运行，另有周期整页刷新清残影。
- 前端每 60 秒轮询 `/api/status`；倒计时基于服务端时间戳每秒本地递减；切回前台时立即补拉。
- 页面加载版本与服务端 `status.version` 不一致时会自动刷新，避免长期打开的标签页停在旧脚本。
- 静态资源版本由 `scripts/assets.py` 根据内容 hash 写入 `web/index.html`，并同步重建 legacy 包。

## 7. 安全与隐私

- 默认只监听 `127.0.0.1`，无内置鉴权；局域网/公网暴露需自行加访问控制。
- `/api/config` 返回掩码；配置导出默认脱敏，明文导出需显式确认头；`POST /api/quota` 已下线（405）。
- 需要浏览器登录态的控制台数据优先一次采集 Cookie 后用 HTTPS 直连；Cookie 仅以 DPAPI 密文保存在本机，不进入状态接口与日志。
- 读取外部客户端数据（cc-switch / opencode / Kimi Code / ZCode / LiteLLM SpendLogs）均为只读。
- MiniMax 本机 OAuth 签名使用第三方客户端内置公开签名盐，可通过环境变量 `MINIMAX_SIGN_SECRET` 覆盖，不是用户凭据。
- 多 Key 来源的配置导出会带 `keyEnv`，消费方按部署 `key_env` 精确匹配；缺少标签时不回退全量归因。

## 8. 扩展点

新增来源时建议按以下顺序：

1. 在 `sources/` 新增适配器并返回 `Result`；
2. 在 `tm/registry.py` 注册适配器，在 `tm/config.py` 的 `SOURCE_DEFS` 定义字段、选项与帮助；
3. 如涉及多 Key/网关归因，在 `tm/key_env.py` 与 `tm/quota_feed.py` 补映射；
4. 在 `tests/` 补适配器、配置迁移、状态视图与边界测试（mock 外部数据源）；
5. 更新 `README.md` 与 `docs/USAGE.md`，必要时补脱敏截图。
