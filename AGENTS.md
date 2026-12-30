# AGENTS.md — TokenMonitor 维护规范

> 面向参与本仓库开发的 AI/人类贡献者的公开维护约定。
> 详细的使用说明见 [README.md](README.md) 与 [docs/USAGE.md](docs/USAGE.md)；内部历史开发日志不随公开仓库分发。

## 项目定位

本地单页 AI 额度监控面板：

- 服务端：Python 3.10+ 标准库（`server.py` + `tm/` + `sources/`），**不引入运行时第三方依赖**；
- 前端：原生 HTML/CSS/JS（`web/`），无框架、无外部 CDN、可离线运行；
- 默认服务：`http://127.0.0.1:8788`，数据保存在本机 `config.json` 与 `data/monitor.db`。

## 硬约束

1. **一屏、无滚动、无遮挡**：桌面端最多 8 张卡（7 主卡 + 1 聚合卡），iPad mini 2 横屏一屏 4 张卡（3 主卡 + 1 聚合卡）。新增内容前先确认不会造成卡片/正文/次要区溢出。
2. **只维护两套版式**：桌面（`min-width: 701px` 且 `min-height: 601px`）与 iPad mini 2 横屏（1000–1080 宽 + 横屏，含 679 降档）。不要为中间尺寸另加断点。
3. **零运行时依赖**：不要为取数/展示引入第三方 Python 包或前端库；仅在开发工具链（ruff、esbuild）中使用外部工具。
4. **密钥与隐私**：
   - 不提交 `config.json`、`data/`、Cookie、SQLite 数据库、真实 Key 或账号余额截图；
   - 示例与文档统一使用占位符（如 `<YOUR_API_KEY>`、`<your-host-ip>`）；
   - 测试夹具中的 Key 必须是明显假的占位值。
5. **只读外部数据**：读取 cc-switch / opencode / Kimi Code / ZCode / LiteLLM SpendLogs 等本机数据时使用只读方式，不修改用户客户端数据。
6. **无鉴权边界**：服务默认只监听 `127.0.0.1`，面向本机单用户设计；不要默认暴露到公网，不要重新引入可伪造余额/配置的写入口。

## 改代码时的检查清单

- 改 `web/app.js`、`web/style.css` 或 `web/boot.js` 后运行：

  ```bash
  python scripts/assets.py
  python scripts/assets.py --check
  ```

  由内容 hash 更新 `web/index.html` 的 `?v=`，并按需重建 Safari 12 legacy 包 `web/app.legacy.js`。
- 改 `server.py` / `tm/` / `sources/` 后需重启服务才生效；改 `web/` 只需刷新页面（旧文档会通过版本号检测自动重载）。
- 新增来源时同步更新：适配器、`tm/config.py` 的 `SOURCE_DEFS`、`tm/registry.py`、测试、README 与 `docs/USAGE.md`。
- 账号状态（`unconfigured` / `unsubscribed`）与采集故障（`error` / `blocked`）必须区分；账号状态卡不展示 24h 成功率，不参与失败退避。
- 多 Key / 多实例来源要按实例边界隔离；只有 SCNet 两张卡按设计合并显示。
- 修改 `config.json` 结构时提升 `CONFIG_VERSION` 并补一次性迁移测试，避免复活用户已删除的实例。
- 表格/对齐类布局优先使用共享 `data-table` + `table-layout: fixed` + `<colgroup>`；不要用每行独立 grid/flex 的 auto 列假装对齐。
- CSS 同一媒体上下文中，同一选择器同一属性只保留一处定义，避免静默覆盖。
- 清理/重构后跑完整测试，不要只依赖目测。

## 提交前验证

```bash
python -m unittest discover -s tests
ruff check .
python scripts/assets.py --check
```

- 测试使用标准库 `unittest`，不依赖真实外部服务；涉及本机日志/网关/登录态的测试必须 mock 或使用临时文件。
- 前端改动需在目标视口下验证：卡片数、连接横幅、页面与卡片溢出、关键坐标/文案；iPad 相关改动同时验证 1024×748 与 679 降档。
- 不要伪造验证结果；若某项无法在本地验证，在提交说明中写明原因。

## 文档约定

- 用户文档放 `docs/USAGE.md`，架构说明放 `docs/DESIGN.md`，工具/部署参考放 `docs/guides/`，历史审计归档放 `docs/internal/`。
- 文档中的截图放在 `screenshots/`，必须使用匿名/演示数据或彻底脱敏，不包含真实余额、账号、邮箱、密钥或个人路径。
- 不在公开文档中记录个人内网 IP、本机用户名路径、真实账号名/账号 ID 或财务数据。
