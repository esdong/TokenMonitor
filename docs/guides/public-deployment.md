# TokenMonitor 公网只读部署方案

> 注意：本文为历史部署参考，当前版本默认仅本机使用且无鉴权；如自行暴露到公网，请自行承担安全责任，并先核对最新代码路径与接口。

> 版本：2026-12-01 · 状态：**方案定稿，未实施**（用户指示"暂不动手"，本文供后续 agent 独立执行）
> 执行者：先读 `AGENTS.md` 并遵守全部铁律。本文自包含，不依赖任何对话上下文。
> 项目根：`C:\path\to\TokenMonitor`（2026-11-30 已扁平化，本文路径均以此为基准）。
> 文中行号为 2026-11-30 代码快照，执行时以符号名定位为准。

---

## 0. 目标与硬约束

把仪表盘通过自有域名发布到公网，同时满足：

1. 公网访问者**接触不到任何密钥、凭证、配置读/写入口**——只能看只读面板；
2. 服务端**仍留在本机**（硬性，原因见 §1）；
3. 本机既有使用零影响：iPad 副屏走局域网 `http://<PC内网IP>:8788`、本机 `http://127.0.0.1:8788` 照常；`config.json` 的 `bind=0.0.0.0` **保持不变**。

## 1. 为什么服务端必须留在本机（不可搬 VPS）

10 个数据源中过半依赖本机数据，搬家即失效：

- cc-switch 代理日志（`~/.cc-switch/cc-switch.db`，NIM/部分模型活动归因）；
- opencode 会话库（`~/.local/share/opencode/opencode.db`，活动归因第一优先级）；
- Kimi 会话日志（`~/.kimi-code/sessions/**/wire.jsonl`）；
- WebBridge 借用户浏览器登录态抓取（火山控制台、千问平台）；
- LiteLLM SpendLogs 网关日志。

因此拓扑只能是：**隧道/反代把本机 8788 的"白名单只读视图"送到公网**，而不是迁移。

## 2. 暴露面审计结论（2026-11-30 实测，执行时可复跑 §7.4 复核）

### 2.1 密钥不会经接口外泄（已证明）

- 密钥仅存在于：本机 `config.json`（`instances[].credentials`、`alerts.bark_url`/`alerts.webhook_url`）与各客户端登录态；
- 实测：提取本机 本机配置的密钥/凭证，对 17 个只读接口逐一比对响应体，**0 回传**（覆盖 `/api/status`、`/api/raw`×10 实例、`/api/report`、`/api/activity`、`/api/history`、`/api/meta`、`/api/config`、`/api/export/csv`）；
- 代码佐证：`tm/scheduler.py _state_view()` 显式丢弃 raw/rawText；`tm/web.py _masked_config()` 将凭证替换为 `__MASKED__` 占位。

### 2.2 必须封死的接口（公网一律 404）

| 接口 | 风险 |
|---|---|
| `POST /api/config`、`POST /api/config/import` | 整体覆写配置（可清空密钥、篡改设置） |
| `GET /api/config/export?secrets=1` | **全量明文密钥导出**。虽有 `X-TokenMonitor-Confirm: 1` 头门槛，但头名写在前端 JS 里、不是鉴权（`tm/web.py` do_GET 的 `/api/config/export` 分支） |
| `POST /api/probe/<iid>`、`POST /api/test/<iid>`、`POST /api/test` | 会用已存密钥真实调用上游 API（可被陌生人烧额度） |
| `POST /api/refresh` | 触发抓取（会真实调用上游）。`POST /api/quota` 已于 2026-12-01 下线（无前端调用方的伪造余额写入口，现返回 405）；`GET /api/quota` 只读，仍应放行或封 |
| `GET /api/config` | 凭证已脱敏，但 `bark_url`/`webhook_url` **未脱敏**（`_masked_config` 默认 `mask_alerts=False`）。本机两者未设置、暂无实际泄露；公网仍必须封 |

### 2.3 公网白名单（反代层精确放行，其余全 404）

**必选（GET）**：

| 路径 | 说明 |
|---|---|
| `/`、`/index.html` | 页面 |
| `/static/*`、`/app.js`、`/app.legacy.js`、`/boot.js`、`/style.css`、`/manifest.json`、`/icon.svg` | 静态资源（带 `?v=` 时 immutable 缓存） |
| `/api/status` | 仪表盘唯一轮询依赖（60 秒/次，`app.js` `_pollTimer`） |
| `/api/meta` | `init()` 启动序列在 `pollOnce()` 之前 `await loadMeta()`，失败会常驻"服务未连接"横幅。**若打补丁 1（§6.1）可从白名单移除** |

**可选（GET，只读数据但含账单金额——公开即任何人可见你的消费数据，介意则不放行或上 Basic Auth）**：
`/api/report*`、`/api/activity*`、`/api/raw*`、`/api/history*`、`/api/export/csv`

**公网预期行为差异（不是 bug，不要"修"）**：

- `#settings` 设置页在公网不可用（`renderSettings()` → `loadConfig()` 被封，页面空/报错）——设置页本就只应本机使用；
- 公网"立即更新/测速/诊断里的写操作"点击无效（对应 POST 被封）。

## 3. 拓扑（二选一，执行前须用户确认）

**两方案共同红线**：

- 路由器**不得**端口转发 8788；8788 永不出内网；
- 公网唯一入口 = 隧道/反代，其 upstream 一律 `127.0.0.1`；
- 白名单规则只写在"公网入口"一处（方案 A 写在本机 Caddy，方案 B 写在 VPS Caddy）。

### 方案 A：Cloudflare Tunnel + 本机 Caddy（推荐：无 VPS、不暴露家庭 IP、免端口转发）

```text
浏览器 → https://tm.example.com（Cloudflare 边缘，TLS）
       → cloudflared 隧道（本机出站连接，无入站端口）
       → Caddy 127.0.0.1:18788（白名单 + gzip）
       → Python 服务 127.0.0.1:8788
```

注意：国内访问 Cloudflare 边缘速度一般；纯自用可接受。

步骤（Windows，全部在项目根执行）：

1. `winget install --id Cloudflare.cloudflared -e`、`winget install --id CaddyServer.Caddy -e`；
2. `cloudflared tunnel login`（浏览器授权）→ `cloudflared tunnel create tokenmonitor` → `cloudflared tunnel route dns tokenmonitor tm.example.com`；
3. 写 `%USERPROFILE%\.cloudflared\config.yml`：

   ```yaml
   tunnel: <上一步输出的 tunnel-id>
   credentials-file: %USERPROFILE%\.cloudflared\<tunnel-id>.json
   ingress:
     - hostname: tm.example.com
       service: http://127.0.0.1:18788
     - service: http_status:404
   ```

4. 建 `deploy\Caddyfile`（内容见 §4）→ `caddy start --config deploy\Caddyfile`；
5. `cloudflared tunnel run tokenmonitor`（先前台跑通，验收后转自启，见 §5）。

### 方案 B：VPS Caddy + frp（国内访问快；需要一台 VPS）

```text
浏览器 → https://tm.example.com（VPS Caddy，TLS + 白名单 + gzip）
       → frps:18788（VPS）--frp隧道-- frpc（本机）
       → Python 服务 127.0.0.1:8788
```

步骤：

1. VPS：下载 frp，`frps.toml`：

   ```toml
   bindPort = 7000
   auth.token = "<随机长 token>"
   ```

   systemd 常驻；防火墙只开 80/443/7000。
2. VPS：安装 caddy，站点配置见 §4（`reverse_proxy 127.0.0.1:18788`），域名 A 记录指向 VPS。
3. 本机：frp 解压后 `frpc.toml`：

   ```toml
   serverAddr = "<VPS IP>"
   serverPort = 7000
   auth.token = "<同 frps>"

   [[proxies]]
   name = "tokenmonitor-ro"
   type = "tcp"
   localIP = "127.0.0.1"
   localPort = 8788
   remotePort = 18788
   ```

4. 本机：`frpc -c frpc.toml` 先前台跑通，验收后转自启（§5）。

## 4. Caddy 白名单配置（核心，两方案共用同一份规则）

方案 A 存为 `deploy\Caddyfile`（监听 `http://127.0.0.1:18788`）；方案 B 放 VPS（站点为 `tm.example.com`，upstream 改 `127.0.0.1:18788` 即 frp remotePort）：

```caddyfile
http://127.0.0.1:18788 {
	encode gzip

	@allowed path / /index.html /static/* /app.js /app.legacy.js /boot.js \
		/style.css /manifest.json /icon.svg /api/status /api/meta
	# 可选只读数据（含账单金额，按需取消注释）：
	# @allowed path /api/report* /api/activity* /api/raw* /api/history* /api/export/csv

	handle @allowed {
		reverse_proxy 127.0.0.1:8788
	}
	handle {
		respond 404
	}
}
```

要点：

- Caddy `path` 匹配忽略查询串，`?v=` 版本参数不影响；尾缀 `*` 为前缀匹配；
- 方案 B 的站点块改为 `tm.example.com { ... }`（Caddy 自动 ACME 证书），`basic_auth` 可选块加在站点级（全站生效）。生成密码哈希：`caddy hash-password`；
- 若已打补丁 1（§6.1），把 `/api/meta` 从 `@allowed` 删除。

## 5. 本机常驻自启（推荐"登录自启"，与本服务同生命周期）

放 `shell:startup` 文件夹（`%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup`）：

`tm-server.cmd`（等价 start.bat 但**不弹浏览器标签**）：

```cmd
@echo off
powershell -NoProfile -Command "$ready=$false; try { Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:8788/api/status' -TimeoutSec 1 | Out-Null; $ready=$true } catch {}; if (-not $ready) { $python=(Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source; if (-not $python) { $python=(Get-Command python.exe -ErrorAction Stop).Source }; $root='C:\path\to\TokenMonitor'; Start-Process -FilePath $python -ArgumentList '-u','server.py' -WorkingDirectory $root -WindowStyle Hidden -RedirectStandardOutput (Join-Path $root 'data\server.stdout.log') -RedirectStandardError (Join-Path $root 'data\server.stderr.log') }"
```

`tm-tunnel.cmd`：

- 方案 A：`cloudflared tunnel run tokenmonitor`（隐藏窗口：`powershell -NoProfile -Command "Start-Process cloudflared -ArgumentList 'tunnel','run','tokenmonitor' -WindowStyle Hidden"`）。
  备选：`cloudflared service install` 注册系统服务；若服务读不到 `%USERPROFILE%\.cloudflared` 配置，把 `config.yml` 与凭据 json 复制到 `C:\Windows\System32\config\systemprofile\.cloudflared\`。
- 方案 B：`frpc -c <frpc.toml 路径>`（同样隐藏窗口）。
- 方案 A 还需 `tm-caddy.cmd`：`caddy start --config C:\path\to\TokenMonitor\deploy\Caddyfile`。

## 6. 可选代码补丁（默认**不打**；打与不打都记录进 §10）

### 6.1 补丁 1：`loadMeta()` 容错 → 白名单可移除 `/api/meta`

动机：`/api/meta` 含本地路径**模板**（如 `~/.kimi-code` 默认值），虽无密钥，但公网能少暴露就少暴露。

改动（`web/app.js` `init()`，当前约 1819–1826 行）：把 `await loadMeta();` 移出关键 try，单独包裹：

```js
  /* 公网只读部署可能封禁 /api/meta：meta 失败不应误报"服务未连接"（连通性只看 /api/status） */
  try { await loadMeta(); } catch (e) { /* meta 不可用，忽略 */ }
  try {
    await pollOnce();
    startEinkReload();
    if (S.tab !== "dashboard") switchTab(S.tab);  // 支持 #settings 等直链进入
  } catch (e) {
    $("#conn-banner").classList.remove("hidden");
  }
```

配套固定动作（缺一不可）：

1. `npx --yes esbuild@0.21.5 web/app.js --target=safari12 --format=iife --outfile=web/app.legacy.js`（legacy 先重建）；
2. `python scripts/assets.py`（按内容 hash bump `index.html` 的 `?v=`）→ `python scripts/assets.py --check`；
3. `ruff check .` + `python -m unittest discover -s tests` 全绿（ruff 在 `<ruff-install-dir>`）；
4. 改 `web/` 无需重启服务，刷新即可；按 AGENTS.md 铁律用用户真实浏览器验证（卡片数 = 实例数、`#conn-banner` 为 `none`）。

### 6.2 补丁 2：`GET /api/config` 的推送 URL 脱敏

改动（`tm/web.py` `_masked_config`，当前 338 行）：`def _masked_config(self, *, mask_alerts=False)` → `mask_alerts=True`。

安全性：`apply_config_update()` 对 `__MASKED__` 占位按"保留旧值"处理（alerts 分支 `is_masked_secret` 检查），设置页不改推送 URL 直接保存不会清空旧值。

UX 变化：设置页 `bark_url`/`webhook_url` 输入框将显示占位符（与凭证字段同款交互）。

配套：更新 `tests/test_web.py` 中相关断言；`ruff check .` + 全量 unittest；**改 `server.py`/`tm/` 须重启服务**（AGENTS.md：taskkill 8788 PID → 起新进程 → `curl /api/status` 断言）。

## 7. 验收清单（执行后逐条通过并把证据写入 §10）

### 7.0 本地彩排（上公网之前，Caddy 已在 18788）

浏览器访问 `http://127.0.0.1:18788` 复现 §7.1–§7.3 全部断言（把 base URL 换成 18788）。

### 7.1 可用性

```powershell
$base = "https://tm.example.com"   # 彩排阶段用 http://127.0.0.1:18788
(Invoke-WebRequest -UseBasicParsing "$base/").StatusCode                      # 200
$st = (Invoke-WebRequest -UseBasicParsing "$base/api/status").Content | ConvertFrom-Json
$st.instances.Count                                                            # = config.json 实例数（2026-11-30 为 10）
```

### 7.2 阻断断言（全部应为 404）

```powershell
curl.exe -s -o NUL -w "%{http_code}`n" "$base/api/config"
curl.exe -s -o NUL -w "%{http_code}`n" -H "X-TokenMonitor-Confirm: 1" "$base/api/config/export?secrets=1"   # 最关键的一条
curl.exe -s -o NUL -w "%{http_code}`n" -X POST "$base/api/refresh"
curl.exe -s -o NUL -w "%{http_code}`n" -X POST "$base/api/probe/kimi-main"
curl.exe -s -o NUL -w "%{http_code}`n" "$base/api/quota"
```

### 7.3 gzip

```powershell
curl.exe -s -H "Accept-Encoding: gzip" -D - -o NUL "$base/api/status" | Select-String "Content-Encoding"   # gzip
```

### 7.4 密钥回传扫描（从外部网络跑，如手机热点；0 命中才算过）

```powershell
$base = "https://tm.example.com"
$cfg = Get-Content "C:\path\to\TokenMonitor\config.json" -Raw | ConvertFrom-Json
$secrets = @()
foreach ($i in $cfg.instances) { if ($i.credentials) { $secrets += @($i.credentials.PSObject.Properties.Value | Where-Object { $_ -and "$_".Length -ge 10 }) } }
$secrets += @($cfg.alerts.PSObject.Properties.Value | Where-Object { $_ -is [string] -and $_.Length -ge 12 })
$secrets = @($secrets | Select-Object -Unique); $fail = 0
foreach ($ep in @("/", "/api/status", "/api/meta")) {
  $body = (Invoke-WebRequest -UseBasicParsing ($base + $ep) -TimeoutSec 20).Content
  $hits = @($secrets | Where-Object { $body.Contains($_) }).Count
  if ($hits -gt 0) { $fail++; Write-Output "LEAK $ep x$hits" } else { Write-Output "clean $ep" }
}
if ($fail -gt 0) { throw "发现密钥回传，立即下线（停隧道/删 DNS）排查" }
```

### 7.5 浏览器断言（AGENTS.md 铁律 1/2：真实环境 + 数字进汇报）

公网域名在真实浏览器：`.card` 数 = 实例数、`#conn-banner` 为 `none`、`document.documentElement.scrollHeight === clientHeight`、`pageerror` 为空；本机 8788 与 iPad 局域网访问回归不受影响。

### 7.6 回滚

停隧道（`cloudflared tunnel run` 进程 / frpc）或删 DNS 记录即下线；本机服务与本机使用不依赖任何公网组件，无需回滚代码（未打补丁时）。

## 8. 流量与成本预期（2026-11-30 实测口径）

`/api/status` 23.6 KB/次、60 秒轮询、服务端无 gzip → Caddy `encode gzip` 后 JSON 约降 80%：

| 场景（24/7 常开标签页） | 无 gzip | gzip 后 |
|---|---|---|
| 1 个 | ~1.1 GB/月 | ~0.2 GB/月 |
| 2–3 个 | ~2.2–3.2 GB/月 | ~0.5–0.7 GB/月 |
| 10 个 | ~10.6 GB/月 | ~2 GB/月 |

整页加载（含 app.js 98K + style.css 71K，`no-store` 不缓存）仅在打开/版本变更时发生，占比可忽略。Cloudflare 免费档不限流量；VPS 方案按流量计费也在个位数 GB 量级。

## 9. 未采纳 / 暂缓项（对照 AGENTS.md 规则 25）

- **不改 `bind`**：`0.0.0.0` 为 iPad 局域网副屏所需；公网隔离由"路由器不转发 + 隧道目标 127.0.0.1"保证；
- **不做服务端鉴权/Origin 校验**：维持 2026-11-24 决定，由反代白名单（+可选 Basic Auth）补偿；
- **不迁移服务端**：见 §1；
- **补丁 1/2 默认不打**：白名单已把对应风险封死；打了更干净（连路径模板都不出公网 / 本机局域网也不泄露推送 URL），由用户拍板；
- **不隐藏公网端"设置/测速"按钮**：点击失效即可，如需隐藏另提需求。

## 10. 执行记录（执行 agent 填写）

| 日期 | 动作（拓扑/补丁/配置文件路径） | 验收证据（§7 各条实际输出数字） | 执行者 |
|---|---|---|---|
| | | | |
