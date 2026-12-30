/* TokenMonitor 前端 — 原生 JS 单页应用（无外部依赖）
 * 统一卡片网格；按卡片数和视口调整行列与信息密度，始终一屏展示。
 * 支持动态排序、燃速预测、分级预警、三主题与副屏 Kiosk。
 */
"use strict";

const qs = new URLSearchParams(location.search);
const KIOSK = qs.has("kiosk");
let THEME_OVERRIDE = qs.get("theme");
/* 设备本地的主题覆盖：iPad 右上角的"标准/墨水屏"开关写这里，
   只影响这台设备，不动服务端 settings.theme（桌面端仍是原主题）。 */
const THEME_LS_KEY = "tm.theme.device";
const MASK = "__MASKED__";
const LIVE_WINDOW_MS = 10 * 60_000;   // 近 10 分钟有消耗 → LIVE
/* 本页加载时的脚本版本；与服务端 status.version 不一致说明页面过期（样式/脚本已更新但未刷新） */
const LOADED_VERSION = (() => {
  const src = document.currentScript && document.currentScript.src;
  const m = src && src.match(/(?:app(?:\.legacy)?|boot)\.js\?v=([0-9a-f]+)/);
  return m ? m[1] : null;
})();

function applyViewportHeight() {
  /* iOS 的 100vh 含状态栏/工具栏；innerHeight 与 clientHeight 在 Safari 上可能不同，
     取更小的那个作为真实可视高度，保证两行卡片都在屏内、且与桌面的高度一致。 */
  const h = Math.min(
    window.innerHeight || 0,
    document.documentElement.clientHeight || 0,
  );
  if (h > 0) document.documentElement.style.setProperty("--vh", h + "px");
}

const AGG_PROMOTED_KEY = "tm.aggPromoted";   // sessionStorage：聚合卡换入主卡的来源 id（仅当前标签页）
const AGG_SWAP_FX_MS = 520;                  // 交换提示动画时长（与 CSS 动画一致）

const S = {
  status: null,
  meta: null,
  config: null,
  tab: (location.hash || "#dashboard").slice(1),
  offset: 0,
  seenAlerts: new Set(),
  alertSig: null,
  alertIndex: 0,
  lastDataTs: 0,
  dueAt: {},   // instance_id → 下次轮询的服务器时间戳（由 nextDueIn 折算，供每秒倒计时）
  aggExpanded: false,   // 聚合卡"展开其余来源"开关（点按切换，跨轮询保留）
  aggPromotedId: readAggPromotedId(),   // 从聚合卡点入主卡最后一位的来源（跨轮询/整页重载保留）
  aggSwapFx: null,      // 最近一次交换的提示动画目标 {inId, outId, token, until}
  wizardDone: localStorage.getItem("tm-wizard-done") === "1",
};

const $ = (sel, el) => (el || document).querySelector(sel);
const $$ = (sel, el) => Array.from((el || document).querySelectorAll(sel));

function serverNow() { return Date.now() + S.offset; }
function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }

/* ---------------- 格式化 ---------------- */
function fmtAgo(ts) {
  if (!ts) return "—";
  const d = Math.max(0, serverNow() - ts);
  if (d < 60_000) return Math.floor(d / 1000) + " 秒前";
  if (d < 3600_000) return Math.floor(d / 60_000) + " 分钟前";
  if (d < 86_400_000) return Math.floor(d / 3600_000) + " 小时前";
  return Math.floor(d / 86_400_000) + " 天前";
}
function fmtDur(ms) {
  if (ms == null || ms <= 0) return "已到";
  const s = Math.floor(ms / 1000);
  if (s >= 86400) return Math.floor(s / 86400) + "天" + Math.floor((s % 86400) / 3600) + "时";
  if (s >= 3600) return Math.floor(s / 3600) + "时" + Math.floor((s % 3600) / 60) + "分";
  if (s >= 60) return Math.floor(s / 60) + "分";
  return s + "秒";
}
function fmtClock(ms) {
  const d = new Date(ms);
  const p = (n) => String(n).padStart(2, "0");
  return `${p(d.getHours())}:${p(d.getMinutes())}`;
}
function fmtDateTime(ms) {
  if (!ms) return "时间未知";
  return new Date(ms).toLocaleString("zh-CN", { month: "numeric", day: "numeric",
    hour: "2-digit", minute: "2-digit", hour12: false });
}
function fmtFullDate(ms) {
  if (!ms) return "时间未知";
  const d = new Date(ms);
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}
function fmtShortDay(ms) {
  const d = new Date(ms);
  return `${d.getMonth() + 1}/${d.getDate()}`;
}
function fmtMonthDayTime(ms) {
  if (!ms) return "";
  const d = new Date(ms);
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getMonth() + 1}月${d.getDate()}日 ${p(d.getHours())}:${p(d.getMinutes())}`;
}
/* 展示能力（是否可探测/是否跟踪调用）由后端 extras.display 提供，前端不再维护同一份类型表 */

/* 金额两点对齐：整数部分固定宽度右对齐，小数点与所有小数位纵向对齐 */
function moneyText(amount, currency) {
  if (currency && currency !== "CNY") return `${fmtNum(amount)} ${esc(currency)}`;
  return `¥${fmtNum(amount)}`;
}

function moneyHtml(v) {
  const s = fmtNum(v);
  const i = s.indexOf(".");
  const intPart = i < 0 ? s : s.slice(0, i);
  const fracPart = i < 0 ? "00" : s.slice(i + 1).padEnd(2, "0");
  return `<span class="amt-int">${intPart}</span><span class="amt-frac">.${fracPart}</span>`;
}
function fmtCompact(v) {
  const n = Number(v) || 0;
  const abs = Math.abs(n);
  if (abs >= 1e9) return `${(n / 1e9).toFixed(2)}B`;
  if (abs >= 1e6) return `${(n / 1e6).toFixed(abs >= 1e7 ? 1 : 2)}M`;
  if (abs >= 1e3) return `${(n / 1e3).toFixed(1)}K`;
  return String(Math.round(n));
}

function fmtNum(v) {
  if (v == null) return "—";
  const n = Number(v);
  if (Math.abs(n) >= 1e6) return `${(n / 1e6).toLocaleString("zh-CN", { maximumFractionDigits: 2 })}M`;
  if (Math.abs(n - Math.round(n)) < 0.005 && Math.abs(n) < 1e5) return String(Math.round(n));
  return n.toLocaleString("zh-CN", { maximumFractionDigits: 2 });
}
function fmtAmount(v) {
  const n = Number(v);
  return Number.isFinite(n) ? n.toLocaleString("zh-CN", { maximumFractionDigits: 10 }) : String(v ?? "—");
}
function esc(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g,
    (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
/* Safari 12.0 没有 Object.fromEntries（esbuild 只转译语法、不注入内置 API），
   "新增来源实例"会直接抛 TypeError；用普通循环手写等价实现。 */
function mapEntries(pairs) {
  const out = {};
  for (const pair of pairs) out[pair[0]] = pair[1];
  return out;
}
function pctClass(p) { return p >= 95 ? "crit" : p >= 80 ? "warn" : ""; }
/* 估算窗口（estimated=true）默认不按阈值染色，避免"低置信度估算"吓到用户；
   但"今日已确认耗尽"（currentDayExhausted，规则 98 锁 100%）是确凿事实，
   到 100% 必须像正常窗口一样走 pctClass 变红，不能被 estimated 盖成绿色。 */
function gaugeClass(w, p) {
  if (w.estimated && !w.currentDayExhausted) return "ok";
  return pctClass(p || 0);
}
const HEALTH_CLASS = { ok: "ok", warn: "warn", crit: "crit", err: "err" };
const HEALTH_RANK = { idle: 0, ok: 1, warn: 2, crit: 3, err: 4 };
/* 状态点颜色只认服务端 health.level（server 是唯一判定处，前端不再重复推断） */
function dotClass(entry) {
  if (!entry.enabled) return "";
  return HEALTH_CLASS[(entry.health || {}).level] || "";
}
function worstHealth(items) {
  let worst = null;
  for (const item of items) {
    const h = item && item.health;
    if (!h || !h.level) continue;
    if (!worst || (HEALTH_RANK[h.level] || 0) > (HEALTH_RANK[worst.level] || 0)) worst = h;
  }
  return worst;
}
function isLive(entry) {
  return !!(entry.lastActivityAt && serverNow() - entry.lastActivityAt < LIVE_WINDOW_MS
    && entry.state && entry.state.ok);
}

/* ---------------- 数据获取 ---------------- */
async function api(path, opts) {
  const resp = await fetch(path, opts);
  if (!resp.ok) throw new Error("HTTP " + resp.status);
  return resp.json();
}
async function pollOnce() {
  try {
    const st = await api("/api/status");
    S.offset = st.now - Date.now();
    S.status = st;
    if (st.version && LOADED_VERSION && st.version !== LOADED_VERSION) {
      location.reload();   // 页面过期（样式/脚本已更新）：自动刷新一次，避免看到旧排版
      return;
    }
    // nextDueIn 是轮询时刻的静态秒数；折算成服务器时间戳后每秒本地倒数
    S.dueAt = {};
    for (const inst of st.instances || []) {
      S.dueAt[inst.id] = st.now + (inst.nextDueIn || 0) * 1000;
    }
    S.lastDataTs = Date.now();
    $("#conn-banner").classList.add("hidden");
    renderAll();
    handleNotifications(st.alerts || []);
    maybeWizard(st);
  } catch (e) {
    $("#conn-banner").classList.remove("hidden");
    if (S.lastDataTs && Date.now() - S.lastDataTs > 10 * 60_000) location.reload();
  }
}
async function loadMeta() { S.meta = await api("/api/meta"); }
async function loadConfig() { S.config = await api("/api/config"); }

/* ---------------- 桌面通知 ---------------- */
function handleNotifications(alerts) {
  if (!alerts.length || !("Notification" in window)) return;
  if (Notification.permission !== "granted") return;
  for (const a of alerts) {
    if (S.seenAlerts.has(a.id)) continue;
    S.seenAlerts.add(a.id);
    if (S.seenAlerts.size > 200) {           // 有上限的 LRU，长驻页面不会无限增长
      const oldest = S.seenAlerts.values().next().value;
      S.seenAlerts.delete(oldest);
    }
    try {
      const title = a.label
        ? `🟠 ${a.label}`
        : (a.level === "crit" ? "🔴 额度接近上限" : "🟠 额度警告");
      new Notification(title, { body: a.message, tag: a.id });
    } catch (e) { /* 忽略 */ }
  }
}

/* ---------------- 同来源聚合 ---------------- */
function sumNumbers(values) {
  return values.every((v) => v != null) ? values.reduce((a, b) => a + Number(b || 0), 0) : undefined;
}

function aggregateWindowStates(states, includeExhausted = false) {
  const grouped = new Map();
  /* 先按实例（SCNet 的每个账号是一个实例）应用“分母只算有余量套餐包”的口径，
     再跨实例合并。若先合并再过滤，账号 A 全部耗尽、账号 B 有余额时，A 的 100%
     会被当成历史包丢掉，整卡显示成 B 的 0%（2026-12-14 实测）。
     服务端 sources.percent_pool 也是按实例计算的，两处口径必须一致。

     SCNet 免费额度卡是例外：它的卡片要逐模型显示每个包的剩余/耗尽状态，
     所以传 includeExhausted=true，保留已耗尽的 GLM 行；百分比分母仍由
     scnetParts/scnetTotalRemaining 按"剩余 > 0"汇总，不会把历史包算进总量。 */
  for (const st of states) {
    const windows = st.windows || [];
    const active = windows.filter((w) => !w.packageExhausted);
    const pool = includeExhausted ? windows : (active.length ? active : windows);
    for (const win of pool) {
      const identity = includeExhausted
        ? `|${win.packageId || win.model || win.label || ""}` : "";
      const key = `${win.key || win.label}|${win.unit || ""}${identity}`;
      grouped.set(key, [...(grouped.get(key) || []), win]);
    }
  }
  return [...grouped.values()].map((items) => {
    const base = { ...items[0] };
    const used = sumNumbers(items.map((w) => w.used));
    const limit = sumNumbers(items.map((w) => w.limit));
    const remaining = sumNumbers(items.map((w) => w.remaining));
    if (used !== undefined) base.used = used;
    if (limit !== undefined) base.limit = limit;
    if (remaining !== undefined) base.remaining = remaining;
    if (used !== undefined && limit) {
      base.percent = used / limit * 100;
    } else {
      const percents = items.map((w) => w.percent).filter((v) => v != null);
      if (percents.length === items.length) base.percent = percents.reduce((a, b) => a + b, 0) / percents.length;
    }
    /* 输出窗口的标记只表示“合并后的整卡全部耗尽”；混合账号不能沿用 items[0] 的标记 */
    if (items.every((w) => w.packageExhausted)) base.packageExhausted = true;
    else delete base.packageExhausted;
    for (const field of ["resetAt", "subscribeAt", "lastActivityAt", "fetchedAt"]) {
      const values = items.map((w) => w[field]).filter((v) => v != null);
      if (values.length) base[field] = Math.min(...values);
    }
    if (items.every((w) => w.alertable === false)) base.alertable = false;
    if (items.some((w) => w.estimated)) base.estimated = true;
    for (const field of ("currentDayTokens", "peakDailyTokens", "referenceDays")) {
      const values = sumNumbers(items.map((w) => w[field]));
      if (values !== undefined) base[field] = values;
    }
    const codePercents = items.map((w) => w.codePercent).filter((v) => v != null);
    if (codePercents.length === items.length) {
      base.codePercent = codePercents.reduce((a, b) => a + b, 0) / codePercents.length;
    }
    return base;
  });
}

function aggregateUsageStates(states) {
  const grouped = new Map();
  for (const st of states) {
    for (const usage of st.usages || []) {
      const key = usage.model || usage.label || "unknown";
      grouped.set(key, [...(grouped.get(key) || []), usage]);
    }
  }
  return [...grouped.entries()].map(([model, items]) => {
    const base = { ...items[0], model };
    const tokenFields = ["tokens", "inputTokens", "outputTokens", "cacheReadTokens", "cacheCreationTokens",
      "requests", "successfulRequests", "rateLimitedRequests", "failedRequests",
      "currentDayTokens", "peakDailyTokens"];
    for (const field of tokenFields) {
      const value = sumNumbers(items.map((u) => u[field]));
      if (value !== undefined) base[field] = value;
    }
    const equivalent = sumNumbers(items.map((u) => Number(u.equivalentCostUsd || 0)));
    if (equivalent !== undefined) base.equivalentCostUsd = String(equivalent);
    for (const field of ("firstObservedAt", "lastObservedAt")) {
      const values = items.map((u) => u[field]).filter((v) => v != null);
      if (values.length) base[field] = field === "lastObservedAt" ? Math.max(...values) : Math.min(...values);
    }
    return base;
  }).sort((a, b) => (b.tokens || sumTokenFields(b) || 0) - (a.tokens || sumTokenFields(a) || 0));
}

function sumTokenFields(usage) {
  return (usage.inputTokens || 0) + (usage.outputTokens || 0) +
    (usage.cacheReadTokens || 0) + (usage.cacheCreationTokens || 0);
}

function aggregateBalanceStates(states) {
  const grouped = new Map();
  for (const st of states) {
    for (const bal of st.balances || []) {
      const key = `${bal.label}|${bal.currency || ""}`;
      grouped.set(key, [...(grouped.get(key) || []), bal]);
    }
  }
  return [...grouped.values()].map((items) => {
    const base = { ...items[0] };
    const amount = sumNumbers(items.map((b) => b.amount));
    if (amount !== undefined) base.amount = amount;
    const detailMap = new Map();
    for (const bal of items) {
      for (const d of bal.detail || []) {
        detailMap.set(d.label, (detailMap.get(d.label) || 0) + Number(d.amount || 0));
      }
    }
    base.detail = [...detailMap.entries()].map(([label, value]) => ({ label, amount: value }));
    return base;
  });
}

/* 窗口周期（分钟）：用于把额度窗口按"最短周期在前"排序 —— 环形主图取最短周期，
 * 下方条形 bar 依次展示更长周期，避免按用量百分比排序把顺序打乱。 */
const PERIOD_BY_KEY = {
  five_hour: 300, hourly: 60, daily: 1440, observed_peak: 1440,
  weekly: 10080, monthly: 43200, monthly_total: 43200, member_cycle: 43200,
};

function periodMinutes(w) {
  if (!w) return 999999;
  if (w.periodMinutes != null && isFinite(Number(w.periodMinutes))) return Number(w.periodMinutes);
  const byKey = PERIOD_BY_KEY[w.key];
  if (byKey) return byKey;
  const label = String(w.label || "");
  let m;
  if ((m = label.match(/(\d+(?:\.\d+)?)\s*分钟/))) return Number(m[1]);
  if ((m = label.match(/(\d+(?:\.\d+)?)\s*小时/))) return Number(m[1]) * 60;
  if ((m = label.match(/(\d+(?:\.\d+)?)\s*天/))) return Number(m[1]) * 1440;
  if (/每周|周额度|7\s*天/.test(label)) return 10080;
  if (/每月|月度|一个?月|MCP 调用/.test(label)) return 43200;
  if (/每日|每天|当日|今日/.test(label)) return 1440;
  // 无周期语义的窗口（如限时活动额度）：用 订阅→重置 的跨度近似窗口长度
  if (w.subscribeAt && w.resetAt && w.resetAt > w.subscribeAt) {
    return Math.round((w.resetAt - w.subscribeAt) / 60000);
  }
  return 999999;   // 未知周期排到最后，不抢主图
}

/* 只有 SCNet 两张卡按设计把多个实例合并显示；其余来源（OpenCode Go、Kimi、
   volc 等）每个实例是独立账号/订阅，未来接入第二把 API Key 时按实例各自成卡。
   把 100% + 0% 算成 50% 会掩盖已耗尽的 Key（2026-12-23 OpenCode Go 实测）。 */
const MERGED_CARD_TYPES = { scnet: true, scnet_token_plan: true };

function cardKeyOf(entry) {
  return MERGED_CARD_TYPES[entry.type] ? entry.type : entry.id;
}

function groupInstances(entries) {
  const groups = new Map();
  for (const entry of entries) {
    if (!entry.configured || !entry.state) continue;
    const key = cardKeyOf(entry);
    groups.set(key, [...(groups.get(key) || []), entry]);
  }
  return [...groups.entries()].map(([key, items]) => {
    const type = items[0].type;
    const states = items.map((i) => i.state).filter(Boolean);
    const statusRank = { ok: 0, stale: 1, partial: 2, rate_limited: 2, blocked: 3, auth_error: 4, error: 5 };
    const state = { ...states.find((s) => s.ok) || states[0] };
    state.windows = aggregateWindowStates(states, type === "scnet" && !tabletLayout())
      .sort((a, b) => periodMinutes(a) - periodMinutes(b));   // 最短周期在前
    state.usages = aggregateUsageStates(states);
    state.balances = aggregateBalanceStates(states);
    state.fetchedAt = Math.max(...states.map((s) => s.fetchedAt || 0)) || undefined;
    state.latencyMs = Math.round(states.reduce((a, s) => a + (s.latencyMs || 0), 0) / states.length);
    state.ok = states.some((s) => s.ok);
    if (state.ok && !states.every((s) => s.ok)) {
      state.status = "partial";
    } else {
      state.status = states.map((s) => s.status || "error")
        .sort((a, b) => (statusRank[b] || 9) - (statusRank[a] || 9))[0];
    }
    if (!state.ok) state.error = states.map((s) => s.error).filter(Boolean).join("；") || state.error;
    return {
      id: key, type, name: items[0].name, group: items[0].group,
      enabled: true, configured: true, state,
      health: worstHealth(items),
      instanceIds: items.map((i) => i.id), instanceCount: items.length,
      interval: Math.min(...items.map((i) => i.interval || 300)),
      lastActivityAt: Math.max(...items.map((i) => i.lastActivityAt || 0)) || null,
      nextDueIn: Math.min(...items.map((i) => i.nextDueIn || 0)),
    };
  });
}

/* ---------------- 排序 ---------------- */
function orderedInstances(instances) {
  const list = instances.slice();
  const order = (S.config && S.config.manual_order) || S.status.settings.manualOrder || [];
  const rank = (entry) => {
    const direct = order.indexOf(entry.id);
    if (direct !== -1) return direct;
    const member = (entry.instanceIds || [entry.id])
      .map((id) => order.indexOf(id)).filter((i) => i !== -1);
    return member.length ? Math.min(...member) : 999;
  };
  if (S.status.settings.ordering === "manual") {
    return list.sort((a, b) => rank(a) - rank(b));
  }
  /* "最近使用"排序：有调用时间的按时间倒序；从未调用过的排在后面（按配置顺序）。
     近期活跃（10 分钟内）自然排最前，不需要单独加权。 */
  return list.sort((a, b) => {
    const ta = a.lastActivityAt || 0, tb = b.lastActivityAt || 0;
    if (ta && tb && ta !== tb) return tb - ta;
    if (ta && !tb) return -1;
    if (!ta && tb) return 1;
    return rank(a) - rank(b);
  });
}

/* 聚合卡成员固定按"最近一次调用"倒序（从未调用的排最后、保持原相对顺序）。
   与全局排序设置无关——用户要求聚合卡内始终按最近调用时间排。
   装饰索引保证排序稳定（不依赖 ES2019 stable sort，兼容 Safari 12）。 */
function sortAggMembers(list) {
  return list.map((m, i) => [m, i]).sort((a, b) => {
    const ta = a[0].lastActivityAt || 0, tb = b[0].lastActivityAt || 0;
    if (ta !== tb) return tb - ta;
    return a[1] - b[1];
  }).map((pair) => pair[0]);
}

/* ---------------- 渲染总入口 ---------------- */
function renderAll() {
  applyTheme();
  renderSummary();
  // 仅仪表盘随轮询实时刷新；其他页签在 switchTab 时渲染，避免打断输入
  if (S.tab === "dashboard") renderDashboard();
}
function deviceTheme() {
  // 只认两个合法取值：脏值（本机开关被外部写坏）一律当"没设"，回落到服务端主题。
  // 否则 localStorage 里存进一个字符串 "null"，dataset.theme 就变成 "null"，
  // 所有 [data-theme=...] 变量都不匹配，整页样式直接崩掉。
  try {
    const value = localStorage.getItem(THEME_LS_KEY);
    return value === "dark" || value === "eink" ? value : null;
  } catch (e) { return null; }
}
/* 优先级：URL ?theme= > 本机开关（localStorage）> 服务端设置 */
function currentTheme() {
  return THEME_OVERRIDE || deviceTheme() || (S.status && S.status.settings.theme)
    || (S.config && S.config.theme) || "dark";
}
function isEinkTheme() { return currentTheme() === "eink"; }
function applyTheme() {
  document.documentElement.dataset.theme = currentTheme();
  // 顶栏开关与当前主题（URL 覆盖 / 本机开关 / 服务端设置）保持同步；
  // 设置页保存后本机覆盖被清掉，这里也会跟着更新文案。
  syncThemeSwitch();
}

function renderSummary() {
  /* 顶栏只留"状态类"摘要：近期活跃 / 接近上限 / 异常。
     "最高窗口"与"今日消耗"已从顶栏移除（2026-12-01 用户指令，适用所有分辨率）：
     这两个数在各自卡片里都已经有（窗口百分比在环与 bar 上，消耗在钱包块下方），
     顶栏再挂一份只是重复信息，还白占一行横向空间。 */
  const chips = [];
  let liveCount = 0, errCount = 0;
  for (const inst of S.status.instances) {
    if (!inst.enabled) continue;
    if (isLive(inst)) liveCount++;
    if (inst.configured && (inst.health || {}).level === "err") errCount++;
  }
  const critCount = (S.status.alerts || []).filter((a) => a.level === "crit").length;
  if (liveCount) chips.push(`<span class="chip" style="border-color:var(--accent)"><b style="color:var(--accent)">● ${liveCount}</b> 近期活跃</span>`);
  if (critCount) chips.push(`<span class="chip crit"><b>${critCount}</b> 接近上限</span>`);
  if (errCount) chips.push(`<span class="chip warn"><b>${errCount}</b> 异常</span>`);
  $("#summary-chips").innerHTML = chips.join("");
}

/* ================= 仪表盘（自适应一屏网格） ================= */
/* 通知栏：固定一行高度，多条告警在行内上下滚动；额度恢复后由服务端清除对应条目 */
function alertStripHtml(a) {
  const label = a.label || (a.level === "crit" ? "接近上限" : "警告");
  return `<div class="alert-strip ${esc(a.level || "")}">` +
    `<b class="alert-lv">${esc(label)}</b>` +
    `<span class="alert-msg" title="${esc(a.message)}">${esc(a.message)}</span>` +
    `<span class="alert-ts muted">${fmtAgo(a.ts)}</span></div>`;
}

function applyAlertOffset(animate) {
  const track = $("#dash-alerts .alert-track");
  if (!track || !track.children.length) return;
  const n = track.children.length;
  if (S.alertIndex >= n) S.alertIndex = 0;
  const h = track.children[0].offsetHeight;
  if (!animate) track.style.transition = "none";
  track.style.transform = `translateY(${-S.alertIndex * h}px)`;
  if (!animate) requestAnimationFrame(() => { track.style.transition = ""; });
}

function renderAlerts() {
  const box = $("#dash-alerts");
  if (!box || !S.status) return;
  const list = S.status.alerts || [];
  const sig = list.map((a) => a.id).join("|");
  if (!list.length) {
    S.alertSig = null;
    S.alertIndex = 0;
    box.classList.add("hidden");
    box.innerHTML = "";
    return;
  }
  box.classList.remove("hidden");
  if (sig !== S.alertSig) {           // 告警集合变化才重建 DOM，避免打断滚动
    S.alertSig = sig;
    if (S.alertIndex >= list.length) S.alertIndex = 0;
    box.innerHTML = `<div class="alert-track">${list.map(alertStripHtml).join("")}</div>`;
    applyAlertOffset(false);          // 重建时不播放入场动画
  }
}

function advanceAlert() {
  const list = (S.status && S.status.alerts) || [];
  if (list.length < 2) return;
  S.alertIndex = (S.alertIndex + 1) % list.length;
  applyAlertOffset(true);
}

/* iPad mini 2 横屏版式（1024×768，含 Safari 上下工具栏的 ~679 高）：
   4 列 × 2 行瓦片，卡片更高、字号更大；
   其它分辨率维持原逻辑不动。 */
function tabletLayout() {
  const w = window.innerWidth, h = window.innerHeight;
  return w >= 1000 && w <= 1080 && w > h && h >= 560;
}
/* 1080p 桌面短屏档（Edge 150% = 1280×720，与 CSS 的 max-height:780px 同口径）：
   NVIDIA 4 列窄卡放不下"每模型两行"的桌面探测表，改用与 iPad 相同的
   reach-compact-table（模型名一行 + 指标一行），字号/行距由 CSS 短屏档给出。 */
function shortDesktopLayout() {
  return typeof window.matchMedia === "function"
    && window.matchMedia("(min-width: 1081px) and (max-height: 780px)").matches;
}

function dashboardGridPlan(count) {
  if (tabletLayout()) {
    const columns = Math.min(2, count);
    const rows = Math.max(1, Math.ceil(Math.min(count, 4) / columns));
    return { columns, rows, blank: Math.max(0, columns * rows - Math.min(count, 4)) };
  }
  /* 只保留两套版式：iPad mini 横屏（tabletLayout）与桌面最高分辨率（4 列） */
  /* 卡片数上限：iPad 4 张、桌面 8 张（超出收进"其它来源"聚合卡），
     故查表只需 1–8；表里没有的按 4 列兜底。 */
  const ideal = { 1: 1, 2: 2, 3: 3, 4: 2, 5: 3, 6: 3, 7: 4, 8: 4 }[count] || 4;
  const columns = Math.max(1, Math.min(count, Math.min(ideal, 4)));
  const rows = Math.max(1, Math.ceil(count / columns));
  const blank = Math.max(0, columns * rows - count);
  return { columns, rows, blank };
}

function cardSignature(inst) {
  if (inst.type === "__aggregate") {
    return "agg:" + (S.aggExpanded ? "x:" : "") + (inst.members || []).map(cardSignature).join("|");
  }
  const st = inst.state || {};
  return JSON.stringify({
    name: inst.name, group: inst.group,
    ok: st.ok, status: st.status, err: st.error, fetched: st.fetchedAt,
    windows: st.windows, balances: st.balances, usages: st.usages,
    extras: st.extras, bills: st.bills, quality: st.quality, refresh: st.refresh,
    live: isLive(inst), last: inst.lastActivityAt, health: inst.health,
    count: inst.instanceCount,
  });
}

function readAggPromotedId() {
  try {
    const value = sessionStorage.getItem(AGG_PROMOTED_KEY);
    return value || null;
  } catch (e) { return null; }
}
function setAggPromotedId(id) {
  S.aggPromotedId = id || null;
  try {
    if (S.aggPromotedId) sessionStorage.setItem(AGG_PROMOTED_KEY, S.aggPromotedId);
    else sessionStorage.removeItem(AGG_PROMOTED_KEY);
  } catch (e) { /* 存储不可用（隐私模式等）时只保留内存状态 */ }
}
function mainCardLimit() {
  return tabletLayout() ? 3 : 7;
}
function aggregateGroup(members) {
  return {
    id: "__aggregate", type: "__aggregate", name: "其它来源", group: "plan",
    instanceIds: members.map((g) => (g.instanceIds || [g.id])[0]),
    members,
  };
}
/* 聚合区拆分：桌面 7 主卡 + 聚合、iPad 3 主卡 + 聚合（阈值 8 / 4 组）。
   若用户点了聚合卡里的某个来源（promotedId），让它占据最后一张主卡的位置，
   原最后一张主卡按最近调用顺序回到聚合卡；来源自然进入主卡/消失时清空选择。 */
function dashboardGroups(ordered, limit, promotedId, expanded, fxOutId, maxRows) {
  const out = { groups: ordered, promotedId: null, expanded: Boolean(expanded) };
  if (ordered.length <= limit + 1) return out;
  let promoted = null;
  if (promotedId) {
    const at = ordered.findIndex((g) => g.id === promotedId);
    if (at >= limit) promoted = ordered[at];
  }
  if (promoted) {
    const rest = ordered.filter((g) => g.id !== promoted.id);
    const sortedAgg = sortAggMembers(rest.slice(limit - 1));
    if (fxOutId && !out.expanded) {
      const outIndex = sortedAgg.findIndex((m) => m.id === fxOutId);
      if (outIndex >= maxRows) out.expanded = true;   // 换出的卡片被折叠时展开，保证看得见
    }
    out.groups = rest.slice(0, limit - 1).concat([promoted, aggregateGroup(sortedAgg)]);
    out.promotedId = promoted.id;
  } else {
    out.groups = ordered.slice(0, limit).concat(
      [aggregateGroup(sortAggMembers(ordered.slice(limit)))]);
  }
  return out;
}
function applyAggSwapFx(root) {
  const fx = S.aggSwapFx;
  if (!fx) return;
  if (Date.now() >= fx.until) { S.aggSwapFx = null; return; }
  const card = root.querySelector(`.card[data-inst="${CSS.escape(fx.inId)}"]`);
  const agg = root.querySelector('.card[data-inst="__aggregate"]');
  if (card && !card.classList.contains("swap-in")) card.classList.add("swap-in");
  if (agg && !agg.classList.contains("swap-pulse")) agg.classList.add("swap-pulse");
  if (!fx.outId || !agg) return;
  const row = agg.querySelector(`.agg-row[data-agg-member="${CSS.escape(fx.outId)}"]`);
  if (!row || row.classList.contains("swap-out")) return;
  row.classList.add("swap-out");
  const list = agg.querySelector(".agg-list");
  if (list && list.scrollHeight > list.clientHeight) {
    const rr = row.getBoundingClientRect();
    const lr = list.getBoundingClientRect();
    if (rr.top < lr.top) list.scrollTop -= (lr.top - rr.top) + 4;
    else if (rr.bottom > lr.bottom) list.scrollTop += (rr.bottom - lr.bottom) + 4;
  }
}
let aggFxSeq = 0;
let aggFxTimer = null;
function promoteAggregateSource(id) {
  if (!id) return;
  const mainCards = $$("#dash-groups .card[data-inst]")
    .filter((c) => c.dataset.inst !== "__aggregate");
  const outId = mainCards.length ? mainCards[mainCards.length - 1].dataset.inst : null;
  setAggPromotedId(id);
  aggFxSeq += 1;
  S.aggSwapFx = { inId: id, outId, token: aggFxSeq, until: Date.now() + AGG_SWAP_FX_MS };
  renderDashboard();
  const token = aggFxSeq;
  if (aggFxTimer) clearTimeout(aggFxTimer);
  aggFxTimer = setTimeout(() => {
    if (!S.aggSwapFx || S.aggSwapFx.token !== token) return;
    S.aggSwapFx = null;
    $$("#dash-groups .swap-in, #dash-groups .swap-pulse, #dash-groups .agg-row.swap-out")
      .forEach((el) => el.classList.remove("swap-in", "swap-pulse", "swap-out"));
  }, AGG_SWAP_FX_MS + 80);
}

function renderDashboard() {
  const root = $("#dash-groups");
  renderAlerts();

  const enabled = S.status.instances.filter((i) => i.enabled);
  let groups = orderedInstances(groupInstances(enabled));
  /* iPad 版一屏 4 张（3 主卡 + 聚合）；桌面版上限 8 张（7 主卡 + 聚合）。
     聚合卡里的来源可点名称换入最后一张主卡，原最后一张主卡回到聚合卡。 */
  const swapFx = S.aggSwapFx;
  const split = dashboardGroups(groups, mainCardLimit(), S.aggPromotedId,
    S.aggExpanded, swapFx && swapFx.outId, aggMaxRows());
  groups = split.groups;
  if (split.expanded !== S.aggExpanded) S.aggExpanded = split.expanded;
  if ((split.promotedId || null) !== (S.aggPromotedId || null)) setAggPromotedId(split.promotedId);
  const pending = enabled.filter((i) => !i.configured);
  const count = groups.length;
  const plan = dashboardGridPlan(Math.max(1, count));
  const featuredIndex = count ? Math.max(0, groups.findIndex((g) => isLive(g))) : 0;
  const spans = Array(count).fill(1);
  if (plan.blank > 0 && count) spans[featuredIndex] += plan.blank;
  const density = plan.rows >= 3 || window.innerHeight < 700 ? "compact" : "";
  const shortDesktop = shortDesktopLayout();
  const disabled = S.status.instances.filter((i) => !i.enabled);
  const cards = groups.map((inst, index) =>
    inst.type === "__aggregate"
      ? aggregateCardHtml(inst)
      : cardHtml(inst, { featured: index === featuredIndex && plan.blank > 0,
          span: spans[index], compact: density === "compact", tablet: tabletLayout(),
          shortDesktop }));
  const sigs = groups.map(cardSignature);
  /* 版式/顺序/待配置行不变时，只替换数据真正变化的卡片，避免每 60s 整块重建 DOM */
  const shellSig = JSON.stringify({
    cols: plan.columns, rows: plan.rows, density, featuredIndex, spans,
    ids: groups.map((g) => g.id), promoted: S.aggPromotedId,
    tablet: tabletLayout(), shortDesktop,
    ordering: S.status.settings.ordering,
    pending: pending.map((i) => [i.id, i.name, i.group]),
    disabled: disabled.map((i) => [i.id, i.name]),
  });

  if (root.dataset.shellSig === shellSig) {
    groups.forEach((inst, index) => {
      const old = root.querySelector(`.card[data-inst="${CSS.escape(inst.id)}"]`);
      if (old && old.dataset.sig === sigs[index]) return;
      const holder = document.createElement("template");
      holder.innerHTML = cards[index];
      const next = holder.content.firstElementChild;
      next.dataset.sig = sigs[index];
      if (old) old.replaceWith(next);
      else {
        const grid = root.querySelector(".dash-grid");
        if (grid) grid.appendChild(next);
      }
    });
  } else {
    let html;
    if (count) {
      html = `<div class="dash-grid ${density}" style="--cols:${plan.columns};--rows:${plan.rows}">` +
        cards.join("") + "</div>";
    } else {
      html = '<div class="empty-dashboard">暂无已配置来源，请先在设置页完成配置。</div>';
    }
    if (pending.length) {
      html += `<div class="pending-line"><span>待配置</span>${pending.slice(0, 3).map((inst) => `<button class="setup-item" data-open-settings="${esc(inst.id)}">${esc(inst.name)}<small>${inst.group === "api" ? "API" : "Plan"}</small></button>`).join("")}${pending.length > 3 ? `<span>另 ${pending.length - 3} 项</span>` : ""}</div>`;
    }
    if (disabled.length) {
      html += `<div class="disabled-line">已停用：${disabled.map((d) => esc(d.name)).join("、")}</div>`;
    }
    root.innerHTML = html;
    root.dataset.shellSig = shellSig;
    groups.forEach((inst, index) => {
      const el = root.querySelector(`.card[data-inst="${CSS.escape(inst.id)}"]`);
      if (el) el.dataset.sig = sigs[index];
    });
  }
  syncWinColumns(root);
  bindCardEvents(root);
  applyAggSwapFx(root);
  refreshCountdowns(root);
}

function displayOf(st) {
  return ((st || {}).extras || {}).display || {};
}

/* SCNet 免费额度：A/B 账号每天各领一批 token，分母会滚动增长，百分比没有
   可比性。前端把两个账号（以及同一账号的多个模型包）合并成一个剩余总量，
   单位固定为 tokens；明细行只给每个模型包的剩余量，不再画百分比条。 */
function scnetTotalRemaining(st) {
  let total = 0;
  let seen = false;
  for (const w of (st || {}).windows || []) {
    if (w.unit && w.unit !== "tokens") continue;
    if (w.remaining == null) continue;
    const v = Number(w.remaining);
    if (!Number.isFinite(v)) continue;
    total += v;
    seen = true;
  }
  return seen ? total : null;
}

function scnetPackageSummary(st) {
  const extras = (st && st.extras) || {};
  const packages = Array.isArray(extras.packages) ? extras.packages : [];
  const active = packages.filter((p) => Number(p && p.remainingTokens) > 0);
  if (!active.length) return "";
  const expiries = active
    .map((p) => Date.parse(String((p && p.expireTime) || "")))
    .filter((v) => Number.isFinite(v));
  const nearest = expiries.length ? Math.min.apply(null, expiries) : null;
  return `有效额度包 ${active.length} 个` +
    (nearest ? ` · 最近 ${fmtShortDay(nearest)} 到期` : "");
}

function scnetParts(st, instanceCount = 1) {
  const total = scnetTotalRemaining(st);
  if (total == null) return gaugeParts(st);
  const extras = (st && st.extras) || {};
  const account = String(extras.scnetAccount || "B").toUpperCase();
  const accountLabel = instanceCount > 1 ? "A+B 合并" : `账号 ${account}`;
  const rows = (st.windows || [])
    .filter((w) => (!w.unit || w.unit === "tokens") && w.remaining != null)
    .map((w) => {
      const model = w.model || w.label || "额度";
      const remaining = Number(w.remaining) || 0;
      const used = Number(w.used) || 0;
      const limit = w.limit != null ? Number(w.limit) : null;
      const rawPercent = w.percent != null ? Number(w.percent)
        : (limit ? used / limit * 100 : 0);
      const percent = Number.isFinite(rawPercent)
        ? Math.max(0, Math.min(100, rawPercent)) : 0;
      const exhausted = Boolean(w.packageExhausted) || remaining <= 0;
      const expire = w.resetAt
        ? `${fmtShortDay(w.resetAt)} ${w.expiryOnly ? "到期" : "重置"}` : "";
      const usage = limit != null
        ? `已用 ${fmtNum(used)} / 共 ${fmtNum(limit)} tokens`
        : `已用 ${fmtNum(used)} tokens`;
      const right = [exhausted ? "已耗尽" : "", expire].filter(Boolean).join(" · ");
      const title = `${model} · 剩余 ${fmtNum(remaining)} tokens · ${usage}` +
        (expire ? ` · ${expire}` : "") +
        (w.packageExhausted ? " · 当前包已耗尽" : "");
      return `<div class="win-mini scnet-mini${exhausted ? " exhausted" : ""}" title="${esc(title)}">` +
        `<span class="wm-label scnet-model-name">${esc(model)}</span>` +
        `<span class="wm-val scnet-remain">剩 ${fmtNum(remaining)}</span>` +
        `<div class="scnet-detail">` +
          `<div class="wm-bar scnet-bar"><div class="wm-fill ${gaugeClass(w, percent)}" ` +
            `style="width:${percent}%"></div></div>` +
          `<div class="scnet-sub"><span>${esc(usage)}</span>` +
            `<span>${esc(right)}</span></div>` +
        `</div>` +
      `</div>`;
    }).join("");
  const footnoteText = instanceCount > 1
    ? "多账号额度合并显示 · 额度包到期后失效"
    : scnetPackageSummary(st);
  const footnote = footnoteText
    ? `<div class="scnet-footnote">${esc(footnoteText)}</div>` : "";
  const zone = `<div class="gauge-zone scnet-zone">
    <div class="scnet-total">
      <span class="scnet-total-label">剩余总 token</span>
      <span class="scnet-total-value">${fmtNum(total)}<small> tokens</small></span>
      <span class="scnet-total-sub">${esc(accountLabel)} · 每日领取，额度滚动</span>
    </div>
  </div>`;
  return { zone, minis: rows + footnote };
}

function aggCoreValue(inst) {
  const st = inst.state || {};
  if (inst.type === "scnet") {
    const total = scnetTotalRemaining(st);
    if (total != null) return `剩 ${fmtNum(total)} tokens`;
  }
  const core = displayOf(st).coreValue || "—";
  /* 服务端的 coreValue 是"单实例"口径；同一 type 下多账号合并后（SCNet A/B），
     照抄某个成员会出现"主卡 69%、聚合行 100%"。有可告警百分比窗口且核心值
     本身是百分比形态时，按合并后的最紧窗口（与 health_of 同源）重算；
     余额（¥）、可达性（4/4）、账号状态（未开通）等非百分比核心值保持不变，
     "剩 X%"（阿里云用量 <1% 的展示）也保持服务端文案。 */
  if (!String(core).startsWith("已用 ")) return core;
  const percents = (st.windows || [])
    .filter((w) => w.alertable !== false && w.percent != null && w.percent !== "")
    .map((w) => Number(w.percent))
    .filter((v) => Number.isFinite(v));
  if (!percents.length) return core;
  return `已用 ${ringNumber(Math.max(...percents)).text}%`;
}

/* 聚合卡直出上限：按版式取值——iPad 2×2 一屏放下 6 行（3×2 网格）；
   桌面单列直出 6 行实测 395px，1080p 两行版式卡身只有 ~294px，溢出 97px，
   收为 4 行（294 = 4×61 + 3×gap 6 + 头部 20 预算内），其余进"展开"按钮。 */
function aggMaxRows() {
  return tabletLayout() ? 6 : 4;
}
function aggregateCardHtml(inst) {
  const members = inst.members || [];
  const expanded = Boolean(S.aggExpanded);
  const maxRows = aggMaxRows();
  const shown = expanded ? members : members.slice(0, maxRows);
  const rows = shown.map((m) => {
    const hb = ((m.state || {}).extras || {}).heartbeat || {};
    const diagId = (m.instanceIds || [m.id])[0];
    /* 三行：名称+核心值 / 成功率与延迟 / 上次调用 + 诊断（避免"上次调用"被截断） */
    const last = m.lastActivityAt ? `上次调用 ${fmtAgo(m.lastActivityAt)}` : "暂无调用记录";
    const quality = [hb.success24h != null ? `24h ${hb.success24h}%` : "",
      hb.avgLatencyMs != null ? `${fmtNum(hb.avgLatencyMs)}ms` : ""].filter(Boolean).join(" · ");
    const burn = (() => { const be = ((m.state || {}).extras || {}).burnEstimate;
      if (!be || be.perDay == null) return "";
      if (be.perDay === 0) return " · 无消耗";
      return ` · 日耗 ${be.currency === "CNY" ? "¥" : ""}${fmtAmount(be.perDay)}`; })();
    const metrics = quality + burn;
    /* 账号状态卡（未订阅/未配置）不展示成功率/延迟，也不该用「暂无数据」占位：
       它的核心值已经说明了状态，第二行留空（用不换行空格占位以保持行高，规则 150b）。 */
    const accountState = ["unsubscribed", "unconfigured"].includes((m.state || {}).status);
    const line2 = metrics || (accountState ? "\u00a0" : "暂无数据");
    const line2Title = metrics || (accountState ? "" : "暂无数据");
    return `<div class="agg-row" data-agg-member="${esc(m.id)}"><div class="agg-main">` +
      `<button class="agg-name" type="button" data-agg-pick="${esc(m.id)}" title="${esc(m.name)} · 点击换入主卡">${esc(m.name)}</button>` +
      `<b class="agg-val">${aggCoreValue(m)}</b></div>` +
      `<div class="agg-line2" title="${esc(line2Title)}">${esc(line2)}</div>` +
      `<div class="agg-line3"><span class="agg-last">${esc(last)}</span>` +
      `<button class="tag grp-plan agg-diag" data-refresh-one="${esc(diagId)}">更新</button></div></div>`;
  }).join("");
  const hidden = members.length - maxRows;
  const toggle = hidden > 0
    ? `<button class="agg-toggle" data-agg-toggle>${expanded ? "收起" : `展开其余 ${hidden} 个来源`}</button>`
    : "";
  return `<article class="card aggregate" data-inst="__aggregate" style="grid-column:span 1">
    <div class="card-head"><div class="card-title"><div class="name">其它来源</div>
      <div class="sub"><span class="sub-time">共 ${members.length} 个 · 点名称换入主卡</span></div></div></div>
    <div class="card-body"><div class="agg-list${expanded ? " expanded" : ""}${hidden > 0 ? " has-toggle" : ""}">${rows}</div>${toggle}</div>
  </article>`;
}

/* 条形行的三列（标签 / 百分比 / 重置）按本卡实际文字宽度定宽：
   - 同一张卡所有行共享同一列宽 → 条形左右缘与长度完全一致（跨行不错位）；
   - 列宽只取本卡最长文案（+2px 余量），不让 OpenKodo 每月的绝对日期把其它卡片条形也压窄；
   - 用真实渲染的克隆量宽度，字体/字号/Safari 12 的度量都与页面一致，不按 provider 特判。 */
function syncWinColumns(root) {
  $$(".card-secondary", root).forEach((sec) => {
    const rows = $$(".win-row .win-mini", sec);
    if (!rows.length) return;
    const probe = document.createElement("span");
    probe.style.cssText = "position:absolute;left:0;top:0;visibility:hidden;pointer-events:none;white-space:nowrap;flex:none;max-width:none;min-width:0;width:auto;";
    rows[0].appendChild(probe);
    const measure = (cls) => {
      probe.className = cls;
      let max = 0;
      rows.forEach((row) => {
        const el = row.querySelector("." + cls);
        probe.textContent = el ? (el.innerText || el.textContent || "").replace(/\s+/g, " ").trim() : "";
        // 用 offsetWidth（布局像素）而不是 getBoundingClientRect：
        // 100% 缩放映射下 #app 有 transform:scale(1.5)，bounding rect 会被放大 1.5 倍。
        const w = probe.offsetWidth;
        if (w > max) max = w;
      });
      return max;
    };
    const lw = measure("wm-label");
    const vw = measure("wm-val");
    const rw = measure("wm-reset");
    probe.remove();
    if (lw > 0) sec.style.setProperty("--wm-label-w", Math.ceil(lw + 2) + "px");
    if (vw > 0) sec.style.setProperty("--wm-val-w", Math.ceil(vw + 2) + "px");
    if (rw > 0) sec.style.setProperty("--wm-reset-w", Math.ceil(rw + 2) + "px");
  });
}

function cardHtml(inst, options = {}) {
  const st = inst.state;
  const dc = dotClass(inst);
  const live = isLive(inst);
  const cls = ["card", live || options.featured ? "featured" : "", dc === "crit" ? "crit" : ""]
    .filter(Boolean).join(" ");
  const memberIds = inst.instanceIds || [inst.id];
  let body = "";
  if (!st) {
    body = '<div class="card-note-empty">等待首次更新…</div>';
  } else if (!st.ok) {
    /* 未配置/无订阅是"账号状态"而不是故障：不给红色错误条，直接陈明原因 */
    const idle = st.status === "unconfigured" || st.status === "unsubscribed";
    const reason = esc(String((st.extras || {}).apiNotice || st.error || "数据获取失败").slice(0, 90));
    body = idle
      ? `<div class="card-note-empty">${reason}</div>`
      : `<div class="card-error">${reason}（服务会自动重试）<button class="linklike" data-diag="${esc(memberIds[0])}">查看诊断</button></div>`;
  } else {
    const parts = inst.type === "scnet"
      ? scnetParts(st, inst.instanceCount || 1)
      : gaugeParts(st, { skipDup: options.featured && options.compact, tablet: options.tablet });
    /* 智谱 GLM 卡：忙/闲时提示条统一放卡片底部（桌面与 iPad 一致），
       不占圆环上方空间，圆环顶与其他卡对齐。 */
    const peak = inst.type === "bigmodel_plan" ? glmPeakHtml() : "";
    body = `<div class="card-body">${parts.zone}<div class="card-secondary">${parts.minis}${walletHtml(st)}${providerDetailsHtml(st, inst, { tablet: options.tablet || options.shortDesktop })}</div>${peak}</div>`;
  }
  const snapshotStale = Boolean(st && (st.extras || {}).snapshotStale);
  const showStatus = snapshotStale || (st && st.status === "stale");
  const snapAgeMin = st && (st.extras || {}).snapshotAgeSeconds
    ? Math.round(st.extras.snapshotAgeSeconds / 60) : null;
  const statusTag = showStatus
    ? `<span class="tag status-stale" title="来源是客户端历史快照${snapAgeMin != null ? `，距今约 ${snapAgeMin} 分钟` : ""}；上方“更新”指本次读取时间">快照较旧</span>`
    : "";
  const countTag = inst.instanceCount > 1 && inst.type !== "scnet"
    ? `<span class="tag">×${inst.instanceCount}</span>` : "";
  const periodEnd = st && st.extras && st.extras.planPeriod && st.extras.planPeriod.endsAt;
  return `<article class="${cls}" style="grid-column:span ${options.span || 1}"
    data-inst="${esc(inst.id)}" data-type="${esc(inst.type)}" draggable="${S.status.settings.ordering === "manual"}">
    <div class="card-head">
      <div class="card-title">
        <div class="name" title="${esc(inst.name)}">${esc(inst.name)}</div>
        <div class="sub"><span class="dot ${dc}"></span>
          <span class="sub-time"><span class="upd-prefix">更新 </span><span data-ago-ts="${st ? st.fetchedAt : 0}">${st ? fmtAgo(st.fetchedAt) : "—"}</span></span>
          <span class="sub-time" data-nextpoll-i="${esc(memberIds.join(","))}"></span>
          <span class="tag grp-${inst.group === "api" ? "api" : "plan"}">${inst.group === "api" ? "API" : "Plan"}</span>
          ${st && st.refresh ? `<span class="tag rf-${esc(st.refresh.mode)}" title="上次刷新失败，沿用上次数；将自动重试">${st.refresh.mode === "retrying" ? "更新中" : "更新失败"}</span>` : ""}
          ${countTag}${statusTag}
        </div>
      </div>
    </div>
    ${rateLineHtml(st)}
    ${body}
    ${hbLineHtml(st, periodEnd)}
    <div class="card-foot">
      ${displayOf(st).trackActivity
    ? `<span class="activity-line">${inst.lastActivityAt
      ? `上次调用 <b data-ago-ts="${inst.lastActivityAt}">${fmtAgo(inst.lastActivityAt)}</b>`
      : "暂无调用记录"}</span>` : ""}
      <span class="foot-links">
        ${displayOf(st).hasProbe ? `<button class="linklike" title="对该来源发起一次真实推理探测（会产生少量 token）" data-probe="${esc(memberIds[0])}" data-probe-kind="${esc(inst.type)}">${esc(displayOf(st).probeLabel || "手动探测")}</button>` : ""}
        <button class="linklike" data-diag="${esc(memberIds[0])}">诊断</button>
        <button class="linklike" data-refresh-one="${esc(memberIds.join(","))}">立即更新</button>
      </span>
    </div>
  </article>`;
}

/* 环形仪表（主窗口）+ 侧信息 + 次要窗口行
 * 环内只放数字（整数百分比），窗口名等说明文字挪到环右侧，避免与圆环互相遮挡。 */
/* 环内数字格式：与 Kimi/OpenCode 等卡完全一致——只显示整数（无小数位）。
   返回 {text, value, decimals}；decimals 恒为 0，环侧文字沿用同一规则，
   保证"已用 + 剩 = 100"是整数意义上的严格互补。 */
function ringNumber(rawPercent) {
  const v = Math.max(0, Number(rawPercent) || 0);
  if (!Number.isFinite(v)) return { text: "—", value: 0, decimals: 0 };
  const rounded = Math.min(100, Math.round(v));
  return { text: String(rounded), value: rounded, decimals: 0 };
}

function roundPercentNull(rawPercent) {
  return rawPercent == null || !Number.isFinite(Number(rawPercent));
}

/* 倒计时文案：默认是额度周期重置“重置”；到期/失效类窗口（expiryOnly 或后端标
   resetLabel="到期"）显示“到期”。OpenKodo 的 monthly 窗口按 period_end 的月度
   周年推导下一次重置并标 resetLabel="重置"，年度到期信息保留在 resetTitle 里。 */
function resetLabelOf(w) {
  return w.resetLabel || (w.expiryOnly ? "到期" : "重置");
}
/* 所有窗口的重置时间统一为倒计时（"x天x时重置"），与其它卡片一致；
   精确日期时间在 resetTitleOf(w) 的悬浮提示里给出。 */
function resetTitleOf(w) {
  const note = w.resetEstimated ? "（约：官方未返回，按上次已知重置时间推算）" : "";
  if (w.resetTitle) return `${w.resetTitle}：${fmtFullDate(w.resetAt)} ${fmtClock(w.resetAt)}${note}`;
  return `重置倒计时${note}`;
}

function gaugeParts(st, opts = {}) {
  const wins = st.windows || [];
  if (!wins.length) return { zone: "", minis: "" };
  const w = wins[0];
  const hasPercent = w.percent != null && w.percent !== "" && Number.isFinite(Number(w.percent));
  const rawPercent = hasPercent ? Number(w.percent) : 0;
  const p = clamp(rawPercent, 0, 100);                // 只有弧长封顶，文字保留 108% 等真实超出值
  /* 环内数字最多两个阿拉伯数字（含小数位），否则会溢出圆环：
       <10  → 一位小数（"1.5"、"9.9"）
       ≥10  → 整数（"99"）
     环侧用同样的小数位，且数值取 100 − 环内值，保证两者相加正好 100。
     服务端的 w.remainingPercent（部分来源给的精确剩余值）刻意不取：
     它与环内取整后的已用量不相加为 100，混用会让环内外对不上。 */
  const ringFmt = ringNumber(rawPercent);
  const shownUsed = ringFmt.value;
  const shownRemain = Math.round((100 - shownUsed) * Math.pow(10, ringFmt.decimals))
    / Math.pow(10, ringFmt.decimals);
  const remainDecimals = ringFmt.decimals;
  const cls = gaugeClass(w, p || 0);
  const r = 34, c = 2 * Math.PI * r;
  const dash = (c * p / 100).toFixed(1);
  const observedPeak = w.key === "observed_peak" && w.alertable === false;
  const denomTxt = (!observedPeak && w.alertable !== false && w.remaining != null
      && w.limit != null && w.unit !== "%")
    ? ` <span class="rs-limit">· 共 ${fmtNum(w.limit)}</span>` : "";
  const remainTxt = observedPeak
    ? `今日 <b>${fmtCompact(w.currentDayTokens)}</b>${w.limit != null ? ` / ${fmtCompact(w.limit)}` : ""} tokens`
    : w.alertable === false
      ? `<span class="rs-estimate">低置信度估算 · 网页/CLI 精确值优先</span>`
      /* 侧栏与环内用同一小数位、数值互补（和 = 100）；credits 绝对值放 title，不占行宽 */
      : `<span class="rs-remain" title="${w.remaining != null ? `剩 ${fmtNum(w.remaining)} ${w.unit || ""}${w.limit != null ? ` · 共 ${fmtNum(w.limit)}` : ""}` : ""}">剩 <b>${shownRemain.toFixed(remainDecimals)}%</b></span>`;
  const reset = w.resetAt ? `<span class="rs-reset" title="${esc(resetTitleOf(w))}"><b data-cd="${w.resetAt}">${fmtDur(w.resetAt - serverNow())}</b>后${esc(resetLabelOf(w))}${w.resetEstimated ? "<i class=\"approx\">·约</i>" : ""}</span>` : "";
  const burn = burnHtml(w);
  /* 环侧固定最多三行：标题 / 剩余量 / 重置与燃速。第四行在 Chrome 会被 flex 压缩，
     Safari 12 则可能溢出圆环区并盖住下方条形图；空间不足时只省略燃速，保留重置时间。 */
  const meta = reset || burn
    ? `<span class="rs-meta${reset ? " has-reset" : ""}">${reset}${burn}</span>` : "";
  // 同模板统一字号：所有卡片的环内数字用同一档 28px。
  // "100%" 三字符在 28px 下实测 64.9 单位，距内径 68 只剩 3 单位，视觉上会贴住圆环，
  // 所以"100%"单独降到 26px（实测 60.3），其余保持 28px。
  const numFont = ringFmt.text === "100" ? 26 : 28;
  const baseY = (42 + numFont * 0.36).toFixed(1);
  const ringText = roundPercentNull(rawPercent) ? "—"
    : `<tspan class="ring-digits">${ringFmt.text}</tspan><tspan class="ring-pct">%</tspan>`;
  const usedText = roundPercentNull(rawPercent) ? "参考不足" : `已用 <b>${ringFmt.text}%</b>`;
  const zone = `<div class="gauge-zone">
      <svg class="ring" viewBox="0 0 84 84" role="img"
        aria-label="${esc(w.label)} ${roundPercentNull(rawPercent) ? "暂无参考百分比" : `已用 ${ringFmt.text}%，剩 ${shownRemain.toFixed(remainDecimals)}%`}">
        <circle class="ring-track" cx="42" cy="42" r="${r}"></circle>
        <circle class="ring-fill ${cls}" cx="42" cy="42" r="${r}"
          stroke-dasharray="${p > 0 ? dash + " " + (c - dash).toFixed(1) : "0 " + c.toFixed(1)}"
          transform="rotate(-90 42 42)"></circle>
        <text class="ring-num" x="42" y="${baseY}" text-anchor="middle"
          style="font-size:${numFont}px">${ringText}</text>
      </svg>
      <div class="ring-side">
        <div class="rs-head">
          <span class="rs-label" title="${esc(w.label)}">${esc(w.label)}</span>
          ${usedText ? `<span class="rs-used-pct">${usedText}</span>` : ""}
        </div>
        ${remainTxt ? `<span class="rs-main">${remainTxt}</span>`
          : `<span class="rs-main">${usedText}</span>`}
        ${meta}
      </div>
    </div>`;
  /* 高分辨率页面：把主窗口（最短周期）也复刻成一条 bar，与长周期并排，直观对比。
     compact 下的宽幅主力卡除外——183px 卡片装不下"dup bar + 7天 + 月度 + 网页精确值"四行，
     月度精确值是硬需求，圆环本身已承担 5 小时对比；非 compact（大屏）两者都有。 */
  const hiRes = window.innerWidth >= 1000 && window.innerHeight >= 700;
  const dupMain = hiRes && !opts.skipDup && !observedPeak && w.alertable !== false;
  const miniList = dupMain ? [w, ...wins.slice(1, 3)] : wins.slice(1, 4);
  const minis = miniList.map(winMiniHtml).join("") + periodEndFootnoteHtml(st);
  return { zone, minis };
}

/* 套餐到期续费日（period_end）不是月度额度重置时间：单独一行放在条形区下方，
   不再占用「每月」条形行的重置列（年付的 "364天…到期" 信息仍可见、仍实时倒计时）。 */
function periodEndFootnoteHtml(st) {
  const extras = (st && st.extras) || {};
  const at = Number(extras.periodEnd) || 0;
  if (!at) return "";
  const title = `套餐到期续费日（官方 period_end，计费周期结束/续费日；不是月度额度重置时间）：${fmtFullDate(at)} ${fmtClock(at)}`;
  return `<div class="win-footnote" title="${esc(title)}">套餐到期续费日 ${fmtFullDate(at)} · <b data-cd="${at}">${fmtDur(at - serverNow())}</b>后到期</div>`;
}

function burnHtml(w) {
  if (w.burnRatePerHour == null) return "";
  /* 环侧第三行可用宽度：桌面 10px 约 177px、iPad 档 15px 约 263px。
     最坏组合（四位燃速 + 5 小时内的预计用尽）必须整行放下，否则会被 ellipsis 吃掉尾部
     （2026-12-01 审计实测旧文案 197.7px > 177px，MiniMax 卡被裁 6px）。
     因此用 "百分点/时" + "· HH:MM 用尽" 的紧凑写法；完整原文放 title 兜底。 */
  const rate = w.unit === "%"
    ? `近期 +${w.burnRatePerHour.toFixed(1)} 百分点/时`
    : `近期 +${fmtNum(w.burnRatePerHour)} ${w.unit || ""}/小时`;
  let eta = "";
  const in5h = w.etaExhaustAt && w.etaExhaustAt - serverNow() <= 5 * 3600_000;
  if (in5h) {
    const when = w.etaExhaustAt - serverNow() < 24 * 3600_000
      ? fmtClock(w.etaExhaustAt) : fmtShortDay(w.etaExhaustAt);
    eta = ` · ${when} 用尽`;
  }
  const hint = w.etaExhaustBeforeReset === false
    ? `按当前平均燃速推算；${resetLabelOf(w)}点早于用尽点，届时${w.resetLabel ? "进入新计费周期" : "额度会先重置"}`
    : "按近几小时平均燃速推算";
  return `<span class="rs-burn" title="${esc(rate + eta)} · ${hint}">${esc(rate)}${eta}</span>`;
}

/* 次要窗口紧凑行。
   `shortLabel`（如"本月"）用于左侧定宽标签列：4em 放不下"本月额度"，会被省略号截断；
   完整名称仍保留在 title 里。
   非百分比单位（如千问的 credits）在条形图下方补一行"已用 / 总量"明细，
   否则"credits/小时"这类数字对用户没有参照。 */
function winMiniHtml(w) {
  const p = clamp(w.percent || 0, 0, 100);
  const label = w.shortLabel || w.label;
  const hint = w.estimated
    ? "本行是按更长周期折算的估算值（非官方精确值）"
    : "更长周期额度；环形主图永远取最短周期";
  /* 2026-12-01 用户指令：明细行从火山方舟（AFP）卡摘除，其余卡维持现状不动。 */
  const showAmount = w.unit && w.unit !== "%" && w.unit !== "AFP" && w.limit != null
    && (w.used != null || w.remaining != null);
  /* 单位语义（如 SCNet 的 1 Credit = 1000 tokens）只在悬浮提示里补充，
     不占行宽——金额行必须能整行放下，窄卡片上不允许出现省略号。 */
  const amountTitle = showAmount
    ? `已用 ${w.used != null ? fmtNum(w.used) : "—"} / 共 ${fmtNum(w.limit)} ${w.unit || ""}`
      + (w.quotaSemantics ? `；${w.quotaSemantics}` : "")
    : "";
  const amountRow = showAmount
    ? `<span class="wm-amount" title="${esc(amountTitle)}">已用 ${w.used != null ? fmtNum(w.used) : "—"}`
      + ` / 共 ${fmtNum(w.limit)} ${esc(w.unit || "")}</span>`
    : "";
  const resetTitle = w.resetAt ? resetTitleOf(w) : "";
  /* 重置时间留在条形的同一行右侧（不放到下一行），所有窗口统一用
     "x天x时重置" 倒计时（精确日期时间在 title 悬浮提示）；
     没有重置时间的行渲染空占位，保持同一卡各行条形宽度/左右缘一致。 */
  const resetHtml = w.resetAt
    ? `<span class="wm-reset" title="${esc(resetTitle)}">${w.resetEstimated ? "约" : ""}<b data-cd="${w.resetAt}">${fmtDur(w.resetAt - serverNow())}</b>${esc(resetLabelOf(w))}</span>`
    : `<span class="wm-reset" title=""></span>`;
  return `<div class="win-row${showAmount ? " with-amount" : ""}">
    <div class="win-mini" title="${esc(w.label)}。${hint}${w.codePercent != null ? `；Kimi Code 占月度共享池 ${w.codePercent.toFixed(1)}%，不是独立窗口` : ""}${w.resetEstimated ? "；官方未返回，按上次已知重置时间推算" : ""}${w.resetAt ? `；${esc(resetTitle)}` : ""}">
      <span class="wm-label">${esc(label)}</span>
      <div class="wm-bar"><div class="wm-fill ${gaugeClass(w, p)}" style="width:${p}%"></div></div>
      <span class="wm-val">${p.toFixed(1)}%</span>
      ${resetHtml}
    </div>
    ${amountRow}
  </div>`;
}

/* 智谱 Coding Plan 忙/闲时（官方规则：每周一至周五 14:00–18:00（UTC+8）为高峰 1×，
   其余时段含周末按基础积分 50% 抵扣）。按服务器时间推算当前时段与切换倒计时，
   与浏览器的本地时区无关。 */
function glmPeakState(now) {
  const t = new Date(now + 8 * 3600_000);   // 把 UTC+8 墙钟读进各 UTC 字段
  const day = t.getUTCDay();                // 0=周日 … 6=周六
  const mins = t.getUTCHours() * 60 + t.getUTCMinutes();
  const PEAK_START = 14 * 60, PEAK_END = 18 * 60;
  const weekday = day >= 1 && day <= 5;
  const peak = weekday && mins >= PEAK_START && mins < PEAK_END;
  const y = t.getUTCFullYear(), mo = t.getUTCMonth(), d = t.getUTCDate();
  let nextAt = 0;
  if (peak) {
    nextAt = Date.UTC(y, mo, d, 18, 0) - 8 * 3600_000;   // 当日 18:00 转闲时
  } else {
    for (let add = 0; add < 8; add++) {                  // 下一个工作日的 14:00 进忙时
      const dow = (day + add) % 7;
      if (dow < 1 || dow > 5) continue;
      if (add === 0 && mins >= PEAK_END) continue;       // 今天的高峰已过
      nextAt = Date.UTC(y, mo, d, 14, 0) + add * 86_400_000 - 8 * 3600_000;
      break;
    }
  }
  return { peak, nextAt };
}

function glmPeakHtml() {
  const s = glmPeakState(serverNow());
  if (!s.nextAt) return "";
  const cls = s.peak ? "peak" : "offpeak";
  const title = s.peak
    ? "智谱忙时（工作日 14:00–18:00）：积分按 1× 消耗；其余时段（含周末）按 50% 抵扣，重负载任务建议安排到闲时"
    : "智谱闲时（非高峰，含周末）：积分按 50% 抵扣，相当于额度翻倍；工作日 14:00–18:00 恢复 1× 计费";
  return `<div class="peak-strip ${cls}" data-peak-strip data-peak-state="${cls}" title="${esc(title)}">` +
    `<span class="ps-badge">${s.peak ? "忙时 ×1" : "闲时 ×0.5"}</span>` +
    `<span class="ps-text">${s.peak ? "工作日高峰计费中 · 消耗全额扣" : "非高峰时段 · 积分减半计"}</span>` +
    `<span class="ps-next"><b data-cd="${s.nextAt}">${fmtDur(s.nextAt - serverNow())}</b>${s.peak ? "后转闲时" : "后进忙时"}</span>` +
    `</div>`;
}

/* 忙/闲时状态翻转（14:00 / 18:00）只与时间有关：卡片数据不变时也要就地换条 */
function refreshPeakStrips(root) {
  const s = glmPeakState(serverNow());
  if (!s.nextAt) return;
  const want = s.peak ? "peak" : "offpeak";
  $$("[data-peak-strip]", root).forEach((el) => {
    if (el.dataset.peakState === want) return;
    const holder = document.createElement("template");
    holder.innerHTML = glmPeakHtml();
    const next = holder.content.firstElementChild;
    if (!next) return;
    next.dataset.peakState = want;
    el.replaceWith(next);
  });
}

/* 钱包（余额类） */
function rateLineHtml(st) {
  const b = (st.extras || {}).burnEstimate;
  if (!b) return "";
  const cur = b.currency === "CNY" ? "¥" : "";
  /* 与余额块同一套格式：小标签 + 大数字，两块并列 */
  if (b.perActiveHour || b.last24h) {
    /* 近 24h 两个口径要能一眼分清：官方按量账单的实付 vs 估算 */
    const src = b.last24hSource === "official_bill" ? `<span class="cur">按量账单</span>`
      : b.last24hSource === "estimate" ? `<span class="cur">估算</span>` : "";
    const left = b.perActiveHour ? `<div class="rate-item"><span class="rate-label">活跃时消耗</span>` +
      `<b class="rate-amt">${cur}${fmtAmount(b.perActiveHour)}<span class="cur">/小时</span></b></div>` : "";
    const right = b.last24h ? `<div class="rate-item"><span class="rate-label">近 24 小时</span>` +
      `<b class="rate-amt">${cur}${fmtAmount(b.last24h)}${src}</b></div>` : "";
    return `<div class="rate-block" title="${esc(b.basis || "")}">${left}${right}</div>`;
  }
  if (b.perDay === 0) {
    return `<div class="rate-block" title="${esc(b.basis || "")}"><div class="rate-item">` +
      `<span class="rate-label">消耗</span><b class="rate-amt muted">近 7 日无消耗</b></div></div>`;
  }
  if (b.perDay) {
    return `<div class="rate-block" title="${esc(b.basis || "")}"><div class="rate-item">` +
      `<span class="rate-label">日均消耗</span>` +
      `<b class="rate-amt">${cur}${fmtAmount(b.perDay)}<span class="cur">/天</span></b></div></div>`;
  }
  return "";
}

function walletHtml(st) {
  const bals = st.balances || [];
  /* quota 余额（控制台抓取，与现金 1:1）：放在现金之前，同级的钱包块并列展示 */
  const q = (st.extras || {}).quota;
  const blocks = [];
  if (q && q.amount != null) {
    const stale = q.fetchedAt && (serverNow() - q.fetchedAt > 24 * 3600_000);
    /* 抓取失败（多为控制台登录态失效）要直说，用户才知道去重新登录；不要只报"超24h" */
    const failTag = q.lastError
      ? ` <span class="tag rf-failed" title="${esc(q.lastError)}">需重新登录</span>`
      : (stale ? ` <span class="tag rf-failed">超24h未更新</span>` : "");
    const qBrowser = q.browser ? ` ${esc(q.browser)}` : "";
    blocks.push(`<div class="wallet quota-wallet" title="扣费优先使用 quota，再扣现金（与现金 1:1）${q.note ? " · " + esc(q.note) : ""}">
      <div class="wallet-label"><span class="wl-text">quota 余额 <span class="muted">·${qBrowser} 抓取于 ${fmtAgo(q.fetchedAt)}</span></span>` + failTag + `</div>
      <div class="wallet-amt">${moneyText(q.amount, q.currency)}</div>
    </div>`);
  }
  for (const b of bals) {
    const detail = (b.detail || []).filter((d) => d.amount != null)
      .map((d) => `<span class="tag">${esc(d.label)} ${fmtNum(d.amount)}</span>`).join("");
    const spend = b.dailySpend != null
      ? `<span class="wallet-spend">今日消耗 <b>-${fmtNum(b.dailySpend)}</b> ${esc(b.currency || "")}</span>` : "";
    /* 积分来自本机 MiniMax Code 登录态：登录态失效时继续显示上次成功值，并标注同步时间 */
    const staleTag = b.stale && b.fetchedAt != null
      ? ` <span class="tag" title="最近一次同步积分失败，显示上次成功值；在 MiniMax Code 重新登录后会恢复更新">上次同步 ${fmtAgo(b.fetchedAt)}</span>` : "";
    blocks.push(`<div class="wallet">
      <div class="wallet-label"><span class="wl-text">${esc(b.label)}</span>${staleTag}</div>
      <div class="wallet-amt">${moneyText(b.amount, b.currency)}</div>
      <div class="wallet-sub">${spend}${detail}</div>
    </div>`);
  }
  if (!blocks.length) return "";
  /* 钱包块自成一组：组内用小缝，组与其它区块之间仍走 card-secondary 的块间距。
     apiNotice（如 MiniMax 的「不限量 / 档位」）在短屏会收起，悬浮钱包仍可看到。 */
  const notice = (st.extras || {}).apiNotice;
  const stackTitle = notice ? ` title="${esc(notice)}"` : "";
  return `<div class="wallet-stack"${stackTitle}>${blocks.join("")}</div>`;
}

/* 网页授权读到的月度用量（总使用量）与重置时间：单行只报重置时间，完整信息在悬浮提示 */
function webMonthlyHtml(web) {
  const bits = [];
  const usage = web.totalUsage != null && web.totalUsage !== ""
    ? `<b>${esc(web.totalUsage)}</b>`
    : (web.usedRatio != null ? `<b>${Number(web.usedRatio).toFixed(2)}%</b>` : "—");
  bits.push(`当月用量（总使用量）${usage}`);
  const resetTxt = web.resetAt ? fmtMonthDayTime(web.resetAt) : null;
  if (resetTxt) bits.push(`读取于 ${fmtAgo(web.fetchedAt || 0)}`);
  return `<div class="info-line web-monthly" style="line-height:1.15" title="${esc(bits.join(" · "))}">` +
    (resetTxt ? `月度重置时间：<b>${resetTxt}</b>` : `当月用量（总使用量）${usage}`) + `</div>`;
}

/* 近 N 日各日用量：明确是"单日值"，消除"7 日总计 / 7 日平均"的歧义 */
function dailyTotalsHtml(extras) {
  const entries = Object.entries(extras.dailyTotals || {})
    .filter(([, v]) => v != null).sort((a, b) => a[0] < b[0] ? -1 : 1);
  if (!entries.length) return "";
  const text = entries.map(([d, v]) => `${d.slice(5)} ${fmtNum(v)}`).join(" · ");
  const head = `近${extras.historyDays || 7}日各日用量（单日值·非合计·非平均）`;
  const peak = extras.peakDailyTokens;
  const tail = peak ? `；单日峰值 <b>${fmtNum(peak)}</b>${extras.peakDay ? `（${esc(extras.peakDay)}）` : ""}` : "";
  return `<div class="info-line daily-totals" title="${esc(head + "：" + text + tail.replace(/<[^>]+>/g, ""))}">` +
    `${head}：<b>${esc(text)}</b>${tail}</div>`;
}

/* OpenCode 卡片专用：近 N 日各日用量画成柱状图。
   免费池在模型间共享（耗尽按池判定），图只表达池级节奏：每日用量。 */
function combinedHistoryHtml(extras) {
  const days = extras.historyDays || 7;
  const totals = extras.dailyTotals || {};
  const entries = Object.entries(totals).filter(([, v]) => v != null).sort((a, b) => a[0] < b[0] ? -1 : 1);
  if (!entries.length) return "";
  // 柱图独立按近 N 日实际峰值缩放，不能使用圆环的历史参考分母；全零日也不能产生 NaN。
  const peak = Math.max(1, extras.peakDailyTokens || Math.max(...entries.map(([, v]) => v)));
  const peakDay = extras.peakDay || "";
  const ex = extras.exhaustion || null;
  const exDay = ex ? (ex.day || (ex.at ? fmtDateTime(ex.at).slice(0, 10) : "")) : "";
  /* 以服务端额度日为锚补齐 N 天槽位：OpenCode 在 08:34 前仍属于上一额度日，
     不能由浏览器午夜提前造出新一天空槽；新额度日没有记录时仍画空槽。 */
  const keyOf = (ms) => {
    const d = new Date(ms);
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
  };
  const todayKey = extras.currentDay || keyOf(serverNow());
  const todayMs = new Date(todayKey + "T00:00:00").getTime();
  const slots = [];
  for (let i = days - 1; i >= 0; i--) slots.push(keyOf(todayMs - i * 86400000));
  const bars = slots.map((d, idx) => {
    const v = totals[d];
    const h = v == null ? 0 : Math.max(Math.round(v / peak * 100), 4);
    const isPeak = d === peakDay, isToday = d === todayKey;
    const cls = ["oc-bar", v == null ? "empty" : "",
      isPeak ? "peak" : "", d === exDay ? "exhausted" : "",
      isToday ? "today" : ""].filter(Boolean).join(" ");
    /* 数值标注策略统一：所有非空柱顶部都标数值（峰值/今日/耗尽只改配色） */
    const val = v != null ? `<span class="oc-val">${fmtCompact(v)}</span>` : "";
    const notes = [isPeak ? "近期峰值" : "", d === exDay ? "上次耗尽当日" : ""].filter(Boolean);
    const note = notes.length ? ` · ${notes.join(" · ")}` : "";
    const exact = v == null ? "" : `${v.toLocaleString("zh-CN")} tokens`;
    const slotW = 100 / slots.length;
    return `<div class="oc-slot" style="left:${(idx * slotW).toFixed(3)}%;width:${slotW.toFixed(3)}%" ` +
      `title="${d}：${v == null ? "无记录" : exact}${note}">` +
      `<div class="oc-track"><div class="${cls}" style="height:${h}%">${val}</div></div>` +
      `<span class="oc-date">${tabletLayout() ? d.slice(8) : d.slice(5)}</span></div>`;
  }).join("");
  /* 只给柱状图本身：不额外生成图例/耗尽说明行，保证卡片在"活跃/非活跃、耗尽/未耗尽"下结构完全一致 */
  return `<div class="oc-chart">${bars}</div>`;
}

function hbLineHtml(st, periodEnd) {
  const hb = (st && st.extras || {}).heartbeat || {};
  const stats = hb.success24h != null || hb.avgLatencyMs != null;
  /* 套餐到期日与 24h 成功率同行、靠右，样式与左侧统计一致（纯文字，不用胶囊标签） */
  const period = periodEnd
    ? `<span class="hb-period" title="套餐有效期至 ${esc(fmtFullDate(periodEnd))} ${esc(fmtClock(periodEnd))}（订阅接口）">至 ${fmtFullDate(periodEnd)}</span>`
    : "";
  if (!stats && !period) return "";
  if (!stats) return `<div class="info-line hb-line">${period}</div>`;
  const ok = hb.success24h == null ? null : Math.round(hb.success24h);
  return `<div class="info-line hb-line" title="最近 24 小时轮询心跳统计">` +
    `<span class="hb-stats">24h 成功率 ` +
    (ok == null ? "—" : `<b class="${ok >= 95 ? "" : "warn-text"}">${ok}%</b>`) +
    (hb.avgLatencyMs != null ? ` · 平均延迟 <b>${fmtNum(hb.avgLatencyMs)}ms</b>` : "") +
    `</span>${period}</div>`;
}

/* ---------------- NVIDIA 可达性探测：共用的状态判定与指标格式化 ----------------
   平板版（定宽表格）与桌面版（分组列表）共用同一套状态判定与首包/速率格式，
   避免两条分支各写一份、改一处漏一处。 */
const REACH_STATE_LABELS = {
  ok: "可达", available: "可用", exhausted: "已耗尽", not_listed: "未列出",
  unreachable: "不可达", temporarily_rate_limited: "暂时限速", unknown: "未知",
};
function reachState(r) {
  return (r.remainingEstimate || {}).status || r.status || (r.reachable ? "ok" : "unreachable");
}
function reachStateText(state) { return REACH_STATE_LABELS[state] || state; }
function reachTtft(r) {
  return r.perf && r.perf.ttftMs != null
    ? (r.perf.ttftMs >= 1000 ? `${(r.perf.ttftMs / 1000).toFixed(1)}s` : `${fmtNum(r.perf.ttftMs)}ms`)
    : (r.perfError ? "未返回" : "—");
}
function reachTps(r) {
  return r.perf && r.perf.tokensPerSec ? `${fmtNum(r.perf.tokensPerSec)} tok/s` : "—";
}

/* 官方账期与余额推算消耗两张表结构完全同构（定宽列 + 金额小数点跨行对齐），
   抽成一处，改列宽或表头只改一处。 */
function billTableHtml(summary, head, rowsHtml) {
  return `<div class="bill-list"><div class="bill-summary">${summary}</div>` +
    `<table class="data-table bill-table" style="--amt-w:${head.amtW}ch">` +
    `<colgroup><col style="width:${head.c1w || "6em"}"><col><col style="width:13ch"></colgroup>` +
    `<tbody><tr class="tbl-head"><td>${head.c1}</td><td>${head.c2}</td>` +
    `<td class="amt-cell"${head.c3Title ? ` title="${head.c3Title}"` : ""}>${head.c3}</td></tr>` +
    `${rowsHtml}</tbody></table></div>`;
}

function providerDetailsHtml(st, inst = {}, opts = {}) {
  const parts = [];
  const extras = st.extras || {};
  const issue = extras.currentIssue || extras.latestIssue;
  if (issue) {
    const current = Boolean(extras.currentIssue);
    const usage = `已用 ${fmtNum(issue.used)} / ${fmtNum(issue.total)} ${issue.unit || "tokens"}` +
      `（<span class="issue-pct">${((issue.usageRatio || 0) * 100).toFixed(1)}%</span>）`;
    parts.push(`<div class="issue-box">
      <div class="issue-title">${current ? "当前" : "上期"} · ${esc(issue.planName)}</div>
      ${current ? "" : `<div class="issue-usage">${usage} · 已结束</div>`}
      <div class="issue-meta">${extras.nextIssueAt
        ? `<span data-cd="${extras.nextIssueAt}">${fmtDur(extras.nextIssueAt - serverNow())}</span>后预计派发`
        : `有效期至 ${fmtDateTime(issue.expiresAt)}`}${issue.lastActivityAt
        ? ` · 上次调用 ${fmtAgo(issue.lastActivityAt)}` : ""}</div>
    </div>`);
  }
  if (extras.apiNotice) parts.push(`<div class="info-line api-notice">${esc(extras.apiNotice)}</div>`);
  if (extras.monthlyNotice) parts.push(`<div class="info-line">${esc(extras.monthlyNotice)}</div>`);
  /* 抓取失败的具体原因 + WebBridge 故障形态：daemon 掉线可由服务自动拉起，
     扩展未连只能由用户开浏览器，登录失效要去平台重登——三者提示必须分开，
     否则用户只看到"未同步"却不知道该做什么（规则 47/130）。 */
  if (extras.lastScrapeError
      && !(inst.type === "scnet" && st.ok && !extras.snapshotStale)) {
    const bridgeHint = {
      daemon_down: "本地 WebBridge 守护进程已退出，服务会自动尝试拉起",
      no_extension: "WebBridge 守护进程在线，但浏览器扩展未连接——打开或唤醒浏览器即可",
    }[extras.lastScrapeBridgeState];
    const text = `上次抓取失败：${extras.lastScrapeError}${bridgeHint ? `（${bridgeHint}）` : ""}`;
    parts.push(`<div class="info-line" title="${esc(text)}">${esc(text)}</div>`);
  }
  /* 抓取降级说明（如"账单查询失败，已回退估算"）必须透出：
     适配器把这些写进 extras.warnings，此前前端从不读，等于用户看不到故障原因。 */
  if (Array.isArray(extras.warnings) && extras.warnings.length) {
    parts.push(`<div class="info-line">${esc(extras.warnings.join("；"))}</div>`);
  }
  if (extras.webMonthly) parts.push(webMonthlyHtml(extras.webMonthly));
  if (extras.dailyTotals) {
    /* OpenCode 本地观察用柱状图表达"每日用量节奏"；其它来源用单行文字，避免同样的数字占掉整段高度 */
    parts.push(inst.type === "opencode" ? combinedHistoryHtml(extras) : dailyTotalsHtml(extras));
  }

  const days = extras.historyDays;
  const usages = st.usages || [];
  if (usages.length && inst.type !== "opencode" && inst.type !== "scnet") {
    /* 2026-12-10 用户判定：OpenCode 免费池"按模型 token 统计"展示价值不大，
       卡片不再渲染逐模型明细（完整数据仍可查诊断页/报表页）。 */
    const oneLine = inst.type === "volc_api";
    parts.push(`<div class="usage-list">${usages.slice(0, 3).map((u) => {
      const tokens = u.tokens != null ? u.tokens : sumTokenFields(u);
      const equivalent = Number(u.equivalentCostUsd || 0);
      if (oneLine) {
        const last = u.lastObservedAt
          ? `上次调用 <span data-ago-ts="${u.lastObservedAt}">${fmtAgo(u.lastObservedAt)}</span>`
          : (u.period ? "官方日聚合" : "");
        const tokTxt = days
          ? `近${days}日 <b>${fmtNum(tokens)}</b>`
          : `<b>${fmtNum(tokens)}</b> tokens`;
        const tip = `${u.model} · 近${days || "N"}日合计 ${fmtNum(tokens)} tokens（刊例等价，非账单）` +
          (equivalent ? ` · 刊例等价 $${fmtAmount(equivalent)}` : "");
        return `<div class="model-usage oneline" title="${esc(tip)}">
          <div class="model-name">${esc(u.model)}</div>
          <div class="model-tokens">${tokTxt}</div>
          <div class="model-last">${last}</div></div>`;
      }
      const sub = u.currentDayTokens != null
        ? `今日 ${fmtNum(u.currentDayTokens)} · 参考峰值 ${fmtNum(u.peakDailyTokens)}`
        : (u.requests != null ? `${fmtNum(u.requests)} 请求`
          : (u.period ? `${esc(u.period)} 聚合` : (u.unit ? esc(u.unit) : "官方统计")));
      /* 2026-12-10 用户反馈：scnet-api 卡逐模型 4 行小字行数过多。
         合并为单行"模型 + tokens"，辅助信息（聚合口径/上次调用/刊例等价）全进悬浮提示。 */
      const tipBits = [];
      if (sub) tipBits.push(sub.replace(/<[^>]+>/g, ""));
      tipBits.push(u.lastObservedAt
        ? `上次调用 ${fmtAgo(u.lastObservedAt)}`
        : (u.period ? "官方日聚合" : "无逐请求时间"));
      if (equivalent) tipBits.push(`刊例等价 $${fmtAmount(equivalent)}（非账单）`);
      if (u.costSemantics || u.semantics) tipBits.push(u.costSemantics || u.semantics);
      return `<div class="model-usage oneline" title="${esc(tipBits.join(" · "))}">
        <div class="model-name" title="${esc(u.model)}">${esc(u.model)}</div>
        <div class="model-tokens">${days ? `近${days}日 ` : ""}<b>${fmtNum(tokens)}</b>${u.unit === "%" ? "%" : " tokens"}</div>
      </div>`;
    }).join("")}</div>`);
  }
  const reach = Array.isArray(extras.reachability) ? extras.reachability : [];
  /* opencode 卡不展示探测表：一次手动探测只是"还能不能用"的抽查，
     不能让卡片从"仪表 + 日用量 + 模型明细"退化成一张探测表；结果体现在状态点/诊断页。 */
  if (reach.length && inst.type === "nvidia" && opts.tablet) {
    /* iPad 版与 1080p 桌面短屏档保持“模型名一行 + 四项指标一行”，所有模型共享一张
       定宽表格。短屏档桌面 4 列窄卡内宽约 278px，列宽 15/21/29/35 让四列
       （状态 / HTTP / 首包 / 速率）都放得下完整指标而不互相挤占。 */
    const available = reach.filter((r) => r.reachable).length;
    parts.push(`<div class="reach-compact"><div class="rc-head">模型可达 <b>${available}/${reach.length}</b></div>
      <table class="data-table reach-compact-table"><colgroup><col style="width:15%"><col style="width:21%"><col style="width:29%"><col style="width:35%"></colgroup>
      <tbody>` + reach.map((r) => {
      const state = reachState(r);
      const label = reachStateText(state);
      const ttft = reachTtft(r);
      const tps = reachTps(r);
      const http = r.httpStatus ? `HTTP ${r.httpStatus}` : "HTTP —";
      return `<tr class="rc-name-row"><td colspan="4" class="rc-name" title="${esc(r.model)}：${esc(label)}` +
        ` · ${http} · 首包 ${ttft} · 速率 ${tps}">${esc(r.model)}</td></tr>` +
        `<tr class="rc-meta"><td class="rstat ${r.reachable ? "ok" : "warn"}">${esc(label)}</td>` +
        `<td class="rhttp">${http}</td><td class="rperf">首包 ${ttft}</td><td class="rtps">${tps}</td></tr>`;
    }).join("") + `</tbody></table></div>`);
  } else if (reach.length && inst.type !== "opencode") {
    const available = reach.filter((r) => r.reachable).length;
    const rows = reach.map((r) => {
      const state = reachState(r);
      const label = reachStateText(state);
      const ttft = reachTtft(r);
      const ttftTitle = r.perfError
        ? "首包 90 秒内未返回，已自动补测一次；仍无首包则等下一轮测速一并更新"
        : "流式探测：首包时延（TTFT）；每次仅生成少量 token";
      const tps = reachTps(r);
      return `<tr><td class="usage-model" title="${esc(r.model)}">${esc(r.model)}</td>` +
        `<td class="rstat ${r.reachable ? "ok" : "warn"}">${esc(label)}</td>` +
        `<td class="rhttp">${r.httpStatus ? "HTTP " + r.httpStatus : "官方重置未知"}</td></tr>` +
        `<tr class="rperf-row"><td></td>` +
        `<td class="rperf" title="${esc(ttftTitle)}">首包 ${ttft}</td>` +
        `<td class="rperf" title="流式探测：出词速率">速率 ${tps}</td></tr>`;
    }).join("");
    /* 表头自带引导：模型 / 可达性(含命中数) / 性能；每模型两行成组，组间以细线分隔 */
    parts.push(`<div class="reach-list">
      <table class="data-table reach-table"><colgroup><col style="width:54%"><col><col style="width:8.4em"></colgroup>
      <tbody><tr class="tbl-head"><td>模型</td>` +
      `<td title="目录/探测可达数量；非用量统计">可达性 <b>${available}/${reach.length}</b></td>` +
      `<td title="流式探测：首包时延与出词速率">性能</td></tr>${rows}</tbody></table></div>`);
  }
  /* 近期账单（官方账期）：table 定宽列，金额小数点跨行对齐 */
  const bills = st.bills || [];
  if (bills.length) {
    const shownBills = bills.slice(0, 4);
    const billW = Math.max(6, ...shownBills.map((b) => fmtNum(b.amount).length + 2));
    const estimated = bills.some((b) => b.estimated);
    parts.push(billTableHtml(
      `近期账单（官方账期${estimated ? " · 当月出账中" : ""}）`,
      { c1: "账期", c2: "类型", c3: "金额（¥）",
        c3Title: estimated ? "当期仍在出账，金额非最终" : "官方账单合计", amtW: billW },
      shownBills.map((b) =>
        `<tr title="${esc(b.semantics || "官方账单")}${b.estimated ? "；当期仍在出账，金额非最终" : ""}">` +
          `<td class="bill-period muted">${esc(b.period)}</td>` +
          `<td class="bill-label muted"><span>${esc(b.label || "账户账单")}</span><span class="bl-lead" aria-hidden="true"></span></td>` +
          `<td class="amt-cell"><b class="amt">${moneyHtml(b.amount)}</b></td></tr>`).join("")));
  }
  /* 余额推算的每日消耗（无官方账单的 API 来源，如 DeepSeek） */
  const spendDaily = extras.spendDaily || [];
  if (spendDaily.length) {
    const shownSpend = spendDaily.slice(0, 5);
    const spendW = Math.max(4, ...shownSpend.map((e) => fmtNum(e.usage).split(".")[0].length));
    parts.push(billTableHtml(
      "近期消耗（按余额变化推算）",
      // 日期列要放得下 "2026-11-27"（10 个字符），6em 会被截断成 "2026-11-2…"
      { c1: "日期", c2: "类型", c3: "消耗（¥）", c3Title: "", amtW: spendW, c1w: "7.4em" },
      shownSpend.map((e) => `<tr title="当日消耗 = 前一日末余额 − 当日末余额（官方无账单接口，推算值）">` +
        `<td class="bill-period muted">${esc(e.date)}</td><td class="bill-label muted"><span>余额推算</span><span class="bl-lead" aria-hidden="true"></span></td>` +
        `<td class="amt-cell"><b class="amt">${moneyHtml(e.usage)}</b></td></tr>`).join("")));
  }

  if (st.ok && st.error) parts.push(`<div class="card-warning">${esc(String(st.error).slice(0, 120))}</div>`);
  if (((st.extras || {}).snapshotStale || st.status === "stale")
      && (st.quality || {}).level !== "local_observation") {
    parts.push('<div class="quality-line">官方客户端历史快照</div>');
  }
  return parts.length ? `<div class="provider-details">${parts.join("")}</div>` : "";
}

function setText(el, text) {
  if (el.textContent !== text) el.textContent = text;   // 每秒定时器下，避免无谓重排
}
function refreshCountdowns(root) {
  $$("[data-cd]", root).forEach((el) => {
    setText(el, fmtDur(Number(el.dataset.cd) - serverNow()));
  });
  $$("[data-ago-ts]", root).forEach((el) => {
    setText(el, fmtAgo(Number(el.dataset.agoTs)));
  });
  $$("[data-nextpoll-i]", root).forEach((el) => {
    const ids = el.dataset.nextpollI.split(",").filter(Boolean);
    const due = ids.map((id) => {
      const at = S.dueAt[id];
      return at ? Math.max(0, Math.round((at - serverNow()) / 1000)) : 0;
    });
    setText(el, due.length ? `· ${Math.min(...due)}s后更新` : "");
  });
}

/* ---- 卡片事件 ---- */
function bindCardEvents(root) {
  $$("[data-open-settings]", root).forEach((el) => el.onclick = () => {
    S.settingsFocus = el.dataset.openSettings;
    switchTab("settings");
  });
  $$("[data-diag]", root).forEach((el) => el.onclick = () => {
    S.diagInstance = el.dataset.diag;
    switchTab("diag");
  });
  $$("[data-probe]", root).forEach((el) => el.onclick = async () => {
    const nvidia = el.dataset.probeKind === "nvidia";
    const label = el.textContent;
    const ask = nvidia
      ? "将对每个可达模型各发起一次真实推理测速（每次约 16 tokens）；首包 90 秒未返回会自动补测一次，最长需要几分钟，继续？"
      : "将发起一次真实的 OpenCode 免费池推理，继续？";
    if (!confirm(ask)) return;
    el.textContent = "探测中…";
    try {
      await api("/api/probe/" + encodeURIComponent(el.dataset.probe), { method: "POST" });
      await pollOnce();
    } catch (e) { alert("探测失败: " + e); }
    el.textContent = label;
  });
  $$("[data-refresh-one]", root).forEach((el) => el.onclick = async () => {
    await api("/api/refresh", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ instance: el.dataset.refreshOne }) });
    setTimeout(pollOnce, 1500);
  });
  $$("[data-agg-toggle]", root).forEach((el) => el.onclick = () => {
    S.aggExpanded = !S.aggExpanded;
    renderDashboard();
  });
  $$("[data-agg-pick]", root).forEach((el) => el.onclick = () => {
    promoteAggregateSource(el.dataset.aggPick);
  });
  if (S.status.settings.ordering === "manual") bindDrag();
}
/* ---- 手动拖拽排序 ---- */
let dragId = null;   // 多张卡片的拖拽处理器共享（bindDrag 可能分多次绑定）
function bindDrag() {
  $$(".card[draggable=true]").forEach((card) => {
    if (card.dataset.dragBound === "1") return;   // 卡片 diff 后重复调用时不重复绑事件
    card.dataset.dragBound = "1";
    card.addEventListener("dragstart", (e) => {
      dragId = card.dataset.inst; card.classList.add("dragging");
      e.dataTransfer.effectAllowed = "move";
    });
    card.addEventListener("dragend", () => { card.classList.remove("dragging"); saveManualOrder(); });
    card.addEventListener("dragover", (e) => { e.preventDefault(); card.classList.add("drop-target"); });
    card.addEventListener("dragleave", () => card.classList.remove("drop-target"));
    card.addEventListener("drop", (e) => {
      e.preventDefault(); card.classList.remove("drop-target");
      const src = $(`.card[data-inst="${CSS.escape(dragId)}"]`);
      if (!src || src === card) return;
      const parent = card.parentElement;
      const after = src.compareDocumentPosition(card) & Node.DOCUMENT_POSITION_FOLLOWING;
      parent.insertBefore(src, after ? card.nextSibling : card);
    });
  });
}
function saveManualOrder() {
  const ids = $$(".card").map((c) => c.dataset.inst);
  api("/api/config", { method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ordering: "manual", manual_order: ids }) })
    .then(loadConfig);
}

/* ================= 报表 ================= */
async function renderReport() {
  const days = $("#report-days").value;
  let data;
  try { data = await api("/api/report?days=" + days); }
  catch (e) { $("#report-body").innerHTML = "加载失败"; return; }
  const blocks = Object.entries(data).map(([iid, blk]) => {
    const entries = blk.entries || [];
    const dates = {};
    for (const e of entries) (dates[e.date] = dates[e.date] || []).push(e);
    const dateKeys = Object.keys(dates).sort().reverse();
    const units = [...new Set(entries.map((e) => e.unit))];
    const maxUse = Math.max(1, ...entries.map((e) => e.usage || 0));
    const rows = dateKeys.map((d) => {
      const cells = units.map((unit) => {
        const e = (dates[d] || []).find((item) => item.unit === unit);
        if (!e) return "<td></td>";        // 该天没有这个单位 → 占位，保持列稳定
        const bar = `<span class="rbar" style="width:${Math.max(4, (e.usage / maxUse) * 220)}px"></span>`;
        const models = e.models && Object.keys(e.models).length
          ? ` title="${esc(Object.entries(e.models).map(([m, v]) => m + ": " + fmtNum(v)).join(", "))}"` : "";
        return `<td${models}>${bar}${fmtNum(e.usage)} ${esc(e.unit)}${e.estimated ? ' <span class="muted">(估)</span>' : ""}</td>`;
      }).join("");
      return `<tr><td>${d}</td>${cells}</tr>`;
    }).join("");
    const dailyHtml = entries.length ? `<table class="report"><thead><tr><th>日期</th>${units.map((u) => `<th>${esc(u)}</th>`).join("")}</tr></thead>
      <tbody>${rows}</tbody></table>` : "";
    return `<div class="report-block"><h3>${esc(blk.name)}</h3>${dailyHtml}</div>`;
  });
  $("#report-body").innerHTML = blocks.join("") ||
    '<div class="muted">暂无报表数据。provider 用量、余额差值和官方账单会在快照积累后出现。</div>';
}

/* ================= 活动流 ================= */
async function renderActivity() {
  let data;
  try { data = await api("/api/activity?limit=120"); }
  catch (e) { $("#activity-body").innerHTML = "加载失败"; return; }
  const kindName = { usage: "用量", spend: "消耗", reset: "重置" };
  const html = data.events.map((e) => `<div class="activity-item">
    <span class="time" data-ago-ts="${e.ts}">${fmtAgo(e.ts)}</span>
    <span class="kind ${esc(e.kind)}">${kindName[e.kind] || esc(e.kind)}</span>
    <span><b>${esc(e.instanceName)}</b> ${esc(e.detail)}</span>
  </div>`).join("");
  $("#activity-body").innerHTML = html || "暂无活动记录 — 检测到用量/余额变化时会出现在这里。";
  $$("[data-ago-ts]", $("#activity-body")).forEach((el) =>
    el.textContent = fmtAgo(Number(el.dataset.agoTs)));
}

/* ================= 诊断 ================= */
async function renderDiag() {
  const sel = $("#diag-instance");
  if (!sel.options.length) {
    sel.innerHTML = S.status.instances.map((i) =>
      `<option value="${esc(i.id)}">${esc(i.name)}</option>`).join("");
    sel.onchange = () => { S.diagInstance = sel.value; renderDiag(); };
  }
  const iid = S.diagInstance || sel.value;
  sel.value = iid;
  let raw;
  try { raw = await api("/api/raw?instance=" + encodeURIComponent(iid)); }
  catch (e) { $("#diag-body").innerHTML = "加载失败"; return; }
  const st = raw.state || {};
  const pretty = (v) => JSON.stringify(v, null, 2);
  const env = {
    innerWidth: window.innerWidth, innerHeight: window.innerHeight,
    clientWidth: document.documentElement.clientWidth,
    clientHeight: document.documentElement.clientHeight,
    dpr: window.devicePixelRatio, orientation: (screen.orientation || {}).type || "?",
    cssVh: getComputedStyle(document.documentElement).getPropertyValue("--vh").trim(),
    tabletLayout: tabletLayout(),
    cards: [...document.querySelectorAll(".card")].map((c) => ({
      id: c.dataset.inst, h: Math.round(c.getBoundingClientRect().height),
      bodyOverflow: (() => { const b = c.querySelector(".card-body");
        return b ? b.scrollHeight - b.clientHeight : null; })(),
    })),
  };
  $("#diag-body").innerHTML = `
    <div class="diag-section"><h3>显示环境（用于核对真机与桌面差异）</h3>
      <pre>${esc(pretty(env))}</pre></div>
    <div class="diag-section"><h3>解析结果</h3>
      <pre>${esc(pretty({ ok: st.ok, status: st.status, quality: st.quality,
        error: st.error, fetchedAt: st.fetchedAt, latencyMs: st.latencyMs,
        windows: st.windows, balances: st.balances, usages: st.usages,
        bills: st.bills, extras: st.extras }))}</pre></div>
    <div class="diag-section"><h3>原始响应文本</h3>
      <pre>${esc(st.rawText || st.raw ? pretty(st.raw) : "(无)")}</pre></div>`;
}

/* ================= 设置 ================= */
async function renderSettings(preserveLocal = false) {
  if (!preserveLocal) await loadConfig();
  const cfg = S.config;
  const defs = S.meta.sourceDefs;
  const grp = $("#settings-body");
  const instCards = cfg.instances.map((inst) => instCardHtml(inst, defs[inst.type])).join("");
  grp.innerHTML = `
    <div class="settings-section"><h3>显示与排序</h3>
      <div class="settings-grid">
        <div class="field"><label>主题</label>
          <select id="set-theme">
            ${["dark|深色（指挥中心）", "light|浅色", "eink|墨水屏（高对比）"].map((v) => {
              const [val, name] = v.split("|");
              return `<option value="${val}" ${cfg.theme === val ? "selected" : ""}>${name}</option>`;
            }).join("")}
          </select></div>
        <div class="field"><label>卡片排序</label>
          <select id="set-ordering">
            <option value="activity" ${cfg.ordering === "activity" ? "selected" : ""}>动态（最近消耗的靠前）</option>
            <option value="manual" ${cfg.ordering === "manual" ? "selected" : ""}>手动（拖拽排序）</option>
          </select></div>
        <div class="field"><label>墨水屏整页刷新周期（分钟）</label>
          <input id="set-eink" type="number" min="1" max="120" value="${cfg.eink_reload_minutes}"></div>
      </div>
      <div class="muted" style="font-size:12px;margin-top:8px">提示：URL 加 ?theme=eink&amp;kiosk=1 可直接以墨水屏常驻模式打开。右上角「标准 / 墨水屏」开关只影响本机，不改这里的服务端主题。</div>
      <div class="muted" style="font-size:12px;margin-top:4px">卡片自动刷新：近期活跃 2 分钟 / 桌面端前 7 张主卡 5 分钟 / 聚合卡与其余 10 分钟（无需逐实例设置）。</div>
    </div>

    <div class="settings-section"><h3>预警通知</h3>
      <div class="settings-grid">
        <div class="field"><label>启用预警</label>
          <label style="display:flex;gap:6px;align-items:center;color:var(--text)">
            <input type="checkbox" id="set-alert-en" ${cfg.alerts.enabled ? "checked" : ""}> 开启</label></div>
        <div class="field"><label>警告阈值（窗口用量 %）</label>
          <input id="set-warn" type="number" min="1" max="99" value="${cfg.alerts.warn_pct}"></div>
        <div class="field"><label>接近上限阈值（窗口用量 %）</label>
          <input id="set-crit" type="number" min="2" max="100" value="${cfg.alerts.crit_pct}"></div>
        <div class="field"><label>余额告警线（低于此值提醒）</label>
          <input id="set-bal" type="number" min="0" step="0.01" value="${cfg.alerts.balance_below}"></div>
        <div class="field"><label>Bark 推送 URL（iOS，可选）</label>
          <input id="set-bark" type="text" placeholder="https://api.day.app/你的Key" value="${esc(cfg.alerts.bark_url)}"></div>
        <div class="field"><label>通用 Webhook URL（可选）</label>
          <input id="set-hook" type="text" placeholder="POST JSON" value="${esc(cfg.alerts.webhook_url)}"></div>
        <div class="field"><label>桌面通知</label>
          <button class="btn" id="set-notif">${"Notification" in window && Notification.permission === "granted" ? "已授权 ✓" : "授权桌面通知"}</button></div>
      </div>
    </div>

    <div class="settings-section"><h3>来源实例</h3>
      <div class="settings-actions add-source">
        <select id="empty-type" aria-label="选择要添加的来源">${Object.entries(defs).map(([k, d]) => `<option value="${k}">${esc(d.name)}</option>`).join("")}</select>
        <button class="btn" id="add-empty">＋ 添加来源实例</button>
      </div>
      <div id="inst-list">${instCards || `<div class="empty-settings">暂无实例，请添加一个来源。</div>`}</div>
    </div>

    <div class="settings-section"><h3>备份 / 导入</h3>
      <div class="settings-actions">
        <a class="btn" href="/api/config/export" download="tokenmonitor-config.json">导出配置（密钥脱敏）</a>
        <button class="btn" id="export-secrets" title="包含明文密钥，仅用于本机备份">导出含密钥…</button>
        <label class="btn">导入配置<input type="file" id="import-file" accept=".json" style="display:none"></label>
        <button class="btn danger" id="save-all">保存全部设置</button>
      </div>
    </div>`;

  bindSettingsEvents(grp, defs);
  if (S.settingsFocus) {
    const iid = S.settingsFocus;
    S.settingsFocus = null;
    setTimeout(() => $(`[data-inst-edit="${CSS.escape(iid)}"]`)?.scrollIntoView({ block: "center" }), 50);
  }
}

function instCardHtml(inst, def) {
  const fields = (def.fields || []).map((f) => {
    const cur = (inst.credentials || {})[f.name] || "";
    return `<div class="field"><label>${esc(f.label)}${cur ? `（已配置: ${esc(maskText(cur))}）` : ""}</label>
      <input type="${f.secret ? "password" : "text"}" data-cred="${esc(f.name)}"
        placeholder="${cur ? "留空保持不变" : "请输入"}" autocomplete="off"></div>`;
  }).join("");
  const opts = (def.options || []).map((o) => {
    const cur = (inst.options || {})[o.name] ?? o.default;
    if (o.choices_from === "observed_models") {
      const state = (S.status && S.status.instances.find((i) => i.id === inst.id) || {}).state || {};
      const observed = (state.usages || []).map((u) => u.model).filter(Boolean);
      const choices = [...new Set([cur, ...observed].filter(Boolean))];
      return `<div class="field"><label>${esc(o.label)}</label><select data-opt="${esc(o.name)}">${choices.map((c) =>
        `<option value="${esc(c)}" ${cur === c ? "selected" : ""}>${esc(c)}</option>`).join("")}</select></div>`;
    }
    if (o.choices) {
      const choices = o.choices.map((c) => `<option value="${esc(c)}" ${cur === c ? "selected" : ""}>${esc(c)}</option>`).join("");
      return `<div class="field"><label>${esc(o.label)}</label><select data-opt="${esc(o.name)}">${choices}</select></div>`;
    }
    return `<div class="field"><label>${esc(o.label)}</label><input type="text" data-opt="${esc(o.name)}" value="${esc(cur)}"></div>`;
  }).join("");
  const help = (def.help || []).map((h) =>
    `<div class="help-block"><span>${esc(h.text)}</span>${h.url ? `<a href="${esc(h.url)}" target="_blank" rel="noreferrer">查看获取步骤 →</a>` : ""}</div>`).join("");
  return `<div class="inst-card" data-inst-edit="${esc(inst.id)}" data-type="${esc(inst.type)}">
    <div class="inst-card-head">
      <input type="checkbox" data-en ${inst.enabled ? "checked" : ""} title="启用监控">
      <span class="name">${esc(def.name)}</span>
      <input class="inst-name" data-name value="${esc(inst.name)}" title="显示名称" aria-label="显示名称">
      <select class="group-select" data-group aria-label="来源计费类型">
        <option value="plan" ${inst.group === "plan" ? "selected" : ""}>Plan</option>
        <option value="api" ${inst.group === "api" ? "selected" : ""}>API</option>
      </select>
      <button class="btn small" data-test="${esc(inst.id)}">测试连接</button>
      <button class="btn small danger" data-del="${esc(inst.id)}">删除</button>
    </div>
    ${help}
    <div class="settings-grid">${fields}${opts}</div>
    <div class="test-result hidden"></div>
    <div class="inst-card-actions">
      <span>同一 provider 的多个 Key 会自动合并额度与用量统计</span>
      <button class="btn small" data-add-after="${esc(inst.id)}">＋ 新增同来源 Key</button>
    </div>
  </div>`;
}

function maskText(v) {
  if (!v) return "";
  const s = String(v);
  return s.length <= 8 ? "****" : s.slice(0, 3) + "****" + s.slice(-3);
}

function bindSettingsEvents(root, defs) {
  $("#set-notif", root).onclick = async () => {
    if (!("Notification" in window)) return alert("该浏览器不支持桌面通知");
    const p = await Notification.requestPermission();
    $("#set-notif").textContent = p === "granted" ? "已授权 ✓" : "未授权: " + p;
  };
  const addInstance = (type, afterId = null) => {
    const def = defs[type];
    let n = S.config.instances.filter((i) => i.type === type).length + 1;
    let nid = `${type}-${n}`;
    while (S.config.instances.some((i) => i.id === nid)) nid = `${type}-${++n}`;
    const instance = {
      id: nid, type, name: def.name, group: def.default_group,
      enabled: true, interval: def.default_interval,
      credentials: mapEntries(def.fields.map((f) => [f.name, ""])),
      options: mapEntries(def.options.map((o) => [o.name, o.default])),
    };
    const index = afterId ? S.config.instances.findIndex((i) => i.id === afterId) : -1;
    S.config.instances.splice(index < 0 ? S.config.instances.length : index + 1, 0, instance);
    renderSettings(true);
  };
  $$("[data-add-after]", root).forEach((el) => el.onclick = () => {
    const card = el.closest(".inst-card");
    addInstance(card.dataset.type, el.dataset.addAfter);
  });
  const emptyAdd = $("#add-empty", root);
  if (emptyAdd) emptyAdd.onclick = () => addInstance($("#empty-type", root).value);
  $$("[data-del]", root).forEach((el) => el.onclick = () => {
    if (!confirm("确定删除该实例？")) return;
    S.config.instances = S.config.instances.filter((i) => i.id !== el.dataset.del);
    renderSettings(true);
  });
  $$("[data-test]", root).forEach((el) => el.onclick = async () => {
    const card = el.closest(".inst-card");
    const out = $(".test-result", card);
    out.classList.remove("hidden", "ok", "fail");
    out.textContent = "测试中…";
    // 用表单当前值测试（留空字段由服务端回退到已保存密钥）
    const credentials = {}, options = {};
    $$("[data-cred]", card).forEach((i) => { if (i.value.trim()) credentials[i.dataset.cred] = i.value.trim(); });
    $$("[data-opt]", card).forEach((s) => { options[s.dataset.opt] = s.value; });
    try {
      const r = await api("/api/test/" + encodeURIComponent(el.dataset.test),
        { method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ credentials, options }) });
      if (r.ok) {
        out.classList.add("ok");
        const statusText = { ok: "正常", partial: "部分数据", stale: "数据陈旧" }[r.status] || r.status || "正常";
        out.textContent = `✓ 连接成功 · ${statusText}\n额度窗口 ${(r.windows || []).length} · 余额 ${(r.balances || []).length} · 模型记录 ${(r.usages || []).length}`;
      } else {
        out.classList.add("fail");
        out.textContent = "✗ " + (r.error || "失败") + (r.rawText ? "\n" + r.rawText.slice(0, 400) : "");
      }
    } catch (e) { out.classList.add("fail"); out.textContent = "✗ " + e; }
  });
  $("#export-secrets", root).onclick = async () => {
    if (!confirm("导出文件包含明文密钥（API Key / AK / SK / 推送 URL），请仅在可信设备上保存。继续？")) return;
    const resp = await fetch("/api/config/export?secrets=1",
      { headers: { "X-TokenMonitor-Confirm": "1" } });
    if (!resp.ok) { alert("导出失败: HTTP " + resp.status); return; }
    const blob = await resp.blob();
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = "tokenmonitor-config-secrets.json";
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 30000);
  };
  $("#import-file", root).onchange = async (e) => {
    const file = e.target.files[0];
    if (!file) return;
    try {
      const text = await file.text();
      await api("/api/config/import", { method: "POST",
        headers: { "Content-Type": "application/json" }, body: text });
      alert("导入成功");
      await loadConfig();
      pollOnce();
    } catch (err) { alert("导入失败: " + err); }
  };
  $("#save-all", root).onclick = () => saveSettings(root);
}

function collectSettings(root) {
  const patch = {
    theme: $("#set-theme", root).value,
    ordering: $("#set-ordering", root).value,
    eink_reload_minutes: Number($("#set-eink", root).value) || 10,
    alerts: {
      enabled: $("#set-alert-en", root).checked,
      warn_pct: Number($("#set-warn", root).value) || 80,
      crit_pct: Number($("#set-crit", root).value) || 95,
      balance_below: Number($("#set-bal", root).value) || 0,
      bark_url: $("#set-bark", root).value.trim(),
      webhook_url: $("#set-hook", root).value.trim(),
    },
    instances: [],
  };
  $$(".inst-card", root).forEach((card) => {
    const inst = {
      id: card.dataset.instEdit,
      type: card.dataset.type,
      name: $("[data-name]", card).value.trim() || card.dataset.instEdit,
      group: $("[data-group]", card).value,
      enabled: $("[data-en]", card).checked,
      credentials: {},
      options: {},
    };
    $$("[data-cred]", card).forEach((el) => {
      inst.credentials[el.dataset.cred] = el.value.trim() ? el.value.trim() : MASK;
    });
    $$("[data-opt]", card).forEach((el) => { inst.options[el.dataset.opt] = el.value; });
    patch.instances.push(inst);
  });
  return patch;
}

async function saveSettings(root) {
  const patch = collectSettings(root);
  try {
    await api("/api/config", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patch) });
    const btn = $("#save-all", root);
    btn.textContent = "已保存 ✓";
    setTimeout(() => { btn.textContent = "保存全部设置"; }, 1500);
    await loadConfig();
    pollOnce();
    /* 设置页显式选定了主题 → 清掉本机开关的覆盖，避免"改了没反应" */
    try { localStorage.removeItem(THEME_LS_KEY); } catch (e) { /* ignore */ }
    applyTheme();
    syncThemeSwitch();
    startEinkReload();
  } catch (e) { alert("保存失败: " + e); }
}

/* ================= 首次向导 ================= */
function maybeWizard(st) {
  if (S.wizardDone) return;
  const configured = st.instances.some((i) => i.configured);
  if (configured) { S.wizardDone = true; localStorage.setItem("tm-wizard-done", "1"); return; }
  showWizard();
}
function showWizard() {
  $("#wizard").classList.remove("hidden");
  const defs = S.meta.sourceDefs;
  const body = $("#wizard-body");
  body.innerHTML = Object.entries(defs).map(([type, d]) => `
    <div class="inst-card" data-wtype="${esc(type)}">
      <div class="inst-card-head"><span class="name">${esc(d.name)}</span>
        <select data-wgroup>${d.default_group === "plan"
          ? '<option value="plan" selected>Plan</option><option value="api">API</option>'
          : '<option value="api" selected>API</option><option value="plan">Plan</option>'}</select></div>
      ${(d.help || []).map((h) => `<div class="help-block"><span>${esc(h.text)}</span>${h.url ? `<a href="${esc(h.url)}" target="_blank" rel="noreferrer">查看获取步骤 →</a>` : ""}</div>`).join("")}
      <div class="settings-grid">${(d.fields || []).map((f) =>
        `<div class="field"><label>${esc(f.label)}</label><input type="${f.secret ? "password" : "text"}" data-wcred="${esc(f.name)}" autocomplete="off"></div>`).join("")}
      ${(d.options || []).map((o) => o.choices
        ? `<div class="field"><label>${esc(o.label)}</label><select data-wopt="${esc(o.name)}">${o.choices.map((c) => `<option>${esc(c)}</option>`).join("")}</select></div>`
        : `<div class="field"><label>${esc(o.label)}</label><input type="text" data-wopt="${esc(o.name)}" value="${esc(o.default || "")}"></div>`).join("")}
      </div>
    </div>`).join("");
  $("#wizard-skip").textContent = "保存并完成";
  $("#wizard-skip").onclick = async () => {
    const instances = [];
    $$("[data-wtype]").forEach((card) => {
      const type = card.dataset.wtype;
      const def = defs[type];
      const creds = {};
      let filled = (def.fields || []).some((f) => f.required === false) || (def.fields || []).length === 0;
      $$("[data-wcred]", card).forEach((el) => {
        creds[el.dataset.wcred] = el.value.trim();
        if (el.value.trim()) filled = true;
      });
      if (!filled) return;
      const opts = {};
      $$("[data-wopt]", card).forEach((el) => { opts[el.dataset.wopt] = el.value; });
      instances.push({ id: `${type}-main`, type, name: def.name,
        group: $("[data-wgroup]", card).value, enabled: true,
        interval: def.default_interval, credentials: creds, options: opts });
    });
    if (instances.length) {
      try {
        await api("/api/config", { method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ instances }) });
      } catch (e) { alert("保存失败: " + e); }
    }
    S.wizardDone = true;
    localStorage.setItem("tm-wizard-done", "1");
    $("#wizard").classList.add("hidden");
    pollOnce();
  };
}

/* ================= 页签路由与初始化 ================= */
function switchTab(tab) {
  S.tab = tab;
  document.body.classList.toggle("fit-mode", tab === "dashboard");
  $$(".tab").forEach((el) => el.classList.toggle("active", el.dataset.tab === tab));
  $$(".tab-page").forEach((el) => el.classList.add("hidden"));
  const page = $("#tab-" + tab);
  if (page) page.classList.remove("hidden");
  history.replaceState(null, "", "#" + tab);
  if (tab === "dashboard") renderDashboard();
  else if (tab === "report") renderReport();
  else if (tab === "activity") renderActivity();
  else if (tab === "diag") renderDiag();
  else if (tab === "settings") renderSettings();
}

let _pollTimer = null;
function startPolling() {
  if (_pollTimer) return;
  _pollTimer = setInterval(pollOnce, 60_000);
}

/* 标准 / 墨水屏切换：所有页面共用，只写本机 localStorage，
   不改服务端 settings.theme——iPad 上切墨水屏不会把桌面端也改掉。 */
function syncThemeSwitch() {
  const btn = $("#theme-switch");
  if (!btn) return;
  const on = isEinkTheme();
  btn.classList.toggle("on", on);
  btn.setAttribute("aria-checked", on ? "true" : "false");
  const label = $("#theme-switch-text", btn);
  const text = on ? "墨水屏" : "标准";
  if (label && label.textContent !== text) label.textContent = text;
}
function bindThemeSwitch() {
  const btn = $("#theme-switch");
  if (!btn) return;
  btn.onclick = () => {
    const next = isEinkTheme() ? "dark" : "eink";
    try { localStorage.setItem(THEME_LS_KEY, next); } catch (e) { /* 隐私模式禁写，忽略 */ }
    /* URL ?theme= 的优先级高于本机开关：点开关时解除 URL 固定，
       否则按钮看起来完全没反应（尤其 ?theme=eink&kiosk=1 常驻模式）。 */
    if (THEME_OVERRIDE) {
      THEME_OVERRIDE = null;
      try {
        const url = new URL(location.href);
        url.searchParams.delete("theme");
        history.replaceState(null, "", url.pathname + url.search + url.hash);
      } catch (e) { /* 旧浏览器不支持 replaceState：本页仍按本地开关生效 */ }
    }
    applyTheme();
    syncThemeSwitch();
    startEinkReload();
    /* 墨水屏样式同样照常轮询。墨水屏只是配色，不是另一种刷新策略：
       停掉轮询会让面板一直停在切走前的那份数据，看上去就是"卡片长期不刷新"。
       墨水屏另有 10 分钟一次的整页重载负责清残影，两件事互不冲突。 */
    startPolling();
    pollOnce();
    if (S.status && S.tab === "dashboard") renderDashboard();
  };
  syncThemeSwitch();
}

let _einkTimer = null;
function startEinkReload() {
  if (_einkTimer) { clearTimeout(_einkTimer); _einkTimer = null; }
  if (!isEinkTheme()) return;
  const minutes = (S.status && S.status.settings.einkReloadMinutes) || 10;
  _einkTimer = setTimeout(() => location.reload(), minutes * 60_000);
}

async function init() {
  if (KIOSK) document.documentElement.classList.add("kiosk");
  window.addEventListener("hashchange", () => {
    const tab = (location.hash || "#dashboard").slice(1);
    if (tab !== S.tab) switchTab(tab);
  });
  $("#btn-settings").onclick = () => switchTab("settings");
  $("#btn-refresh").onclick = async () => {
    await api("/api/refresh", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
    setTimeout(pollOnce, 1200);
  };
  $("#btn-alert-test").onclick = async () => {
    if (!("Notification" in window)) return;
    const p = await Notification.requestPermission();
    if (p === "granted") $("#btn-alert-test").classList.add("hidden");
  };
  $("#report-days").onchange = renderReport;
  bindThemeSwitch();
  try {
    await loadMeta();
    await pollOnce();
    startEinkReload();
    if (S.tab !== "dashboard") switchTab(S.tab);  // 支持 #settings 等直链进入
  } catch (e) {
    $("#conn-banner").classList.remove("hidden");
  }
  startPolling();   // 数据源本身按分钟级轮询，界面每分钟同步一次即可（墨水屏样式同此）
  setInterval(advanceAlert, 9_000);   // 通知行内滚动切换（放慢，避免抢注意力）
  // 视口尺寸变化 → 重新计算网格列数与跨度（防抖）
  let _rsTimer = null;
  window.addEventListener("resize", () => {
    clearTimeout(_rsTimer);
    _rsTimer = setTimeout(() => { if (S.status && S.tab === "dashboard") renderDashboard(); }, 180);
  });
  setInterval(() => {  // 每秒刷新倒计时/相对时间
    if (!S.status || S.tab !== "dashboard") return;
    const root = $("#dash-groups");
    refreshCountdowns(root);
    refreshPeakStrips(root);
  }, 1000);
}

if (qs.has("env")) {
  const box = document.createElement("div");
  box.style.cssText = "position:fixed;right:6px;bottom:6px;z-index:99;background:#000c;color:#0ff;" +
    "font:12px/1.5 monospace;padding:6px 10px;border-radius:6px;pointer-events:none";
  const renderEnv = () => {
    const cards = [...document.querySelectorAll(".card")];
    box.textContent = `iw=${innerWidth} ih=${innerHeight} ch=${document.documentElement.clientHeight} ` +
      `dpr=${devicePixelRatio} vh=${getComputedStyle(document.documentElement).getPropertyValue("--vh").trim()} ` +
      `card=${cards[0] ? Math.round(cards[0].getBoundingClientRect().height) : "?"} n=${cards.length}`;
    document.body.appendChild(box);
  };
  // 脚本由 boot.js 动态注入，DOMContentLoaded 可能已触发；同时等首轮数据渲染完再取值
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", renderEnv);
  else renderEnv();
  setTimeout(renderEnv, 6000);
}

window.addEventListener("resize", applyViewportHeight);
window.addEventListener("orientationchange", () => setTimeout(applyViewportHeight, 250));
applyViewportHeight();

/* 回到前台立刻补拉一次。
   iOS Safari 会冻结后台标签页的定时器：切走一段时间再回来，60s 轮询根本不会触发，
   页面就一直显示切走前的那份快照（"卡片长期不刷新"的另一半原因）。
   visibilitychange / pageshow / focus 三个事件各管一条路径：标签页可见、
   从 bfcache 恢复、窗口重新获得焦点。 */
let _resumeTimer = null;
function resumeRefresh() {
  if (!S.status) return;                                          // 首屏还没数据，等 init 的 pollOnce
  if (S.lastDataTs && Date.now() - S.lastDataTs < 30_000) return;  // 刚拉过，别重复打接口
  clearTimeout(_resumeTimer);
  _resumeTimer = setTimeout(() => pollOnce(), 150);
}
document.addEventListener("visibilitychange", () => { if (!document.hidden) resumeRefresh(); });
window.addEventListener("pageshow", resumeRefresh);
window.addEventListener("focus", resumeRefresh);

init();

