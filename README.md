# TokenMonitor

> 把分散在各个 AI 订阅、API 账户和本地客户端里的额度与用量，收进一块永远不滚动的屏幕里。

[![License: MIT-NC](https://img.shields.io/badge/License-MIT--NC-orange.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Runtime Dependencies](https://img.shields.io/badge/runtime%20dependencies-0-brightgreen)](pyproject.toml)
[![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey)](#快速开始)

TokenMonitor 是一个**纯 Python 标准库、零运行时依赖**的本地 AI 额度监控面板。它把多个 Provider 的 **Token 消耗 / 套餐额度 / 剩余余额 / 重置时间 / 按量账单 / 调用活跃度** 聚合到一块自适应一屏的 Web 仪表盘里，适合常驻副屏、平板 kiosk 或本机浏览器标签页。

所有数据都直接来自官方 API、官方 CLI 或本机客户端数据；TokenMonitor 本身不代理模型请求，也不要求你把 Key 交给第三方服务。

![TokenMonitor 深色主题仪表盘（演示数据）](screenshots/dashboard-dark-1600x900.png)

## 目录

- [核心亮点](#核心亮点)
- [界面预览](#界面预览)
- [支持的来源](#支持的来源)
- [快速开始](#快速开始)
- [配置说明](#配置说明)
- [主要功能与使用说明](#主要功能与使用说明)
- [JSON API](#json-api)
- [可选集成：配额快照导出](#可选集成配额快照导出)
- [安全与隐私](#安全与隐私)
- [常见问题](#常见问题)
- [项目结构](#项目结构)
- [开发与测试](#开发与测试)
- [贡献与许可](#贡献与许可)
- [免责声明](#免责声明)

## 核心亮点

- **一屏总览，永不滚动**：桌面端最多 8 张卡（7 张主卡 + 1 张「其它来源」聚合卡），iPad mini 2 横屏一屏 4 张卡；卡片网格按视口和卡片数自适应，硬约束是**无滚动、无遮挡**。
- **多来源统一模型**：15 种来源适配器覆盖 Kimi Coding Plan、火山方舟 Agent Plan、火山 API 按量、DeepSeek、智谱 GLM Coding Plan、ZCode 免费额度、千问 AI 平台 Token Plan、OpenCode Go / 免费池、OpenKodo Go、NVIDIA NIM、MiniMax Code / 开放平台、SCNet Token Plan / API 等。
- **多实例、多 Key 隔离**：同一 Provider 可添加多个实例；除 SCNet 两张卡按账号合并显示外，其余来源按实例/Key 各自成卡，不会把互不共享的百分比分母相加。
- **不只显示百分比**：同时跟踪额度窗口、余额、重置倒计时、近期消耗速率、预计用尽时间、24h 成功率、平均延迟、按模型用量、官方按量账单与历史趋势。
- **动态排序 + 手动排序**：近期有真实调用的来源自动靠前；也可以切到手动模式拖拽排序并持久化。
- **分级预警**：窗口用量达到警告/接近上限阈值、余额低于阈值时触发浏览器桌面通知、Bark 或通用 Webhook；额度恢复后告警自动消失。
- **三套主题与副屏模式**：深色、浅色、墨水屏（E-ink）；`?kiosk=1` 纯数据展示，适配 iPad 常驻；支持 PWA 添加到主屏。
- **报表与活动流**：按日用量/余额聚合报表、CSV 导出、消耗活动流、逐实例诊断原始响应。
- **本地优先与 SQLite 持久化**：配置和密钥保存在本机 `config.json`，历史数据保存在 `data/monitor.db`；所有保留期最长 30 天。
- **零运行时依赖**：服务端与前端均无第三方运行时依赖，不需要 Node、数据库服务或外部 CDN。

## 界面预览

> 以下截图使用**合成的演示数据**生成，不包含任何真实账户、余额或密钥。

| 深色主题 · 桌面端 | 浅色主题 · 桌面端 |
|---|---|
| ![深色主题](screenshots/dashboard-dark-1600x900.png) | ![浅色主题](screenshots/dashboard-light-1600x900.png) |

| 墨水屏 · iPad kiosk（1024×748 版式） |
|---|
| ![墨水屏 kiosk](screenshots/dashboard-eink-kiosk-1024x748.png) |

## 支持的来源

| 来源 | 类型 | 监控内容 | 凭据 / 数据入口 |
|---|---|---|---|
| Kimi Coding Plan | Plan | 5 小时 / 7 天 / 月度共享额度；Coding API、网页授权、Kimi Code CLI 本地服务多级取值；「上次调用」合并会话日志、直连配置与网关 | Coding API Key、可选网页授权 token、CLI 本地服务 |
| 火山方舟 Agent Plan | Plan | 5 小时 / 周 / 月 AFP 窗口、套餐周期；按模型 token 日报；「上次调用」按网关/直连归因 | 火山 IAM AccessKey + SecretKey（可选团队座席 ID） |
| 火山 API 按量账户 | API | 现金 + quota 余额、按量账单近 24h 实付、当日按模型用量；quota 控制台余额直连 | 火山 IAM AK/SK；quota 可选浏览器 Cookie 直连 |
| DeepSeek API | API | 钱包余额（区分赠送/充值）、余额差值日消耗估算；「上次调用」按客户端配置与网关归因 | DeepSeek API Key |
| 智谱 GLM Coding Plan | Plan | 5 小时 / 7 天窗口、MCP 调用与积分用量；工作日忙/闲时提示与切换倒计时 | bigmodel API Key |
| ZCode 免费额度 | Plan | Start/限时活动额度：发放、已用/剩余、有效期、上期用量与派发预计；官方 `billing/balance` 优先，失败回退本机日志 | 本机运行并登录 ZCode 桌面客户端 |
| 千问 AI 平台 Token Plan | Plan | 平台月度用量百分比与重置时间；可选阿里云 AK/SK 查询阿里云名下订阅；「上次调用」按平台 Key/客户端日志归因 | 千问平台浏览器登录态（Cookie 直连）；可选套餐 Key / 阿里云 AK/SK |
| OpenCode Go Free（免费池观察） | Plan | 本地观察当日 token、参考分母比例、近 N 日柱图、按模型分布、手动探测；额度日按本地 08:34 划分 | opencode / cc-switch 本地数据库（只读）；无上游 Key |
| OpenCode Go（付费订阅） | Plan | 5 小时 / 7 天 / 月度官方用量窗口；支持两把独立 Key 各自成卡 | Go API Key（`OPENCODE_GO_API_KEY` / `_2`） |
| OpenKodo Go 1 / Go 2 | Plan | 官方 `/api/plugin/usage` 的 5 小时 / 7 天 / 月度份额用量；两把独立账户 Key 各自成卡；月度重置按 `period_end` 月度周年推导，年度到期续费日单独展示 | OpenKodo API Key 或环境变量 `OPENKODO_API_KEY` / `OPENKODO_API_KEY_2` |
| NVIDIA NIM | API | 官方 `/v1/models` 模型目录与鉴权可达性；可选手动/每小时推理测速（首包、速率） | NVIDIA NIM API Key；可选 LiteLLM SpendLogs 归因 |
| MiniMax Code | Plan | 5 小时 / 7 天窗口、M 计划积分与档位；订阅 Key 官方接口优先，本机 OAuth 登录态兜底并自动续期 | 订阅 Key；或本机 MiniMax Code 登录态 |
| MiniMax 开放平台 | API | 按量账户钱包余额（国内站/国际站） | 开放平台 API Key（按量计费 Key，非订阅 Key） |
| SCNet Token Plan | Plan | 套餐 Credits 用量、多套餐包合并口径、重置时间；控制台 Cookie 直连 | 浏览器登录 SCNet 控制台（账号 B） |
| SCNet API | API | 免费额度 / 按量资源包逐包总量、剩余、到期；按模型拆分窗口；`accountId` 查询 | 浏览器登录 SCNet 控制台 + 团队 `accountId` |

> 第三方接口可能随官方调整而变化。TokenMonitor 对关键接口做了多字段兜底与降级提示；诊断页可查看每个来源最近一次原始响应。

## 快速开始

### 环境要求

- **Python 3.10+**（开发与测试使用 Python 3.12；运行时仅用标准库，无需 `pip install`）
- Windows 推荐直接使用 `start.bat`；macOS / Linux 使用 `python3 server.py`
- 可选：`ruff`（静态检查）、`npx` / `esbuild`（仅重建 Safari 12 legacy 前端时需要）
- 可选：Chrome/Edge + Kimi WebBridge 扩展（仅火山 quota、千问平台 Token Plan、SCNet 控制台等**需要浏览器登录态**的来源使用）

### 启动

**Windows：**

```bat
start.bat
```

脚本会在后台启动服务（日志写入 `data/server.stdout.log` / `data/server.stderr.log`），然后自动打开 `http://127.0.0.1:8788`。

**macOS / Linux / 手动启动：**

```bash
python3 server.py
# 然后访问 http://127.0.0.1:8788
```

首次启动会自动生成 `config.json`，并进入配置向导；也可以跳过向导，随时在页面右上角「设置」里添加/修改来源。修改 `server.py` / `tm/` / `sources/` 后需要重启服务；只改 `web/` 时刷新页面即可（资源版本 hash 会自动触发过期页面重载）。

### 验证与命令行工具

```bash
# 逐个来源测试连通性，打印结果与原始响应摘要
python server.py --test all
python server.py --test kimi-main

# 对支持真实推理探测的来源执行一次探测
python server.py --probe opencode-main
python server.py --probe nvidia-main

# 运行测试与静态检查
python -m unittest discover -s tests
ruff check .

# 更新前端内容 hash 并按需重建 Safari 12 legacy 包
python scripts/assets.py
python scripts/assets.py --check
```

## 配置说明

`config.json` 位于项目根目录，首次运行自动生成，**已在 `.gitignore` 中排除**。它包含所有实例配置和凭据，请勿提交到仓库或分享给他人。

最小结构示例（所有值均为占位符）：

```json
{
  "config_version": 10,
  "bind": "127.0.0.1",
  "port": 8788,
  "theme": "dark",
  "ordering": "activity",
  "manual_order": [],
  "eink_reload_minutes": 10,
  "alerts": {
    "enabled": true,
    "warn_pct": 80,
    "crit_pct": 95,
    "balance_below": 10,
    "bark_url": "",
    "webhook_url": ""
  },
  "instances": [
    {
      "id": "deepseek-main",
      "type": "deepseek",
      "name": "DeepSeek API",
      "group": "api",
      "enabled": true,
      "interval": 300,
      "credentials": { "api_key": "<YOUR_DEEPSEEK_API_KEY>" },
      "options": {}
    },
    {
      "id": "openkodo-plan",
      "type": "openkodo_plan",
      "name": "OpenKodo Go 1",
      "group": "plan",
      "enabled": true,
      "interval": 300,
      "credentials": { "api_key": "<YOUR_OPENKODO_API_KEY>" },
      "options": { "api_key_env": "OPENKODO_API_KEY" }
    }
  ],
  "quota_scrape": { "enabled": true },
  "qianwen_scrape": { "enabled": true },
  "scnet_scrape": { "enabled": true },
  "bridge_supervisor": { "enabled": true },
  "quota_feed": { "enabled": true, "interval_s": 60 }
}
```

关键字段：

| 字段 | 说明 |
|---|---|
| `bind` / `port` | 监听地址与端口，默认 `127.0.0.1:8788`。服务**没有鉴权**，改为 `0.0.0.0` 仅建议在可信局域网使用 |
| `theme` | 服务端默认主题：`dark` / `light` / `eink`；浏览器本机的「标准 / 墨水屏」开关优先写 `localStorage`，不会改服务端设置 |
| `ordering` | `activity`（近期调用优先）或 `manual`（按 `manual_order` 拖拽排序） |
| `alerts` | 告警总开关、警告/接近上限百分比、余额告警下限、Bark URL、Webhook URL；`balance_below: 0` 表示关闭余额告警 |
| `instances[]` | 实例列表：`id`、`type`、`name`、`group`（`plan`/`api`）、`enabled`、`interval`、`credentials`、`options` |
| `quota_scrape` / `qianwen_scrape` / `scnet_scrape` | 控制台登录态采集线程开关（默认开启） |
| `bridge_supervisor` | WebBridge daemon 看护线程开关 |
| `quota_feed` | 配额快照导出：`enabled`、`interval_s`（默认 60）、`path`（可选） |

补充：

- 实例的 `type` 决定适配器与设置页字段；新增实例时优先使用设置页的「新增来源」，避免手写错字段。
- `interval` 是历史配置字段；当前实际刷新节奏由卡片档位决定：**10 分钟内有真实调用 → 2 分钟；桌面主卡 → 5 分钟；聚合卡/其余 → 10 分钟**（失败退避上限 10 分钟）。
- 部分来源支持环境变量提供 Key（如 OpenKodo 的 `OPENKODO_API_KEY` / `OPENKODO_API_KEY_2`）；设置页填写的凭据优先。
- 设置页支持配置导出/导入：默认导出脱敏版本；导出明文需要显式确认并携带 `X-TokenMonitor-Confirm: 1`，导入前会自动备份为 `config.json.bak`。
- 迁移/备份：复制 `config.json` 与 `data/monitor.db` 到新机器同路径即可；也可使用设置页导出/导入。

## 主要功能与使用说明

更完整的页面说明、各来源配置步骤和排障手册见 **[docs/USAGE.md](docs/USAGE.md)**。

### 仪表盘

- **圆环 + 条形**：圆环展示最短周期窗口；下方条形按周期从短到长排列，显示标签、进度条、百分比和重置倒计时；鼠标悬停可看完整说明。
- **卡片状态**：`Plan` / `API` 标签、套餐到期日、近期活跃点、刷新状态、上次调用时间、24h 成功率与平均延迟（有采集心跳时）。
- **聚合卡**：桌面端超过 8 张卡时，第 8 张起收进「其它来源」聚合卡；点击来源名称可与最后一张主卡互换。
- **健康度单一判定**：正常 / 额度紧张 / 接近上限 / 部分可用 / 获取失败 / 待配置，由服务端统一计算，卡片状态点、顶部摘要和告警统计共用同一结果。
- **通知栏**：多条告警在固定一行内轮换，额度恢复后自动移除。

### 报表 / 活动流 / 诊断 / 设置

- **报表**：按日聚合各实例用量、余额变化与官方账单，可切换 7/14/30/90 天并导出 CSV。
- **活动流**：展示额度变化、余额消耗、重置、告警等事件时间线。
- **诊断**：查看每个实例最近一次原始响应、解析结果与显示环境，用于排查接口异常。
- **设置**：实例管理、凭据、告警阈值与通知渠道、主题、排序、导入/导出配置；修改设置后状态缓存会立即失效。

### 主题与副屏

- 三个主题：深色、浅色、墨水屏（白底黑字高对比，按周期整页刷新清残影）。
- 仪表盘界面每 60 秒同步一次数据；浏览器切回前台时会立即补拉一次（适配 iOS 后台冻结定时器）。
- 平板/副屏访问：将 `bind` 改为 `0.0.0.0` 并重启，然后打开 `http://<your-host-ip>:8788/?kiosk=1`；墨水屏加 `&theme=eink`。
- 支持 PWA 添加到主屏；iPad mini 2 横屏为 4 卡版式，带 Safari 工具栏的矮视口会自动降档。
- 旧版 Safari（iOS 12）通过 `web/boot.js` 特性检测加载 `web/app.legacy.js` 转译包。

### 可选集成：LiteLLM 网关配额导出

如果本机同时运行 LiteLLM Gateway 及其配额封禁/调度逻辑，TokenMonitor 可以把探测到的额度窗口导出为只读快照：

- 导出文件：`data/quota_feed.json`（原子写入）
- 刷新周期：默认 60 秒（`config.json` 的 `quota_feed.interval_s`）
- HTTP 预览：`GET /api/quota-feed`（只含额度窗口，不含凭据）
- 设计方向是单向：TokenMonitor 只写自己的快照文件，不直接改网关；探测失败的来源不会出现在快照里，消费方需区分「没采到」与「采到了 0」
- 多 Key 来源会带 `keyEnv` 标识（如 `OPENKODO_API_KEY` / `OPENKODO_API_KEY_2`），网关按部署的 `key_env` 精确匹配
- 关闭方式：`"quota_feed": {"enabled": false}`

### 可选集成：调度到期提醒

若本机存在 `litellm-deploy/order_schedule_state.json`（或通过 `config.json` 的 `order_schedule_state` 指定路径），TokenMonitor 会把调度到期策略显示在通知栏最前；没有该文件时自动跳过，不影响其他功能。

## JSON API

供其他设备、脚本或开发板消费。服务默认只监听本机，且**无鉴权**。

| 端点 | 说明 |
|---|---|
| `GET /api/status` | 全量当前状态：实例、窗口 + 燃速、余额、健康度、心跳聚合、告警、排序元数据 |
| `GET /api/history?instance=<id>&hours=6` | 实例近期快照时间序列（`hours` 限制 1–168） |
| `GET /api/report?days=14` | 按日用量聚合（最多 30 天；余额上升标记为充值） |
| `GET /api/activity?limit=100` | 消耗活动流（`limit` 限制 1–500） |
| `GET /api/raw?instance=<id>` | 某实例最近一次原始响应（诊断） |
| `GET /api/quota` | 火山控制台 quota 余额缓存（只读） |
| `GET /api/quota-feed` | 给 LiteLLM 网关消费的配额快照（只读） |
| `GET /api/meta` | 来源定义与默认选项（供设置页渲染） |
| `GET /api/config` | 读取配置（密钥掩码） |
| `POST /api/config` | 保存配置（掩码值回写时保留旧密钥） |
| `GET /api/config/export` / `POST /api/config/import` | 备份 / 恢复；默认脱敏，明文导出需 `X-TokenMonitor-Confirm: 1` |
| `POST /api/refresh` | body `{"instance":"<id>"}`（省略=全部），立即轮询 |
| `POST /api/test/<id>` | 用当前填写或已保存凭据测试某实例连通性 |
| `POST /api/probe/<id>` | 手动真实推理探测（支持 OpenCode 免费池 / NVIDIA 测速） |
| `GET /api/export/csv` | 报表 CSV 导出 |
| `POST /api/quota` | 已下线，固定返回 405（quota 只能由控制台抓取写入） |

## 安全与隐私

- **本地优先**：默认只监听 `127.0.0.1:8788`；配置、密钥和 SQLite 数据均保存在项目目录内，`.gitignore` 已排除 `config.json` 与 `data/`。
- **无内置鉴权**：服务面向本机单用户设计。若改为监听局域网/公网地址，请自行加反向代理、访问控制或网络隔离；不要在不可信网络直接暴露。
- **密钥展示**：`/api/config` 返回掩码；配置导出默认脱敏；明文导出需要前端二次确认并携带确认头。请妥善保管导出的明文配置。
- **Cookie 采集**：火山 quota、千问平台 Token Plan、SCNet 控制台等需要登录态的来源，优先一次采集 Cookie 后用纯 HTTPS 直连；Cookie 仅以 Windows DPAPI 密文保存在本机 `data/browser_cookies.json`，不会出现在状态接口或日志中。
- **第三方客户端签名盐**：`sources/minimax.py` 使用 MiniMax Code 客户端内置的公开签名盐来兼容其本机 OAuth 会员接口。它**不是用户凭据**，但已支持通过环境变量 `MINIMAX_SIGN_SECRET` 覆盖；如需替换上游默认值，设置该环境变量即可，无需改代码。
- **只读外部数据**：读取 cc-switch、opencode、Kimi Code、ZCode、LiteLLM SpendLogs 等本机数据时使用只读方式；不写入这些客户端的数据。
- **测试夹具**：仓库测试中的 `sk-*`、`ok_live_*` 等均为假 Key，仅用于单元测试。

## 常见问题

**Q：启动后打开页面显示「服务未连接」？**
确认 `python server.py` 或 `start.bat` 启动成功、端口未被占用，并查看 `data/server.stderr.log`。如果是长时间打开的旧标签页，先强制刷新一次，避免页面脚本版本落后。

**Q：为什么某个来源显示「未配置 / 未开通 / 待同步」而不是报错？**
这是账号状态而不是采集故障：缺少凭据显示「未配置」，官方明确返回未订阅显示「未开通」，千问平台额度尚未同步显示「待同步」。补全凭据后点「立即更新」即可恢复；账号状态卡不会展示误导性的 24h 成功率。

**Q：Kimi 月度用量显示「估」？**
月度精确值优先取 Coding API / 网页授权 / Kimi Code CLI 本地服务；都不可用时才用周窗口折算估算。填好网页授权 token 或确认 CLI 本地服务可用后会恢复精确值。

**Q：火山 quota / 千问平台 / SCNet 控制台提示需要重新登录？**
这些来源需要对应浏览器的控制台登录态。请确认当前 WebBridge 连接的浏览器里已登录对应控制台（Chrome 与 Edge 登录态不共享），然后在卡片点「立即更新」触发一次 Cookie 同步；日常取数会走纯 HTTPS 直连，不再反复打开标签页。

**Q：OpenCode 免费池的百分比是什么口径？**
本地观察数据没有官方精确总额度与重置字段。当前额度日被自动或手动明确确认耗尽时锁 100%；否则按最近确认耗尽量 → 上一额度日 → 更早非零观察日确定参考分母；完全无基线时显示未知。额度日按本地 08:34 划分，这是实测回退而非官方保证，普通 429 不会被当成确认耗尽。

**Q：iPad / 副屏怎么固定显示？**
将 `bind` 改为 `0.0.0.0` 后重启，用平板浏览器打开 `http://<your-host-ip>:8788/?kiosk=1`（可加 `&theme=eink`）；浏览器全屏或添加到主屏即可。注意局域网模式没有鉴权。

**Q：如何备份或迁移？**
复制 `config.json` 与 `data/monitor.db` 到新机器同路径；设置页也提供配置导出/导入（导出文件含密钥时请妥善保管）。

**Q：某个来源一直报错怎么办？**
先运行 `python server.py --test all` 或指定实例，再打开页面「诊断」页查看原始响应。401/403 通常是 Key 失效/无权限；接口结构变化会显示「接口返回结构与预期不符」并继续重试。第三方接口随时可能调整，欢迎提交 Issue。

## 项目结构

```text
server.py              入口：命令行、进程启动、装配各层
start.bat              Windows 一键后台启动脚本
config.json            本地配置与密钥（自动生成，已忽略，不入库）
data/                  SQLite 数据库、缓存、日志、Cookie 密文（已忽略，不入库）
tm/
  config.py            配置定义、读写与版本化迁移
  scheduler.py         轮询调度、状态视图、健康度与告警判定
  store.py             SQLite 存储与保留期清理
  alerts.py            告警引擎（Bark / Webhook / 桌面通知）
  web.py               HTTP 路由、静态资源、配置导入导出
  report.py            按日报表与 CSV 导出
  quota_feed.py        配额快照构建（供 LiteLLM 网关消费）
  quota_scrape.py      火山 quota 控制台采集
  qianwen_scrape.py    千问平台 Token Plan 采集
  scnet_scrape.py      SCNet 控制台采集
  browser_cookies.py   WebBridge Cookie 采集与加密存储
  silent_browser.py    WebBridge 标签页会话封装
  bridge_supervisor.py WebBridge daemon 看护
  direct_http.py       带 Cookie 的直连 HTTP 请求
  quota.py             quota 缓存
  order_schedule.py    调度到期提醒读取
  key_env.py           多 Key 环境变量映射
sources/
  __init__.py          适配器基类、统一 Result 模型与共享归因工具
  kimi.py / volc.py / deepseek.py / bigmodel.py / zcode_snapshot.py
  aliyun.py / opencode_local.py / opencode_go.py / openkodo.py
  nvidia.py / minimax.py / scnet.py / litellm_activity.py
web/                   原生 JS/CSS 前端（无框架、无外部 CDN）
  app.js / app.legacy.js / boot.js / style.css / index.html
  manifest.json / icon.svg
scripts/assets.py      前端内容 hash 与 legacy 包构建
tests/                 单元、路由、契约、归因与质量测试（stdlib unittest）
docs/                  使用手册、设计文档、部署与工具指南、内部归档
screenshots/           文档用演示数据截图
```

## 开发与测试

```bash
# 运行全部单元/路由/契约测试（纯标准库，无额外依赖）
python -m unittest discover -s tests

# 静态检查（需安装 ruff）
ruff check .

# 检查前端版本 hash 与 Safari 12 legacy 包是否同步
python scripts/assets.py --check
```

开发约定与历史经验见 [AGENTS.md](AGENTS.md)（公开版维护规范）与 [docs/DESIGN.md](docs/DESIGN.md)。修改 `web/app.js`、`web/style.css` 或 `web/boot.js` 后必须运行 `python scripts/assets.py` 更新版本 hash 并重建 `web/app.legacy.js`。

## 贡献与许可

欢迎提交 Issue、改进建议和 Pull Request。提交前请：

1. 运行 `python -m unittest discover -s tests` 与 `ruff check .`；
2. 若修改前端，运行 `python scripts/assets.py` 并确认 `--check` 通过；
3. 不要提交 `config.json`、`data/`、真实密钥、Cookie、账号余额截图或个人路径；
4. 新增来源时同步更新适配器、配置定义、测试与 README/使用手册。

本项目基于 **MIT-NC**（MIT License with Non-Commercial restriction，见 [LICENSE](LICENSE)）开源，Copyright (c) 2026 EricDong。**禁止任何商业用途**；如有商业使用需求，请联系版权持有人获取单独的商业授权。提交贡献即表示同意以相同许可发布。

## 免责声明

- 本项目为个人自用的本地监控工具，按「现状」提供，不附带任何明示或暗示的担保。
- 各 Provider 的接口、字段、认证方式和计费口径可能随时变化；TokenMonitor 的展示结果仅供参考，**不构成官方账单、额度或账户状态的最终依据**。
- 请遵守各 Provider 的服务条款，合理使用接口；因使用本项目产生的任何数据偏差、额度消耗或账户问题，作者不承担责任。
- 请勿将本项目用于未经授权的访问、绕过计费或滥用第三方服务。

---

**相关文档**：[使用手册](docs/USAGE.md) · [设计文档](docs/DESIGN.md) · [公网部署参考](docs/guides/public-deployment.md) · [cc-switch 供应商同步手册](docs/guides/cc-switch-provider-sync.md) · [维护规范（AGENTS.md）](AGENTS.md)
