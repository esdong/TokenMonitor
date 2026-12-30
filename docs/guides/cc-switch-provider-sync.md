# cc-switch 供应商同步与 GUI 自动化手册（可复用）

> **读者**：未来需要在 cc-switch 里给多个 agent 批量配置 provider、核对 cc-switch 与各客户端配置一致性、或必须"走 GUI 而不是改配置文件"的 agent。
>
> **沉淀**：2026-12-01 首版。全部结论基于 **cc-switch v4.0.46 + Windows + WebView2** 实测，没有实测过的猜测不要往里加。
>
> **写法约定**：凡是"坑"都写清**症状 → 根因 → 处理**；凡是脚本都写成**可直接复制的骨架**；凡是字段/路径都标注**实测来源**。
>
> **修订**：2026-12-02 更正首版里"写 `~/.kimi-code/config.toml` 报 1175 是因为 Kimi Code 9 个进程占着文件"的表述——实测这 9 个进程是**后台实例（窗口全隐藏）**，而 `config.toml` **并没有被锁**；1175 是写文件瞬间的**竞态占用**。更正见 §8.1。

---

## 0. 这次做了什么（最小可复现范例）

把 Claude Code 下的 **8 家 provider**（"Claude Official" 除外，实际不可用）同步到另外 **8 个 agent**：

`Codex`、`DeepSeek Harness(dsh)`、`Kimi Code`、`MiniMax Code(mcode)`、`Oh My Pi(omp)`、`OpenCode`、`Pi`、`ZCode`

- 覆盖率口径：8 源 × 8 目标 = **64 格**；其中 63 格是 Key 直连，1 格（kimi 的 Kimi）按用户指示走**账号登录**（`Kimi Official · <your-account>`），不额外加 Key 条目。
- 原则：**内置模板优先、GUI 优先、禁止纯代码配置**；重复项以 Key 为准可跳过。
- 不在 cc-switch 侧边栏的 agent（Gemini CLI / Grok Build / OpenClaw / Hermes / Antigravity / Copilot / CodeBuddy）**无法经 GUI 到达**，只能如实说明，不能硬塞。

---

## 1. 环境坐标（动手前先量出来）

| 项 | 值（实测 v4.0.46） |
|---|---|
| 可执行 | `C:\Users\<you>\AppData\Local\Programs\CC Switch\cc-switch.exe` |
| 数据 | `C:\Users\<you>\.cc-switch\cc-switch.db`（SQLite，**只读打开**：`file:...?mode=ro` + `uri=True`） |
| 主窗口标题 | `CC Switch` |
| WebView2 子窗口 | `com.ccswitch.desktop-siw`（真实内容宿主，15×15 的那个） |
| 侧边栏应用按钮 | 窗口坐标 `x < 205` |
| 顶栏「添加供应商」 | 窗口坐标 `x > 900` |

### 1.1 开远程调试端口

```powershell
$env:WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS = '--remote-debugging-port=9333'
Start-Process 'C:\Users\<you>\AppData\Local\Programs\CC Switch\cc-switch.exe'
# ... 干活 ...
```

**用完必须还原**：不带该环境变量重启 cc-switch，并确认端口不再监听（否则你的 WebView2 调试端口一直开着，是安全敞口）：

```powershell
Get-NetTCPConnection -State Listen -LocalPort 9333 -ErrorAction SilentlyContinue   # 期望：无输出
```

---

## 2. 驱动 GUI 的正确姿势（CDP）

cc-switch 是 Tauri/WebView2 应用，可以用 **CDP** 驱动，不需要 puppeteer：Node ≥ 22 自带 `WebSocket`，直接连 `http://127.0.0.1:9333/json` 拿 `webSocketDebuggerUrl`。

### 2.1 最重要的一条：表单必须用**剪贴板粘贴**填值

- ❌ `Input.insertText`：只改 DOM，**不触发 React 受控状态更新**。后果：字段看着填了，保存时 state 还是空值（OpenCode 的「供应商标识」就是这样保存失败的）。
- ✅ `Set-Clipboard`（PowerShell）→ CDP 聚焦目标 input → 发 `Input.dispatchKeyEvent` 的 **Ctrl+V**（`modifiers=2`，`windowsVirtualKeyCode=86`）。

```javascript
// 先聚焦，再发粘贴键
const el = document.querySelector('input[placeholder*="供应商标识"]');
el.focus();
await send('Input.dispatchKeyEvent', {type: 'keyDown', modifiers: 2, key: 'v', code: 'KeyV', windowsVirtualKeyCode: 86});
await send('Input.dispatchKeyEvent', {type: 'keyUp',   modifiers: 2, key: 'v', code: 'KeyV', windowsVirtualKeyCode: 86});
```

改完值要**等一拍**（React 渲染 + 校验）再点保存，否则可能触发"有未保存的修改"拦截。

### 2.2 选卡片不能只按文本精确匹配

同一个供应商名可能在 DOM 里出现多次（当前面板 + 被遮住的旧面板）。用 `document.elementFromPoint` 判定**最顶层命中**再点：

```javascript
const hit = document.elementsFromPoint(x, y)[0];   // 第一个才是真正可点的那个
```

### 2.3 切换 agent 前先处理拦截弹窗

面板有未保存修改时，切 app 会弹「**放弃修改并离开**」并**阻断导航**——不点掉它，后面所有面板都打不开。切换前先检测该弹窗并确认。

### 2.4 证据截图：`PrintWindow` 会出空帧

- `PrintWindow(hwnd, hdc, 2)` 对**隐藏/刚还原/尺寸变化的窗口**经常返回空帧（本轮就截出 144 字节的废图）。
- 稳定做法：**屏幕实拍** `Graphics.CopyFromScreen`（先 `SetForegroundWindow` + `BringWindowToTop` + sleep）。
- 脚本必须先 `SetProcessDpiAwarenessContext(-4)`（PER_MONITOR_AWARE_V2），否则 `GetWindowRect` 与实际物理像素对不上，点击坐标会偏。
- `ShowWindow(SW_RESTORE)` 会改变窗口尺寸/位置，**每次截图前重新取一次 rect**。

---

## 3. cc-switch 的产品事实（省得再翻一遍目录）

| 事实 | 后果 |
|---|---|
| 内置目录含 MiniMax（国内/海外）、DeepSeek、Kimi（按量/编程订阅/国内/海外）、火山引擎（Agent Plan / Coding Plan / 按量付费）、千问 AI 平台（按量付费 / Token Plan）、Nvidia | 这些直接选模板 |
| **目录里没有 LiteLLM**（搜索提示"没有找到「litellm」"） | 只能用内置的「**自定义配置**」卡片（仍属 GUI 路径，不是纯代码配置） |
| 卡片「⋯」菜单只有**复制 / 删除** | **没有跨应用复制**，批量同步只能"一个个 app 点过去建" |
| 「统一供应商」只覆盖 Claude Code / Codex / Gemini CLI 三个端 | 不能用它做多 app 同步 |
| 自定义配置在 **Kimi / MiniMax Code 必须至少配 1 个模型**（模型 ID + 显示名称） | 否则底部「添加」按钮 `disabled=true`，**点击毫无反应**——本轮最关键的卡点 |
| ZCode 的供应商类型是 `<select>`（anthropic / openai-compatible / openai） | 不是文本框，填法与其它 app 不同 |
| ZCode 是**叠加式**供应商 | 写进配置后还需在 ZCode 应用内手动切换才生效 |
| Claude Code / Codex 是"直连"模型 | 客户端配置文件**只写当前选中的一家**，其余 provider 存在 cc-switch DB，切换时写入 |

---

## 4. 各 app 的落点与形态（`settings_config` 结构）

`providers.settings_config` 是**各 app 的原生 JSON**，形状各不相同，密钥位置也不同（实测）：

| app_type | 密钥字段 | 其它关键字段 | 客户端配置文件（cc-switch 写入） |
|---|---|---|---|
| `claude` | `env.ANTHROPIC_AUTH_TOKEN` | `env.ANTHROPIC_BASE_URL` + 一堆 `ANTHROPIC_DEFAULT_*_MODEL` | `~/.claude/settings.json`（**只写当前选中的一家**） |
| `codex` | `auth.OPENAI_API_KEY` | `config` 是 **TOML 文本字符串**（`model`/`model_provider`…） | `~/.codex/config.toml`（同上） |
| `gemini` | `env`（内置 Google Official 无 Key） | `config` | — |
| `kimi` | `provider.api_key` | `provider.base_url`、`provider.type`、`models` | `~/.kimi-code/config.toml` |
| `opencode` | `<model>.npm/@ai-sdk/*` + `options.apiKey` | `models` 是 dict，条目含 `name/reasoning/limit/modalities/variants` | `~/.config/opencode/opencode.json` |
| `pi` | `apiKey` | `api`、`baseUrl`、`models`（**list**，条目含 `id/name/reasoning/input/contextWindow/maxTokens`） | `~/.pi/agent/models.json` |
| `omp` | `apiKey` | 多一个 `authHeader`；`models` 同样是 list | `~/.omp/agent/models.yml` |
| `dsh` | `options.apiKey` | `options.baseURL`、`options.headers`、`apiKeyEnv`、`displayName` | `~/.dsh/profiles/{desktop,headless,web}/cordis.patch.yml` |
| `mcode` | `options.apiKey` | `kind`（provider 类型）、`models`（dict，条目带 `compat.thinkingFormat`） | `~/.minimax/config.yaml` |
| `zcode` | `options.apiKey` | `kind`、`models`（dict，条目含 `limit/modalities/reasoning`） | `~/.zcode/v2/provider_config.json` |

> ⚠️ **`apiKeyEnv` 是环境变量名，不是密钥本身**。本轮曾把它误当成密钥导致误报"dsh 的火山API 没有 Key"，实际密钥在 `options.apiKey`。

### 4.1 端点按协议自然不同（模板优先，不要手改）

同一个上游在不同 agent 里形态不同，这是**协议要求**不是不一致：

- Claude Code：`.../anthropic`（Anthropic 协议）
- Codex / omp / pi：`.../v1`（OpenAI 兼容）
- OpenCode：npm 包名 `@ai-sdk/anthropic` 或 `@ai-sdk/openai-compatible` + `options.baseURL`
- ZCode 的 MiniMax 模板端点是 `https://api.minimaxi.com/anthropic`，与 Claude Code 的 `api.minimax.cn` **同服务的不同域名**——按"内置模板优先"**保留模板值**，不要手改成另一个域名。

---

## 5. 去重与"已覆盖"的判定

**指纹法**：把密钥做 `SHA256` 取前 8 位做比对，**全程不回显密钥本身**。

```python
import hashlib
fp = hashlib.sha256(key.encode()).hexdigest()[:8]
```

判定口径：

1. 同一 app 内出现**相同指纹** → 同一把 Key，视为重复项，可跳过。
2. **账号登录即视为已覆盖**：Kimi Code 应用里 `Kimi Official · <your-account>` 已登录可用，就不要再加一条 `Kimi For Coding` 的 Key 条目（用户明确要求）。
3. **直连 app 覆盖口径不同**：Claude Code / Codex 的客户端文件里只有当前选中的一家，其余在 DB 里——判定"覆盖"要看 **DB**，不看客户端文件。

本轮源端 8 家的指纹（可作为下次比对的基准）：

| provider | 指纹 |
|---|---|
| 千问 AI 平台 Token Plan | `f7ee77fc` |
| MiniMax | `6a6483ce` |
| 火山API | `4b34ef93` |
| DeepSeek 官方 | `6c903ac1` |
| Kimi For Coding | `095ba671` |
| NVIDIA NIM | `1d6ae8c7` |
| 火山 Agent Plan | `394fab4a` |
| LiteLLM Gateway | `86aca78e` |

---

## 6. 验证清单（交付前逐条打勾）

1. **DB 复核为准**：`providers` 表里逐 app 列出 `name / is_current`，与预期矩阵比对。
   ❌ 别用"表单是否还开着"当判据——保存成功后表单也可能保留。
2. **指纹矩阵**：源 × 目标的 8×8 表格，逐格标"直连命中 / 账号登录 / 缺"。
3. **客户端配置落盘**：对 9 个配置文件 grep 关键标识（minimax/litellm/deepseek/volc/ark/nvidia/qianwen/千问/kimo/moonshot）。
4. **GUI 截图证据**：真窗口截图，字节数 > 0 且人眼可读（144 字节 = 空帧，重截）。
   本轮产物：`audit-evidence/ccswitch-claude-source-20261201.png`（源端 9 张卡）、`ccswitch-sync-all-agents-20261201.png`（Kimi Code「已添加·8」）、`ccswitch-mcode/zcode/opencode-20261201.png`（各 app 面板）。
5. **当前 provider 未被动**：`is_current=1` 的那家与动手前一致；`~/.claude/settings.json` 的 mtime 没变。
6. **端口已关**：9333 不再监听。
7. **剪贴板已清空**：曾暂存过订阅 Key / API Key，验完清掉。
8. **临时脚本清零**：用回收站工具（`mavis-trash.cmd -- <path>`），不要永久删除。
9. **用户浏览器还原**：借用标签页验完要关掉并复核标签列表。

---

## 7. 凭据与卫生

- **密钥只经剪贴板传递**，不打印到终端、不写进文档、不出现在截图里。
- 订阅 Key（如 MiniMax 套餐）存 TokenMonitor 的 `config.json` → `instances[].credentials.subscription_key`，cc-switch 侧只写"套餐快照"到备注。
- 模板自带的 `usage_script`（`templateType=token_plan`、`codingPlanProvider=minimax`）能直接显示实时"5 小时剩余 xx%"，别自己重写。

---

## 8. 已知坑位速查

| 症状 | 根因 | 处理 |
|---|---|---|
| 表单填了值，保存后是空的 | 用了 `Input.insertText`，没触发 React onChange | 改用剪贴板粘贴（Ctrl+V） |
| 点「添加」毫无反应 | 自定义配置没配模型，按钮 `disabled` | 至少加 1 个模型（模型 ID + 显示名称） |
| 切 app 后面板打不开 | 「放弃修改并离开」弹窗拦住了 | 先确认弹窗 |
| 点到了"看不见的旧卡片" | DOM 里有同名元素，被面板遮住 | `elementsFromPoint` 取最上层 |
| 截图是空图（144 字节） | `PrintWindow` 对刚还原/隐藏窗口失效 | 屏幕实拍 + 重新取 rect + DPI 感知 |
| 点击坐标偏了 | PowerShell 非 DPI 感知 | `SetProcessDpiAwarenessContext(-4)` |
| 写 `~/.kimi-code/config.toml` 报 os error 1175（Windows ERROR_SHARING_VIOLATION） | 目标文件**当时**被别的进程打开且未允许删除 → 原子替换（写 tmp + `os.replace`）失败 | 先按 §8.1 探测是不是真被锁；是则重试，仍失败请用户**从托盘完全退出**该应用（关窗口 ≠ 退出应用） |
| 以为"火山API 没 Key" | 把 `apiKeyEnv`（环境变量名）当成了密钥 | 密钥在 `options.apiKey` |
| 改了 A 卡片，保存后还是旧的 | 改的是被遮住的同名旧卡片 | 同上 |
| LiteLLM 搜不到 | 目录里确实没有 | 走「自定义配置」卡片 |

### 8.1 "用户说没开" ≠ "进程不存在"，"进程存在" ≠ "文件被锁"（2026-12-02 实测更正）

Electron 类桌面应用（Kimi Code / MiniMax Code / ZCode）**关掉窗口不会退出进程**，后台实例会一直留着。首版手册把"9 个进程"直接写成"占着文件"，是错的——**进程数、可见窗口数、文件是否被锁是三件独立的事**：

| 观测项 | 2026-12-02 实测值（Kimi Code） |
|---|---|
| `Get-Process 'Kimi Code'` 进程数 | **9**（主进程 + crashpad + GPU + 网络服务 + 5 个渲染器） |
| 这些进程的顶层窗口 | **15 个，`IsWindowVisible` 全部 = False**（含名为 "Kimi Code" / "kimi-code-app" 的窗口） |
| 用户观感 | 界面上**看不到任何 Kimi Code 窗口** → "当前没开 kimi code" 是**对的** |
| `~/.kimi-code/config.toml` 是否被锁 | **未被独占锁定**（`FileShare.None` 独占打开成功）→ 此刻原子替换**可以**成功 |
| 该实例是死是活 | **活的**：`~/.kimi-code/credentials` 于当日 10:25 被写过 |

**结论**：os error 1175 是**写文件瞬间的竞态占用**（应用恰好正在改配置时撞上 cc-switch 的原子替换），不是常驻锁定；"9 个进程"这个数字本身没编错，但**不能当成占用原因**。

**规则**：

1. **先探测再下结论**：用 §9.5 的独占打开探测文件是否真被锁；不要用"用户说没开窗口"推断"没有进程"，也不要用"有进程"推断"文件被锁"。
2. **报占用问题必须给三个数字**：进程数、可见窗口数、独占打开是否成功。少一个都不算查清。
3. **处置优先级**：重试 → 让用户从托盘**完全退出**应用（关窗口不够）→ 才考虑改写入策略（改写 tmp + `os.replace` 为先删后写等）。
4. **不要替用户杀应用**：Kimi Code 的后台实例可能被本项目的 Kimi 适配器依赖（CLI 本机服务 / 登录态），杀掉有代价，属于用户的决定。
| 换了个域名反而不能用 | 手改了模板端点 | 端点按协议走模板，别手改 |

---

## 9. 可复用脚本骨架

### 9.1 带调试端口启动 / 干净重启（PowerShell）

```powershell
$env:WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS = '--remote-debugging-port=9333'
Start-Process 'C:\Users\<you>\AppData\Local\Programs\CC Switch\cc-switch.exe'
# 收工：清掉变量并重启，端口自然关闭
Remove-Item Env:\WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS
```

### 9.2 CDP 驱动骨架（Node，零依赖）

```javascript
// ccd.mjs —— 动作：eval / click / paste / shot
const PORT = 9333;
const targets = await (await fetch(`http://127.0.0.1:${PORT}/json`)).json();
const page = targets.find(t => t.type === 'page' && t.url.includes('ccswitch')) || targets[0];
const ws = new WebSocket(page.webSocketDebuggerUrl);
let seq = 0; const waiting = new Map();
ws.onmessage = (e) => {
  const msg = JSON.parse(e.data);
  if (msg.id && waiting.has(msg.id)) { waiting.get(msg.id)(msg); waiting.delete(msg.id); }
};
await new Promise(r => ws.onopen = r);
const send = (method, params = {}) => new Promise(res => {
  const id = ++seq; waiting.set(id, res); ws.send(JSON.stringify({ id, method, params }));
});
const evalJs = async (expression) => {
  const r = await send('Runtime.evaluate', { expression, awaitPromise: true, returnByValue: true });
  return r.result?.result?.value;
};
// 粘贴到 selector（必须走剪贴板，见 §2.1）
const pasteInto = async (selector, value) => {
  await evalJs(`(()=>{const e=document.querySelector(${JSON.stringify(selector)});e.focus();e.select&&e.select();return true})()`);
  await send('Input.dispatchKeyEvent', {type:'keyDown', modifiers:2, key:'v', code:'KeyV', windowsVirtualKeyCode:86});
  await send('Input.dispatchKeyEvent', {type:'keyUp',   modifiers:2, key:'v', code:'KeyV', windowsVirtualKeyCode:86});
};
```

### 9.3 把 Key 从 DB 取到剪贴板（**不回显**）

```powershell
# setclip.ps1：只写剪贴板，终端不打印密钥
python -c "import sqlite3,json;c=sqlite3.connect('file:C:/Users/<you>/.cc-switch/cc-switch.db?mode=ro',uri=True);r=c.execute('select settings_config from providers where app_type=? and name=?',('claude','<NAME>')).fetchone();print(json.loads(r[0])['env']['ANTHROPIC_AUTH_TOKEN'])" |
  Set-Clipboard
```

### 9.4 指纹矩阵（Python，只输出指纹）

```python
import sqlite3, json, hashlib, re
db = sqlite3.connect('file:C:/Users/<you>/.cc-switch/cc-switch.db?mode=ro', uri=True)
CRED = re.compile(r'(api_?key|auth_?token|token)$', re.I)
def creds(cfg):
    out = []
    def walk(n, p):
        if isinstance(n, dict):
            for k, v in n.items():
                if isinstance(v, str) and CRED.search(k) and len(v) >= 12: out.append(v)
                else: walk(v, p)
        elif isinstance(n, list):
            for v in n[:1]: walk(v, p)
    walk(json.loads(cfg or '{}'), '')
    return out
fp = lambda v: hashlib.sha256(v.encode()).hexdigest()[:8]
for app, name, cfg in db.execute('select app_type,name,settings_config from providers'):
    print(app, name, [fp(v) for v in creds(cfg)])
```

### 9.5 判定"目标配置文件是否真被占用"

```powershell
# 独占打开成功 = 没有任何进程持有该文件（连只读共享都没有）→ 此刻 os.replace 不会被拒
$f = "$HOME\.kimi-code\config.toml"
try { $h = [System.IO.File]::Open($f, 'Open', 'ReadWrite', 'None'); Write-Output '未被独占锁定'; $h.Close() }
catch { Write-Output ("锁定中: " + $_.Exception.Message) }

# 进程数与"用户看不看得见"要分开数
Get-Process 'Kimi Code' -ErrorAction SilentlyContinue |
  Group-Object ProcessName | Select-Object Name, Count
# 窗口可见性另算（关窗口 ≠ 退出进程）：枚举顶层窗口看 IsWindowVisible
```

### 9.6 截图取证（PowerShell）

```powershell
Add-Type -AssemblyName System.Drawing
# Win32: SetProcessDpiAwarenessContext(-4) / GetWindowRect / SetForegroundWindow / BringWindowToTop
# 抓完立刻 CopyFromScreen；不要只靠 PrintWindow（§2.4）
```

---

## 10. 交付前自检清单

- [ ] 所有 provider 都是**在 GUI 里建/改的**，没有绕过界面直接改配置文件
- [ ] 每个目标 app 的 provider 数量与来源矩阵一致（重复项按 Key 跳过并在报告里列出）
- [ ] `is_current` 未被改动；直连 app 的客户端文件仍指向原来的那一家
- [ ] 指纹矩阵输出贴在报告里（只有指纹，无密钥）
- [ ] 客户端配置文件 grep 命中全部来源标识
- [ ] GUI 截图有效（非空帧）并存进证据目录
- [ ] 调试端口已关、剪贴板已清空、临时脚本已回收、用户浏览器标签已还原
- [ ] 报告中列出**没做到的部分**（如目录里没有的 LiteLLM、不在侧边栏的 agent）与原因

---

*本手册由 2026-12-01 的实际同步与排障过程沉淀，数字与字段均来自当轮实测（cc-switch v4.0.46）。*
