/*! TokenMonitor legacy build v=3e5ffe0b7d46 appSha256=998b34e0cbe116d59e601a79e3eb2c6c924cbd1989d588cf20494972c291f214 */
"use strict";
(() => {
  const qs = new URLSearchParams(location.search);
  const KIOSK = qs.has("kiosk");
  let THEME_OVERRIDE = qs.get("theme");
  const THEME_LS_KEY = "tm.theme.device";
  const MASK = "__MASKED__";
  const LIVE_WINDOW_MS = 10 * 6e4;
  const LOADED_VERSION = (() => {
    const src = document.currentScript && document.currentScript.src;
    const m = src && src.match(/(?:app(?:\.legacy)?|boot)\.js\?v=([0-9a-f]+)/);
    return m ? m[1] : null;
  })();
  function applyViewportHeight() {
    const h = Math.min(
      window.innerHeight || 0,
      document.documentElement.clientHeight || 0
    );
    if (h > 0) document.documentElement.style.setProperty("--vh", h + "px");
  }
  const AGG_PROMOTED_KEY = "tm.aggPromoted";
  const AGG_SWAP_FX_MS = 520;
  const S = {
    status: null,
    meta: null,
    config: null,
    tab: (location.hash || "#dashboard").slice(1),
    offset: 0,
    seenAlerts: /* @__PURE__ */ new Set(),
    alertSig: null,
    alertIndex: 0,
    lastDataTs: 0,
    dueAt: {},
    // instance_id → 下次轮询的服务器时间戳（由 nextDueIn 折算，供每秒倒计时）
    aggExpanded: false,
    // 聚合卡"展开其余来源"开关（点按切换，跨轮询保留）
    aggPromotedId: readAggPromotedId(),
    // 从聚合卡点入主卡最后一位的来源（跨轮询/整页重载保留）
    aggSwapFx: null,
    // 最近一次交换的提示动画目标 {inId, outId, token, until}
    wizardDone: localStorage.getItem("tm-wizard-done") === "1"
  };
  const $ = (sel, el) => (el || document).querySelector(sel);
  const $$ = (sel, el) => Array.from((el || document).querySelectorAll(sel));
  function serverNow() {
    return Date.now() + S.offset;
  }
  function clamp(v, lo, hi) {
    return Math.max(lo, Math.min(hi, v));
  }
  function fmtAgo(ts) {
    if (!ts) return "\u2014";
    const d = Math.max(0, serverNow() - ts);
    if (d < 6e4) return Math.floor(d / 1e3) + " \u79D2\u524D";
    if (d < 36e5) return Math.floor(d / 6e4) + " \u5206\u949F\u524D";
    if (d < 864e5) return Math.floor(d / 36e5) + " \u5C0F\u65F6\u524D";
    return Math.floor(d / 864e5) + " \u5929\u524D";
  }
  function fmtDur(ms) {
    if (ms == null || ms <= 0) return "\u5DF2\u5230";
    const s = Math.floor(ms / 1e3);
    if (s >= 86400) return Math.floor(s / 86400) + "\u5929" + Math.floor(s % 86400 / 3600) + "\u65F6";
    if (s >= 3600) return Math.floor(s / 3600) + "\u65F6" + Math.floor(s % 3600 / 60) + "\u5206";
    if (s >= 60) return Math.floor(s / 60) + "\u5206";
    return s + "\u79D2";
  }
  function fmtClock(ms) {
    const d = new Date(ms);
    const p = (n) => String(n).padStart(2, "0");
    return "".concat(p(d.getHours()), ":").concat(p(d.getMinutes()));
  }
  function fmtDateTime(ms) {
    if (!ms) return "\u65F6\u95F4\u672A\u77E5";
    return new Date(ms).toLocaleString("zh-CN", {
      month: "numeric",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false
    });
  }
  function fmtFullDate(ms) {
    if (!ms) return "\u65F6\u95F4\u672A\u77E5";
    const d = new Date(ms);
    const p = (n) => String(n).padStart(2, "0");
    return "".concat(d.getFullYear(), "-").concat(p(d.getMonth() + 1), "-").concat(p(d.getDate()));
  }
  function fmtShortDay(ms) {
    const d = new Date(ms);
    return "".concat(d.getMonth() + 1, "/").concat(d.getDate());
  }
  function fmtMonthDayTime(ms) {
    if (!ms) return "";
    const d = new Date(ms);
    const p = (n) => String(n).padStart(2, "0");
    return "".concat(d.getMonth() + 1, "\u6708").concat(d.getDate(), "\u65E5 ").concat(p(d.getHours()), ":").concat(p(d.getMinutes()));
  }
  function moneyText(amount, currency) {
    if (currency && currency !== "CNY") return "".concat(fmtNum(amount), " ").concat(esc(currency));
    return "\xA5".concat(fmtNum(amount));
  }
  function moneyHtml(v) {
    const s = fmtNum(v);
    const i = s.indexOf(".");
    const intPart = i < 0 ? s : s.slice(0, i);
    const fracPart = i < 0 ? "00" : s.slice(i + 1).padEnd(2, "0");
    return '<span class="amt-int">'.concat(intPart, '</span><span class="amt-frac">.').concat(fracPart, "</span>");
  }
  function fmtCompact(v) {
    const n = Number(v) || 0;
    const abs = Math.abs(n);
    if (abs >= 1e9) return "".concat((n / 1e9).toFixed(2), "B");
    if (abs >= 1e6) return "".concat((n / 1e6).toFixed(abs >= 1e7 ? 1 : 2), "M");
    if (abs >= 1e3) return "".concat((n / 1e3).toFixed(1), "K");
    return String(Math.round(n));
  }
  function fmtNum(v) {
    if (v == null) return "\u2014";
    const n = Number(v);
    if (Math.abs(n) >= 1e6) return "".concat((n / 1e6).toLocaleString("zh-CN", { maximumFractionDigits: 2 }), "M");
    if (Math.abs(n - Math.round(n)) < 5e-3 && Math.abs(n) < 1e5) return String(Math.round(n));
    return n.toLocaleString("zh-CN", { maximumFractionDigits: 2 });
  }
  function fmtAmount(v) {
    const n = Number(v);
    return Number.isFinite(n) ? n.toLocaleString("zh-CN", { maximumFractionDigits: 10 }) : String(v != null ? v : "\u2014");
  }
  function esc(s) {
    return String(s == null ? "" : s).replace(
      /[&<>"']/g,
      (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]
    );
  }
  function mapEntries(pairs) {
    const out = {};
    for (const pair of pairs) out[pair[0]] = pair[1];
    return out;
  }
  function pctClass(p) {
    return p >= 95 ? "crit" : p >= 80 ? "warn" : "";
  }
  function gaugeClass(w, p) {
    if (w.estimated && !w.currentDayExhausted) return "ok";
    return pctClass(p || 0);
  }
  const HEALTH_CLASS = { ok: "ok", warn: "warn", crit: "crit", err: "err" };
  const HEALTH_RANK = { idle: 0, ok: 1, warn: 2, crit: 3, err: 4 };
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
    return !!(entry.lastActivityAt && serverNow() - entry.lastActivityAt < LIVE_WINDOW_MS && entry.state && entry.state.ok);
  }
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
        location.reload();
        return;
      }
      S.dueAt = {};
      for (const inst of st.instances || []) {
        S.dueAt[inst.id] = st.now + (inst.nextDueIn || 0) * 1e3;
      }
      S.lastDataTs = Date.now();
      $("#conn-banner").classList.add("hidden");
      renderAll();
      handleNotifications(st.alerts || []);
      maybeWizard(st);
    } catch (e) {
      $("#conn-banner").classList.remove("hidden");
      if (S.lastDataTs && Date.now() - S.lastDataTs > 10 * 6e4) location.reload();
    }
  }
  async function loadMeta() {
    S.meta = await api("/api/meta");
  }
  async function loadConfig() {
    S.config = await api("/api/config");
  }
  function handleNotifications(alerts) {
    if (!alerts.length || !("Notification" in window)) return;
    if (Notification.permission !== "granted") return;
    for (const a of alerts) {
      if (S.seenAlerts.has(a.id)) continue;
      S.seenAlerts.add(a.id);
      if (S.seenAlerts.size > 200) {
        const oldest = S.seenAlerts.values().next().value;
        S.seenAlerts.delete(oldest);
      }
      try {
        const title = a.label ? "\u{1F7E0} ".concat(a.label) : a.level === "crit" ? "\u{1F534} \u989D\u5EA6\u63A5\u8FD1\u4E0A\u9650" : "\u{1F7E0} \u989D\u5EA6\u8B66\u544A";
        new Notification(title, { body: a.message, tag: a.id });
      } catch (e) {
      }
    }
  }
  function sumNumbers(values) {
    return values.every((v) => v != null) ? values.reduce((a, b) => a + Number(b || 0), 0) : void 0;
  }
  function aggregateWindowStates(states, includeExhausted = false) {
    const grouped = /* @__PURE__ */ new Map();
    for (const st of states) {
      const windows = st.windows || [];
      const active = windows.filter((w) => !w.packageExhausted);
      const pool = includeExhausted ? windows : active.length ? active : windows;
      for (const win of pool) {
        const identity = includeExhausted ? "|".concat(win.packageId || win.model || win.label || "") : "";
        const key = "".concat(win.key || win.label, "|").concat(win.unit || "").concat(identity);
        grouped.set(key, [...grouped.get(key) || [], win]);
      }
    }
    return [...grouped.values()].map((items) => {
      const base = { ...items[0] };
      const used = sumNumbers(items.map((w) => w.used));
      const limit = sumNumbers(items.map((w) => w.limit));
      const remaining = sumNumbers(items.map((w) => w.remaining));
      if (used !== void 0) base.used = used;
      if (limit !== void 0) base.limit = limit;
      if (remaining !== void 0) base.remaining = remaining;
      if (used !== void 0 && limit) {
        base.percent = used / limit * 100;
      } else {
        const percents = items.map((w) => w.percent).filter((v) => v != null);
        if (percents.length === items.length) base.percent = percents.reduce((a, b) => a + b, 0) / percents.length;
      }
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
        if (values !== void 0) base[field] = values;
      }
      const codePercents = items.map((w) => w.codePercent).filter((v) => v != null);
      if (codePercents.length === items.length) {
        base.codePercent = codePercents.reduce((a, b) => a + b, 0) / codePercents.length;
      }
      return base;
    });
  }
  function aggregateUsageStates(states) {
    const grouped = /* @__PURE__ */ new Map();
    for (const st of states) {
      for (const usage of st.usages || []) {
        const key = usage.model || usage.label || "unknown";
        grouped.set(key, [...grouped.get(key) || [], usage]);
      }
    }
    return [...grouped.entries()].map(([model, items]) => {
      const base = { ...items[0], model };
      const tokenFields = [
        "tokens",
        "inputTokens",
        "outputTokens",
        "cacheReadTokens",
        "cacheCreationTokens",
        "requests",
        "successfulRequests",
        "rateLimitedRequests",
        "failedRequests",
        "currentDayTokens",
        "peakDailyTokens"
      ];
      for (const field of tokenFields) {
        const value = sumNumbers(items.map((u) => u[field]));
        if (value !== void 0) base[field] = value;
      }
      const equivalent = sumNumbers(items.map((u) => Number(u.equivalentCostUsd || 0)));
      if (equivalent !== void 0) base.equivalentCostUsd = String(equivalent);
      for (const field of ("firstObservedAt", "lastObservedAt")) {
        const values = items.map((u) => u[field]).filter((v) => v != null);
        if (values.length) base[field] = field === "lastObservedAt" ? Math.max(...values) : Math.min(...values);
      }
      return base;
    }).sort((a, b) => (b.tokens || sumTokenFields(b) || 0) - (a.tokens || sumTokenFields(a) || 0));
  }
  function sumTokenFields(usage) {
    return (usage.inputTokens || 0) + (usage.outputTokens || 0) + (usage.cacheReadTokens || 0) + (usage.cacheCreationTokens || 0);
  }
  function aggregateBalanceStates(states) {
    const grouped = /* @__PURE__ */ new Map();
    for (const st of states) {
      for (const bal of st.balances || []) {
        const key = "".concat(bal.label, "|").concat(bal.currency || "");
        grouped.set(key, [...grouped.get(key) || [], bal]);
      }
    }
    return [...grouped.values()].map((items) => {
      const base = { ...items[0] };
      const amount = sumNumbers(items.map((b) => b.amount));
      if (amount !== void 0) base.amount = amount;
      const detailMap = /* @__PURE__ */ new Map();
      for (const bal of items) {
        for (const d of bal.detail || []) {
          detailMap.set(d.label, (detailMap.get(d.label) || 0) + Number(d.amount || 0));
        }
      }
      base.detail = [...detailMap.entries()].map(([label, value]) => ({ label, amount: value }));
      return base;
    });
  }
  const PERIOD_BY_KEY = {
    five_hour: 300,
    hourly: 60,
    daily: 1440,
    observed_peak: 1440,
    weekly: 10080,
    monthly: 43200,
    monthly_total: 43200,
    member_cycle: 43200
  };
  function periodMinutes(w) {
    if (!w) return 999999;
    if (w.periodMinutes != null && isFinite(Number(w.periodMinutes))) return Number(w.periodMinutes);
    const byKey = PERIOD_BY_KEY[w.key];
    if (byKey) return byKey;
    const label = String(w.label || "");
    let m;
    if (m = label.match(/(\d+(?:\.\d+)?)\s*分钟/)) return Number(m[1]);
    if (m = label.match(/(\d+(?:\.\d+)?)\s*小时/)) return Number(m[1]) * 60;
    if (m = label.match(/(\d+(?:\.\d+)?)\s*天/)) return Number(m[1]) * 1440;
    if (/每周|周额度|7\s*天/.test(label)) return 10080;
    if (/每月|月度|一个?月|MCP 调用/.test(label)) return 43200;
    if (/每日|每天|当日|今日/.test(label)) return 1440;
    if (w.subscribeAt && w.resetAt && w.resetAt > w.subscribeAt) {
      return Math.round((w.resetAt - w.subscribeAt) / 6e4);
    }
    return 999999;
  }
  const MERGED_CARD_TYPES = { scnet: true, scnet_token_plan: true };
  function cardKeyOf(entry) {
    return MERGED_CARD_TYPES[entry.type] ? entry.type : entry.id;
  }
  function groupInstances(entries) {
    const groups = /* @__PURE__ */ new Map();
    for (const entry of entries) {
      if (!entry.configured || !entry.state) continue;
      const key = cardKeyOf(entry);
      groups.set(key, [...groups.get(key) || [], entry]);
    }
    return [...groups.entries()].map(([key, items]) => {
      const type = items[0].type;
      const states = items.map((i) => i.state).filter(Boolean);
      const statusRank = { ok: 0, stale: 1, partial: 2, rate_limited: 2, blocked: 3, auth_error: 4, error: 5 };
      const state = { ...states.find((s) => s.ok) || states[0] };
      state.windows = aggregateWindowStates(states, type === "scnet" && !tabletLayout()).sort((a, b) => periodMinutes(a) - periodMinutes(b));
      state.usages = aggregateUsageStates(states);
      state.balances = aggregateBalanceStates(states);
      state.fetchedAt = Math.max(...states.map((s) => s.fetchedAt || 0)) || void 0;
      state.latencyMs = Math.round(states.reduce((a, s) => a + (s.latencyMs || 0), 0) / states.length);
      state.ok = states.some((s) => s.ok);
      if (state.ok && !states.every((s) => s.ok)) {
        state.status = "partial";
      } else {
        state.status = states.map((s) => s.status || "error").sort((a, b) => (statusRank[b] || 9) - (statusRank[a] || 9))[0];
      }
      if (!state.ok) state.error = states.map((s) => s.error).filter(Boolean).join("\uFF1B") || state.error;
      return {
        id: key,
        type,
        name: items[0].name,
        group: items[0].group,
        enabled: true,
        configured: true,
        state,
        health: worstHealth(items),
        instanceIds: items.map((i) => i.id),
        instanceCount: items.length,
        interval: Math.min(...items.map((i) => i.interval || 300)),
        lastActivityAt: Math.max(...items.map((i) => i.lastActivityAt || 0)) || null,
        nextDueIn: Math.min(...items.map((i) => i.nextDueIn || 0))
      };
    });
  }
  function orderedInstances(instances) {
    const list = instances.slice();
    const order = S.config && S.config.manual_order || S.status.settings.manualOrder || [];
    const rank = (entry) => {
      const direct = order.indexOf(entry.id);
      if (direct !== -1) return direct;
      const member = (entry.instanceIds || [entry.id]).map((id) => order.indexOf(id)).filter((i) => i !== -1);
      return member.length ? Math.min(...member) : 999;
    };
    if (S.status.settings.ordering === "manual") {
      return list.sort((a, b) => rank(a) - rank(b));
    }
    return list.sort((a, b) => {
      const ta = a.lastActivityAt || 0, tb = b.lastActivityAt || 0;
      if (ta && tb && ta !== tb) return tb - ta;
      if (ta && !tb) return -1;
      if (!ta && tb) return 1;
      return rank(a) - rank(b);
    });
  }
  function sortAggMembers(list) {
    return list.map((m, i) => [m, i]).sort((a, b) => {
      const ta = a[0].lastActivityAt || 0, tb = b[0].lastActivityAt || 0;
      if (ta !== tb) return tb - ta;
      return a[1] - b[1];
    }).map((pair) => pair[0]);
  }
  function renderAll() {
    applyTheme();
    renderSummary();
    if (S.tab === "dashboard") renderDashboard();
  }
  function deviceTheme() {
    try {
      const value = localStorage.getItem(THEME_LS_KEY);
      return value === "dark" || value === "eink" ? value : null;
    } catch (e) {
      return null;
    }
  }
  function currentTheme() {
    return THEME_OVERRIDE || deviceTheme() || S.status && S.status.settings.theme || S.config && S.config.theme || "dark";
  }
  function isEinkTheme() {
    return currentTheme() === "eink";
  }
  function applyTheme() {
    document.documentElement.dataset.theme = currentTheme();
    syncThemeSwitch();
  }
  function renderSummary() {
    const chips = [];
    let liveCount = 0, errCount = 0;
    for (const inst of S.status.instances) {
      if (!inst.enabled) continue;
      if (isLive(inst)) liveCount++;
      if (inst.configured && (inst.health || {}).level === "err") errCount++;
    }
    const critCount = (S.status.alerts || []).filter((a) => a.level === "crit").length;
    if (liveCount) chips.push('<span class="chip" style="border-color:var(--accent)"><b style="color:var(--accent)">\u25CF '.concat(liveCount, "</b> \u8FD1\u671F\u6D3B\u8DC3</span>"));
    if (critCount) chips.push('<span class="chip crit"><b>'.concat(critCount, "</b> \u63A5\u8FD1\u4E0A\u9650</span>"));
    if (errCount) chips.push('<span class="chip warn"><b>'.concat(errCount, "</b> \u5F02\u5E38</span>"));
    $("#summary-chips").innerHTML = chips.join("");
  }
  function alertStripHtml(a) {
    const label = a.label || (a.level === "crit" ? "\u63A5\u8FD1\u4E0A\u9650" : "\u8B66\u544A");
    return '<div class="alert-strip '.concat(esc(a.level || ""), '">') + '<b class="alert-lv">'.concat(esc(label), "</b>") + '<span class="alert-msg" title="'.concat(esc(a.message), '">').concat(esc(a.message), "</span>") + '<span class="alert-ts muted">'.concat(fmtAgo(a.ts), "</span></div>");
  }
  function applyAlertOffset(animate) {
    const track = $("#dash-alerts .alert-track");
    if (!track || !track.children.length) return;
    const n = track.children.length;
    if (S.alertIndex >= n) S.alertIndex = 0;
    const h = track.children[0].offsetHeight;
    if (!animate) track.style.transition = "none";
    track.style.transform = "translateY(".concat(-S.alertIndex * h, "px)");
    if (!animate) requestAnimationFrame(() => {
      track.style.transition = "";
    });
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
    if (sig !== S.alertSig) {
      S.alertSig = sig;
      if (S.alertIndex >= list.length) S.alertIndex = 0;
      box.innerHTML = '<div class="alert-track">'.concat(list.map(alertStripHtml).join(""), "</div>");
      applyAlertOffset(false);
    }
  }
  function advanceAlert() {
    const list = S.status && S.status.alerts || [];
    if (list.length < 2) return;
    S.alertIndex = (S.alertIndex + 1) % list.length;
    applyAlertOffset(true);
  }
  function tabletLayout() {
    const w = window.innerWidth, h = window.innerHeight;
    return w >= 1e3 && w <= 1080 && w > h && h >= 560;
  }
  function shortDesktopLayout() {
    return typeof window.matchMedia === "function" && window.matchMedia("(min-width: 1081px) and (max-height: 780px)").matches;
  }
  function dashboardGridPlan(count) {
    if (tabletLayout()) {
      const columns2 = Math.min(2, count);
      const rows2 = Math.max(1, Math.ceil(Math.min(count, 4) / columns2));
      return { columns: columns2, rows: rows2, blank: Math.max(0, columns2 * rows2 - Math.min(count, 4)) };
    }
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
      name: inst.name,
      group: inst.group,
      ok: st.ok,
      status: st.status,
      err: st.error,
      fetched: st.fetchedAt,
      windows: st.windows,
      balances: st.balances,
      usages: st.usages,
      extras: st.extras,
      bills: st.bills,
      quality: st.quality,
      refresh: st.refresh,
      live: isLive(inst),
      last: inst.lastActivityAt,
      health: inst.health,
      count: inst.instanceCount
    });
  }
  function readAggPromotedId() {
    try {
      const value = sessionStorage.getItem(AGG_PROMOTED_KEY);
      return value || null;
    } catch (e) {
      return null;
    }
  }
  function setAggPromotedId(id) {
    S.aggPromotedId = id || null;
    try {
      if (S.aggPromotedId) sessionStorage.setItem(AGG_PROMOTED_KEY, S.aggPromotedId);
      else sessionStorage.removeItem(AGG_PROMOTED_KEY);
    } catch (e) {
    }
  }
  function mainCardLimit() {
    return tabletLayout() ? 3 : 7;
  }
  function aggregateGroup(members) {
    return {
      id: "__aggregate",
      type: "__aggregate",
      name: "\u5176\u5B83\u6765\u6E90",
      group: "plan",
      instanceIds: members.map((g) => (g.instanceIds || [g.id])[0]),
      members
    };
  }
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
        if (outIndex >= maxRows) out.expanded = true;
      }
      out.groups = rest.slice(0, limit - 1).concat([promoted, aggregateGroup(sortedAgg)]);
      out.promotedId = promoted.id;
    } else {
      out.groups = ordered.slice(0, limit).concat(
        [aggregateGroup(sortAggMembers(ordered.slice(limit)))]
      );
    }
    return out;
  }
  function applyAggSwapFx(root) {
    const fx = S.aggSwapFx;
    if (!fx) return;
    if (Date.now() >= fx.until) {
      S.aggSwapFx = null;
      return;
    }
    const card = root.querySelector('.card[data-inst="'.concat(CSS.escape(fx.inId), '"]'));
    const agg = root.querySelector('.card[data-inst="__aggregate"]');
    if (card && !card.classList.contains("swap-in")) card.classList.add("swap-in");
    if (agg && !agg.classList.contains("swap-pulse")) agg.classList.add("swap-pulse");
    if (!fx.outId || !agg) return;
    const row = agg.querySelector('.agg-row[data-agg-member="'.concat(CSS.escape(fx.outId), '"]'));
    if (!row || row.classList.contains("swap-out")) return;
    row.classList.add("swap-out");
    const list = agg.querySelector(".agg-list");
    if (list && list.scrollHeight > list.clientHeight) {
      const rr = row.getBoundingClientRect();
      const lr = list.getBoundingClientRect();
      if (rr.top < lr.top) list.scrollTop -= lr.top - rr.top + 4;
      else if (rr.bottom > lr.bottom) list.scrollTop += rr.bottom - lr.bottom + 4;
    }
  }
  let aggFxSeq = 0;
  let aggFxTimer = null;
  function promoteAggregateSource(id) {
    if (!id) return;
    const mainCards = $$("#dash-groups .card[data-inst]").filter((c) => c.dataset.inst !== "__aggregate");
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
      $$("#dash-groups .swap-in, #dash-groups .swap-pulse, #dash-groups .agg-row.swap-out").forEach((el) => el.classList.remove("swap-in", "swap-pulse", "swap-out"));
    }, AGG_SWAP_FX_MS + 80);
  }
  function renderDashboard() {
    const root = $("#dash-groups");
    renderAlerts();
    const enabled = S.status.instances.filter((i) => i.enabled);
    let groups = orderedInstances(groupInstances(enabled));
    const swapFx = S.aggSwapFx;
    const split = dashboardGroups(
      groups,
      mainCardLimit(),
      S.aggPromotedId,
      S.aggExpanded,
      swapFx && swapFx.outId,
      aggMaxRows()
    );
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
    const cards = groups.map((inst, index) => inst.type === "__aggregate" ? aggregateCardHtml(inst) : cardHtml(inst, {
      featured: index === featuredIndex && plan.blank > 0,
      span: spans[index],
      compact: density === "compact",
      tablet: tabletLayout(),
      shortDesktop
    }));
    const sigs = groups.map(cardSignature);
    const shellSig = JSON.stringify({
      cols: plan.columns,
      rows: plan.rows,
      density,
      featuredIndex,
      spans,
      ids: groups.map((g) => g.id),
      promoted: S.aggPromotedId,
      tablet: tabletLayout(),
      shortDesktop,
      ordering: S.status.settings.ordering,
      pending: pending.map((i) => [i.id, i.name, i.group]),
      disabled: disabled.map((i) => [i.id, i.name])
    });
    if (root.dataset.shellSig === shellSig) {
      groups.forEach((inst, index) => {
        const old = root.querySelector('.card[data-inst="'.concat(CSS.escape(inst.id), '"]'));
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
        html = '<div class="dash-grid '.concat(density, '" style="--cols:').concat(plan.columns, ";--rows:").concat(plan.rows, '">') + cards.join("") + "</div>";
      } else {
        html = '<div class="empty-dashboard">\u6682\u65E0\u5DF2\u914D\u7F6E\u6765\u6E90\uFF0C\u8BF7\u5148\u5728\u8BBE\u7F6E\u9875\u5B8C\u6210\u914D\u7F6E\u3002</div>';
      }
      if (pending.length) {
        html += '<div class="pending-line"><span>\u5F85\u914D\u7F6E</span>'.concat(pending.slice(0, 3).map((inst) => '<button class="setup-item" data-open-settings="'.concat(esc(inst.id), '">').concat(esc(inst.name), "<small>").concat(inst.group === "api" ? "API" : "Plan", "</small></button>")).join("")).concat(pending.length > 3 ? "<span>\u53E6 ".concat(pending.length - 3, " \u9879</span>") : "", "</div>");
      }
      if (disabled.length) {
        html += '<div class="disabled-line">\u5DF2\u505C\u7528\uFF1A'.concat(disabled.map((d) => esc(d.name)).join("\u3001"), "</div>");
      }
      root.innerHTML = html;
      root.dataset.shellSig = shellSig;
      groups.forEach((inst, index) => {
        const el = root.querySelector('.card[data-inst="'.concat(CSS.escape(inst.id), '"]'));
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
    const extras = st && st.extras || {};
    const packages = Array.isArray(extras.packages) ? extras.packages : [];
    const active = packages.filter((p) => Number(p && p.remainingTokens) > 0);
    if (!active.length) return "";
    const expiries = active.map((p) => Date.parse(String(p && p.expireTime || ""))).filter((v) => Number.isFinite(v));
    const nearest = expiries.length ? Math.min.apply(null, expiries) : null;
    return "\u6709\u6548\u989D\u5EA6\u5305 ".concat(active.length, " \u4E2A") + (nearest ? " \xB7 \u6700\u8FD1 ".concat(fmtShortDay(nearest), " \u5230\u671F") : "");
  }
  function scnetParts(st, instanceCount = 1) {
    const total = scnetTotalRemaining(st);
    if (total == null) return gaugeParts(st);
    const extras = st && st.extras || {};
    const account = String(extras.scnetAccount || "B").toUpperCase();
    const accountLabel = instanceCount > 1 ? "A+B \u5408\u5E76" : "\u8D26\u53F7 ".concat(account);
    const rows = (st.windows || []).filter((w) => (!w.unit || w.unit === "tokens") && w.remaining != null).map((w) => {
      const model = w.model || w.label || "\u989D\u5EA6";
      const remaining = Number(w.remaining) || 0;
      const used = Number(w.used) || 0;
      const limit = w.limit != null ? Number(w.limit) : null;
      const rawPercent = w.percent != null ? Number(w.percent) : limit ? used / limit * 100 : 0;
      const percent = Number.isFinite(rawPercent) ? Math.max(0, Math.min(100, rawPercent)) : 0;
      const exhausted = Boolean(w.packageExhausted) || remaining <= 0;
      const expire = w.resetAt ? "".concat(fmtShortDay(w.resetAt), " ").concat(w.expiryOnly ? "\u5230\u671F" : "\u91CD\u7F6E") : "";
      const usage = limit != null ? "\u5DF2\u7528 ".concat(fmtNum(used), " / \u5171 ").concat(fmtNum(limit), " tokens") : "\u5DF2\u7528 ".concat(fmtNum(used), " tokens");
      const right = [exhausted ? "\u5DF2\u8017\u5C3D" : "", expire].filter(Boolean).join(" \xB7 ");
      const title = "".concat(model, " \xB7 \u5269\u4F59 ").concat(fmtNum(remaining), " tokens \xB7 ").concat(usage) + (expire ? " \xB7 ".concat(expire) : "") + (w.packageExhausted ? " \xB7 \u5F53\u524D\u5305\u5DF2\u8017\u5C3D" : "");
      return '<div class="win-mini scnet-mini'.concat(exhausted ? " exhausted" : "", '" title="').concat(esc(title), '">') + '<span class="wm-label scnet-model-name">'.concat(esc(model), "</span>") + '<span class="wm-val scnet-remain">\u5269 '.concat(fmtNum(remaining), "</span>") + '<div class="scnet-detail">' + '<div class="wm-bar scnet-bar"><div class="wm-fill '.concat(gaugeClass(w, percent), '" ') + 'style="width:'.concat(percent, '%"></div></div>') + '<div class="scnet-sub"><span>'.concat(esc(usage), "</span>") + "<span>".concat(esc(right), "</span></div>") + "</div></div>";
    }).join("");
    const footnoteText = instanceCount > 1 ? "\u591A\u8D26\u53F7\u989D\u5EA6\u5408\u5E76\u663E\u793A \xB7 \u989D\u5EA6\u5305\u5230\u671F\u540E\u5931\u6548" : scnetPackageSummary(st);
    const footnote = footnoteText ? '<div class="scnet-footnote">'.concat(esc(footnoteText), "</div>") : "";
    const zone = '<div class="gauge-zone scnet-zone">\n    <div class="scnet-total">\n      <span class="scnet-total-label">\u5269\u4F59\u603B token</span>\n      <span class="scnet-total-value">'.concat(fmtNum(total), '<small> tokens</small></span>\n      <span class="scnet-total-sub">').concat(esc(accountLabel), " \xB7 \u6BCF\u65E5\u9886\u53D6\uFF0C\u989D\u5EA6\u6EDA\u52A8</span>\n    </div>\n  </div>");
    return { zone, minis: rows + footnote };
  }
  function aggCoreValue(inst) {
    const st = inst.state || {};
    if (inst.type === "scnet") {
      const total = scnetTotalRemaining(st);
      if (total != null) return "\u5269 ".concat(fmtNum(total), " tokens");
    }
    const core = displayOf(st).coreValue || "\u2014";
    if (!String(core).startsWith("\u5DF2\u7528 ")) return core;
    const percents = (st.windows || []).filter((w) => w.alertable !== false && w.percent != null && w.percent !== "").map((w) => Number(w.percent)).filter((v) => Number.isFinite(v));
    if (!percents.length) return core;
    return "\u5DF2\u7528 ".concat(ringNumber(Math.max(...percents)).text, "%");
  }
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
      const last = m.lastActivityAt ? "\u4E0A\u6B21\u8C03\u7528 ".concat(fmtAgo(m.lastActivityAt)) : "\u6682\u65E0\u8C03\u7528\u8BB0\u5F55";
      const quality = [
        hb.success24h != null ? "24h ".concat(hb.success24h, "%") : "",
        hb.avgLatencyMs != null ? "".concat(fmtNum(hb.avgLatencyMs), "ms") : ""
      ].filter(Boolean).join(" \xB7 ");
      const burn = (() => {
        const be = ((m.state || {}).extras || {}).burnEstimate;
        if (!be || be.perDay == null) return "";
        if (be.perDay === 0) return " \xB7 \u65E0\u6D88\u8017";
        return " \xB7 \u65E5\u8017 ".concat(be.currency === "CNY" ? "\xA5" : "").concat(fmtAmount(be.perDay));
      })();
      const metrics = quality + burn;
      const accountState = ["unsubscribed", "unconfigured"].includes((m.state || {}).status);
      const line2 = metrics || (accountState ? "\xA0" : "\u6682\u65E0\u6570\u636E");
      const line2Title = metrics || (accountState ? "" : "\u6682\u65E0\u6570\u636E");
      return '<div class="agg-row" data-agg-member="'.concat(esc(m.id), '"><div class="agg-main">') + '<button class="agg-name" type="button" data-agg-pick="'.concat(esc(m.id), '" title="').concat(esc(m.name), ' \xB7 \u70B9\u51FB\u6362\u5165\u4E3B\u5361">').concat(esc(m.name), "</button>") + '<b class="agg-val">'.concat(aggCoreValue(m), "</b></div>") + '<div class="agg-line2" title="'.concat(esc(line2Title), '">').concat(esc(line2), "</div>") + '<div class="agg-line3"><span class="agg-last">'.concat(esc(last), "</span>") + '<button class="tag grp-plan agg-diag" data-refresh-one="'.concat(esc(diagId), '">\u66F4\u65B0</button></div></div>');
    }).join("");
    const hidden = members.length - maxRows;
    const toggle = hidden > 0 ? '<button class="agg-toggle" data-agg-toggle>'.concat(expanded ? "\u6536\u8D77" : "\u5C55\u5F00\u5176\u4F59 ".concat(hidden, " \u4E2A\u6765\u6E90"), "</button>") : "";
    return '<article class="card aggregate" data-inst="__aggregate" style="grid-column:span 1">\n    <div class="card-head"><div class="card-title"><div class="name">\u5176\u5B83\u6765\u6E90</div>\n      <div class="sub"><span class="sub-time">\u5171 '.concat(members.length, ' \u4E2A \xB7 \u70B9\u540D\u79F0\u6362\u5165\u4E3B\u5361</span></div></div></div>\n    <div class="card-body"><div class="agg-list').concat(expanded ? " expanded" : "").concat(hidden > 0 ? " has-toggle" : "", '">').concat(rows, "</div>").concat(toggle, "</div>\n  </article>");
  }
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
    const cls = ["card", live || options.featured ? "featured" : "", dc === "crit" ? "crit" : ""].filter(Boolean).join(" ");
    const memberIds = inst.instanceIds || [inst.id];
    let body = "";
    if (!st) {
      body = '<div class="card-note-empty">\u7B49\u5F85\u9996\u6B21\u66F4\u65B0\u2026</div>';
    } else if (!st.ok) {
      const idle = st.status === "unconfigured" || st.status === "unsubscribed";
      const reason = esc(String((st.extras || {}).apiNotice || st.error || "\u6570\u636E\u83B7\u53D6\u5931\u8D25").slice(0, 90));
      body = idle ? '<div class="card-note-empty">'.concat(reason, "</div>") : '<div class="card-error">'.concat(reason, '\uFF08\u670D\u52A1\u4F1A\u81EA\u52A8\u91CD\u8BD5\uFF09<button class="linklike" data-diag="').concat(esc(memberIds[0]), '">\u67E5\u770B\u8BCA\u65AD</button></div>');
    } else {
      const parts = inst.type === "scnet" ? scnetParts(st, inst.instanceCount || 1) : gaugeParts(st, { skipDup: options.featured && options.compact, tablet: options.tablet });
      const peak = inst.type === "bigmodel_plan" ? glmPeakHtml() : "";
      body = '<div class="card-body">'.concat(parts.zone, '<div class="card-secondary">').concat(parts.minis).concat(walletHtml(st)).concat(providerDetailsHtml(st, inst, { tablet: options.tablet || options.shortDesktop }), "</div>").concat(peak, "</div>");
    }
    const snapshotStale = Boolean(st && (st.extras || {}).snapshotStale);
    const showStatus = snapshotStale || st && st.status === "stale";
    const snapAgeMin = st && (st.extras || {}).snapshotAgeSeconds ? Math.round(st.extras.snapshotAgeSeconds / 60) : null;
    const statusTag = showStatus ? '<span class="tag status-stale" title="\u6765\u6E90\u662F\u5BA2\u6237\u7AEF\u5386\u53F2\u5FEB\u7167'.concat(snapAgeMin != null ? "\uFF0C\u8DDD\u4ECA\u7EA6 ".concat(snapAgeMin, " \u5206\u949F") : "", '\uFF1B\u4E0A\u65B9\u201C\u66F4\u65B0\u201D\u6307\u672C\u6B21\u8BFB\u53D6\u65F6\u95F4">\u5FEB\u7167\u8F83\u65E7</span>') : "";
    const countTag = inst.instanceCount > 1 && inst.type !== "scnet" ? '<span class="tag">\xD7'.concat(inst.instanceCount, "</span>") : "";
    const periodEnd = st && st.extras && st.extras.planPeriod && st.extras.planPeriod.endsAt;
    return '<article class="'.concat(cls, '" style="grid-column:span ').concat(options.span || 1, '"\n    data-inst="').concat(esc(inst.id), '" data-type="').concat(esc(inst.type), '" draggable="').concat(S.status.settings.ordering === "manual", '">\n    <div class="card-head">\n      <div class="card-title">\n        <div class="name" title="').concat(esc(inst.name), '">').concat(esc(inst.name), '</div>\n        <div class="sub"><span class="dot ').concat(dc, '"></span>\n          <span class="sub-time"><span class="upd-prefix">\u66F4\u65B0 </span><span data-ago-ts="').concat(st ? st.fetchedAt : 0, '">').concat(st ? fmtAgo(st.fetchedAt) : "\u2014", '</span></span>\n          <span class="sub-time" data-nextpoll-i="').concat(esc(memberIds.join(",")), '"></span>\n          <span class="tag grp-').concat(inst.group === "api" ? "api" : "plan", '">').concat(inst.group === "api" ? "API" : "Plan", "</span>\n          ").concat(st && st.refresh ? '<span class="tag rf-'.concat(esc(st.refresh.mode), '" title="\u4E0A\u6B21\u5237\u65B0\u5931\u8D25\uFF0C\u6CBF\u7528\u4E0A\u6B21\u6570\uFF1B\u5C06\u81EA\u52A8\u91CD\u8BD5">').concat(st.refresh.mode === "retrying" ? "\u66F4\u65B0\u4E2D" : "\u66F4\u65B0\u5931\u8D25", "</span>") : "", "\n          ").concat(countTag).concat(statusTag, "\n        </div>\n      </div>\n    </div>\n    ").concat(rateLineHtml(st), "\n    ").concat(body, "\n    ").concat(hbLineHtml(st, periodEnd), '\n    <div class="card-foot">\n      ').concat(displayOf(st).trackActivity ? '<span class="activity-line">'.concat(inst.lastActivityAt ? '\u4E0A\u6B21\u8C03\u7528 <b data-ago-ts="'.concat(inst.lastActivityAt, '">').concat(fmtAgo(inst.lastActivityAt), "</b>") : "\u6682\u65E0\u8C03\u7528\u8BB0\u5F55", "</span>") : "", '\n      <span class="foot-links">\n        ').concat(displayOf(st).hasProbe ? '<button class="linklike" title="\u5BF9\u8BE5\u6765\u6E90\u53D1\u8D77\u4E00\u6B21\u771F\u5B9E\u63A8\u7406\u63A2\u6D4B\uFF08\u4F1A\u4EA7\u751F\u5C11\u91CF token\uFF09" data-probe="'.concat(esc(memberIds[0]), '" data-probe-kind="').concat(esc(inst.type), '">').concat(esc(displayOf(st).probeLabel || "\u624B\u52A8\u63A2\u6D4B"), "</button>") : "", '\n        <button class="linklike" data-diag="').concat(esc(memberIds[0]), '">\u8BCA\u65AD</button>\n        <button class="linklike" data-refresh-one="').concat(esc(memberIds.join(",")), '">\u7ACB\u5373\u66F4\u65B0</button>\n      </span>\n    </div>\n  </article>');
  }
  function ringNumber(rawPercent) {
    const v = Math.max(0, Number(rawPercent) || 0);
    if (!Number.isFinite(v)) return { text: "\u2014", value: 0, decimals: 0 };
    const rounded = Math.min(100, Math.round(v));
    return { text: String(rounded), value: rounded, decimals: 0 };
  }
  function roundPercentNull(rawPercent) {
    return rawPercent == null || !Number.isFinite(Number(rawPercent));
  }
  function resetLabelOf(w) {
    return w.resetLabel || (w.expiryOnly ? "\u5230\u671F" : "\u91CD\u7F6E");
  }
  function resetTitleOf(w) {
    const note = w.resetEstimated ? "\uFF08\u7EA6\uFF1A\u5B98\u65B9\u672A\u8FD4\u56DE\uFF0C\u6309\u4E0A\u6B21\u5DF2\u77E5\u91CD\u7F6E\u65F6\u95F4\u63A8\u7B97\uFF09" : "";
    if (w.resetTitle) return "".concat(w.resetTitle, "\uFF1A").concat(fmtFullDate(w.resetAt), " ").concat(fmtClock(w.resetAt)).concat(note);
    return "\u91CD\u7F6E\u5012\u8BA1\u65F6".concat(note);
  }
  function gaugeParts(st, opts = {}) {
    const wins = st.windows || [];
    if (!wins.length) return { zone: "", minis: "" };
    const w = wins[0];
    const hasPercent = w.percent != null && w.percent !== "" && Number.isFinite(Number(w.percent));
    const rawPercent = hasPercent ? Number(w.percent) : 0;
    const p = clamp(rawPercent, 0, 100);
    const ringFmt = ringNumber(rawPercent);
    const shownUsed = ringFmt.value;
    const shownRemain = Math.round((100 - shownUsed) * Math.pow(10, ringFmt.decimals)) / Math.pow(10, ringFmt.decimals);
    const remainDecimals = ringFmt.decimals;
    const cls = gaugeClass(w, p || 0);
    const r = 34, c = 2 * Math.PI * r;
    const dash = (c * p / 100).toFixed(1);
    const observedPeak = w.key === "observed_peak" && w.alertable === false;
    const denomTxt = !observedPeak && w.alertable !== false && w.remaining != null && w.limit != null && w.unit !== "%" ? ' <span class="rs-limit">\xB7 \u5171 '.concat(fmtNum(w.limit), "</span>") : "";
    const remainTxt = observedPeak ? "\u4ECA\u65E5 <b>".concat(fmtCompact(w.currentDayTokens), "</b>").concat(w.limit != null ? " / ".concat(fmtCompact(w.limit)) : "", " tokens") : w.alertable === false ? '<span class="rs-estimate">\u4F4E\u7F6E\u4FE1\u5EA6\u4F30\u7B97 \xB7 \u7F51\u9875/CLI \u7CBE\u786E\u503C\u4F18\u5148</span>' : '<span class="rs-remain" title="'.concat(w.remaining != null ? "\u5269 ".concat(fmtNum(w.remaining), " ").concat(w.unit || "").concat(w.limit != null ? " \xB7 \u5171 ".concat(fmtNum(w.limit)) : "") : "", '">\u5269 <b>').concat(shownRemain.toFixed(remainDecimals), "%</b></span>");
    const reset = w.resetAt ? '<span class="rs-reset" title="'.concat(esc(resetTitleOf(w)), '"><b data-cd="').concat(w.resetAt, '">').concat(fmtDur(w.resetAt - serverNow()), "</b>\u540E").concat(esc(resetLabelOf(w))).concat(w.resetEstimated ? '<i class="approx">\xB7\u7EA6</i>' : "", "</span>") : "";
    const burn = burnHtml(w);
    const meta = reset || burn ? '<span class="rs-meta'.concat(reset ? " has-reset" : "", '">').concat(reset).concat(burn, "</span>") : "";
    const numFont = ringFmt.text === "100" ? 26 : 28;
    const baseY = (42 + numFont * 0.36).toFixed(1);
    const ringText = roundPercentNull(rawPercent) ? "\u2014" : '<tspan class="ring-digits">'.concat(ringFmt.text, '</tspan><tspan class="ring-pct">%</tspan>');
    const usedText = roundPercentNull(rawPercent) ? "\u53C2\u8003\u4E0D\u8DB3" : "\u5DF2\u7528 <b>".concat(ringFmt.text, "%</b>");
    const zone = '<div class="gauge-zone">\n      <svg class="ring" viewBox="0 0 84 84" role="img"\n        aria-label="'.concat(esc(w.label), " ").concat(roundPercentNull(rawPercent) ? "\u6682\u65E0\u53C2\u8003\u767E\u5206\u6BD4" : "\u5DF2\u7528 ".concat(ringFmt.text, "%\uFF0C\u5269 ").concat(shownRemain.toFixed(remainDecimals), "%"), '">\n        <circle class="ring-track" cx="42" cy="42" r="').concat(r, '"></circle>\n        <circle class="ring-fill ').concat(cls, '" cx="42" cy="42" r="').concat(r, '"\n          stroke-dasharray="').concat(p > 0 ? dash + " " + (c - dash).toFixed(1) : "0 " + c.toFixed(1), '"\n          transform="rotate(-90 42 42)"></circle>\n        <text class="ring-num" x="42" y="').concat(baseY, '" text-anchor="middle"\n          style="font-size:').concat(numFont, 'px">').concat(ringText, '</text>\n      </svg>\n      <div class="ring-side">\n        <div class="rs-head">\n          <span class="rs-label" title="').concat(esc(w.label), '">').concat(esc(w.label), "</span>\n          ").concat(usedText ? '<span class="rs-used-pct">'.concat(usedText, "</span>") : "", "\n        </div>\n        ").concat(remainTxt ? '<span class="rs-main">'.concat(remainTxt, "</span>") : '<span class="rs-main">'.concat(usedText, "</span>"), "\n        ").concat(meta, "\n      </div>\n    </div>");
    const hiRes = window.innerWidth >= 1e3 && window.innerHeight >= 700;
    const dupMain = hiRes && !opts.skipDup && !observedPeak && w.alertable !== false;
    const miniList = dupMain ? [w, ...wins.slice(1, 3)] : wins.slice(1, 4);
    const minis = miniList.map(winMiniHtml).join("") + periodEndFootnoteHtml(st);
    return { zone, minis };
  }
  function periodEndFootnoteHtml(st) {
    const extras = st && st.extras || {};
    const at = Number(extras.periodEnd) || 0;
    if (!at) return "";
    const title = "\u5957\u9910\u5230\u671F\u7EED\u8D39\u65E5\uFF08\u5B98\u65B9 period_end\uFF0C\u8BA1\u8D39\u5468\u671F\u7ED3\u675F/\u7EED\u8D39\u65E5\uFF1B\u4E0D\u662F\u6708\u5EA6\u989D\u5EA6\u91CD\u7F6E\u65F6\u95F4\uFF09\uFF1A".concat(fmtFullDate(at), " ").concat(fmtClock(at));
    return '<div class="win-footnote" title="'.concat(esc(title), '">\u5957\u9910\u5230\u671F\u7EED\u8D39\u65E5 ').concat(fmtFullDate(at), ' \xB7 <b data-cd="').concat(at, '">').concat(fmtDur(at - serverNow()), "</b>\u540E\u5230\u671F</div>");
  }
  function burnHtml(w) {
    if (w.burnRatePerHour == null) return "";
    const rate = w.unit === "%" ? "\u8FD1\u671F +".concat(w.burnRatePerHour.toFixed(1), " \u767E\u5206\u70B9/\u65F6") : "\u8FD1\u671F +".concat(fmtNum(w.burnRatePerHour), " ").concat(w.unit || "", "/\u5C0F\u65F6");
    let eta = "";
    const in5h = w.etaExhaustAt && w.etaExhaustAt - serverNow() <= 5 * 36e5;
    if (in5h) {
      const when = w.etaExhaustAt - serverNow() < 24 * 36e5 ? fmtClock(w.etaExhaustAt) : fmtShortDay(w.etaExhaustAt);
      eta = " \xB7 ".concat(when, " \u7528\u5C3D");
    }
    const hint = w.etaExhaustBeforeReset === false ? "\u6309\u5F53\u524D\u5E73\u5747\u71C3\u901F\u63A8\u7B97\uFF1B".concat(resetLabelOf(w), "\u70B9\u65E9\u4E8E\u7528\u5C3D\u70B9\uFF0C\u5C4A\u65F6").concat(w.resetLabel ? "\u8FDB\u5165\u65B0\u8BA1\u8D39\u5468\u671F" : "\u989D\u5EA6\u4F1A\u5148\u91CD\u7F6E") : "\u6309\u8FD1\u51E0\u5C0F\u65F6\u5E73\u5747\u71C3\u901F\u63A8\u7B97";
    return '<span class="rs-burn" title="'.concat(esc(rate + eta), " \xB7 ").concat(hint, '">').concat(esc(rate)).concat(eta, "</span>");
  }
  function winMiniHtml(w) {
    const p = clamp(w.percent || 0, 0, 100);
    const label = w.shortLabel || w.label;
    const hint = w.estimated ? "\u672C\u884C\u662F\u6309\u66F4\u957F\u5468\u671F\u6298\u7B97\u7684\u4F30\u7B97\u503C\uFF08\u975E\u5B98\u65B9\u7CBE\u786E\u503C\uFF09" : "\u66F4\u957F\u5468\u671F\u989D\u5EA6\uFF1B\u73AF\u5F62\u4E3B\u56FE\u6C38\u8FDC\u53D6\u6700\u77ED\u5468\u671F";
    const showAmount = w.unit && w.unit !== "%" && w.unit !== "AFP" && w.limit != null && (w.used != null || w.remaining != null);
    const amountTitle = showAmount ? "\u5DF2\u7528 ".concat(w.used != null ? fmtNum(w.used) : "\u2014", " / \u5171 ").concat(fmtNum(w.limit), " ").concat(w.unit || "") + (w.quotaSemantics ? "\uFF1B".concat(w.quotaSemantics) : "") : "";
    const amountRow = showAmount ? '<span class="wm-amount" title="'.concat(esc(amountTitle), '">\u5DF2\u7528 ').concat(w.used != null ? fmtNum(w.used) : "\u2014") + " / \u5171 ".concat(fmtNum(w.limit), " ").concat(esc(w.unit || ""), "</span>") : "";
    const resetTitle = w.resetAt ? resetTitleOf(w) : "";
    const resetHtml = w.resetAt ? '<span class="wm-reset" title="'.concat(esc(resetTitle), '">').concat(w.resetEstimated ? "\u7EA6" : "", '<b data-cd="').concat(w.resetAt, '">').concat(fmtDur(w.resetAt - serverNow()), "</b>").concat(esc(resetLabelOf(w)), "</span>") : '<span class="wm-reset" title=""></span>';
    return '<div class="win-row'.concat(showAmount ? " with-amount" : "", '">\n    <div class="win-mini" title="').concat(esc(w.label), "\u3002").concat(hint).concat(w.codePercent != null ? "\uFF1BKimi Code \u5360\u6708\u5EA6\u5171\u4EAB\u6C60 ".concat(w.codePercent.toFixed(1), "%\uFF0C\u4E0D\u662F\u72EC\u7ACB\u7A97\u53E3") : "").concat(w.resetEstimated ? "\uFF1B\u5B98\u65B9\u672A\u8FD4\u56DE\uFF0C\u6309\u4E0A\u6B21\u5DF2\u77E5\u91CD\u7F6E\u65F6\u95F4\u63A8\u7B97" : "").concat(w.resetAt ? "\uFF1B".concat(esc(resetTitle)) : "", '">\n      <span class="wm-label">').concat(esc(label), '</span>\n      <div class="wm-bar"><div class="wm-fill ').concat(gaugeClass(w, p), '" style="width:').concat(p, '%"></div></div>\n      <span class="wm-val">').concat(p.toFixed(1), "%</span>\n      ").concat(resetHtml, "\n    </div>\n    ").concat(amountRow, "\n  </div>");
  }
  function glmPeakState(now) {
    const t = new Date(now + 8 * 36e5);
    const day = t.getUTCDay();
    const mins = t.getUTCHours() * 60 + t.getUTCMinutes();
    const PEAK_START = 14 * 60, PEAK_END = 18 * 60;
    const weekday = day >= 1 && day <= 5;
    const peak = weekday && mins >= PEAK_START && mins < PEAK_END;
    const y = t.getUTCFullYear(), mo = t.getUTCMonth(), d = t.getUTCDate();
    let nextAt = 0;
    if (peak) {
      nextAt = Date.UTC(y, mo, d, 18, 0) - 8 * 36e5;
    } else {
      for (let add = 0; add < 8; add++) {
        const dow = (day + add) % 7;
        if (dow < 1 || dow > 5) continue;
        if (add === 0 && mins >= PEAK_END) continue;
        nextAt = Date.UTC(y, mo, d, 14, 0) + add * 864e5 - 8 * 36e5;
        break;
      }
    }
    return { peak, nextAt };
  }
  function glmPeakHtml() {
    const s = glmPeakState(serverNow());
    if (!s.nextAt) return "";
    const cls = s.peak ? "peak" : "offpeak";
    const title = s.peak ? "\u667A\u8C31\u5FD9\u65F6\uFF08\u5DE5\u4F5C\u65E5 14:00\u201318:00\uFF09\uFF1A\u79EF\u5206\u6309 1\xD7 \u6D88\u8017\uFF1B\u5176\u4F59\u65F6\u6BB5\uFF08\u542B\u5468\u672B\uFF09\u6309 50% \u62B5\u6263\uFF0C\u91CD\u8D1F\u8F7D\u4EFB\u52A1\u5EFA\u8BAE\u5B89\u6392\u5230\u95F2\u65F6" : "\u667A\u8C31\u95F2\u65F6\uFF08\u975E\u9AD8\u5CF0\uFF0C\u542B\u5468\u672B\uFF09\uFF1A\u79EF\u5206\u6309 50% \u62B5\u6263\uFF0C\u76F8\u5F53\u4E8E\u989D\u5EA6\u7FFB\u500D\uFF1B\u5DE5\u4F5C\u65E5 14:00\u201318:00 \u6062\u590D 1\xD7 \u8BA1\u8D39";
    return '<div class="peak-strip '.concat(cls, '" data-peak-strip data-peak-state="').concat(cls, '" title="').concat(esc(title), '">') + '<span class="ps-badge">'.concat(s.peak ? "\u5FD9\u65F6 \xD71" : "\u95F2\u65F6 \xD70.5", "</span>") + '<span class="ps-text">'.concat(s.peak ? "\u5DE5\u4F5C\u65E5\u9AD8\u5CF0\u8BA1\u8D39\u4E2D \xB7 \u6D88\u8017\u5168\u989D\u6263" : "\u975E\u9AD8\u5CF0\u65F6\u6BB5 \xB7 \u79EF\u5206\u51CF\u534A\u8BA1", "</span>") + '<span class="ps-next"><b data-cd="'.concat(s.nextAt, '">').concat(fmtDur(s.nextAt - serverNow()), "</b>").concat(s.peak ? "\u540E\u8F6C\u95F2\u65F6" : "\u540E\u8FDB\u5FD9\u65F6", "</span>") + "</div>";
  }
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
  function rateLineHtml(st) {
    const b = (st.extras || {}).burnEstimate;
    if (!b) return "";
    const cur = b.currency === "CNY" ? "\xA5" : "";
    if (b.perActiveHour || b.last24h) {
      const src = b.last24hSource === "official_bill" ? '<span class="cur">\u6309\u91CF\u8D26\u5355</span>' : b.last24hSource === "estimate" ? '<span class="cur">\u4F30\u7B97</span>' : "";
      const left = b.perActiveHour ? '<div class="rate-item"><span class="rate-label">\u6D3B\u8DC3\u65F6\u6D88\u8017</span>' + '<b class="rate-amt">'.concat(cur).concat(fmtAmount(b.perActiveHour), '<span class="cur">/\u5C0F\u65F6</span></b></div>') : "";
      const right = b.last24h ? '<div class="rate-item"><span class="rate-label">\u8FD1 24 \u5C0F\u65F6</span>' + '<b class="rate-amt">'.concat(cur).concat(fmtAmount(b.last24h)).concat(src, "</b></div>") : "";
      return '<div class="rate-block" title="'.concat(esc(b.basis || ""), '">').concat(left).concat(right, "</div>");
    }
    if (b.perDay === 0) {
      return '<div class="rate-block" title="'.concat(esc(b.basis || ""), '"><div class="rate-item">') + '<span class="rate-label">\u6D88\u8017</span><b class="rate-amt muted">\u8FD1 7 \u65E5\u65E0\u6D88\u8017</b></div></div>';
    }
    if (b.perDay) {
      return '<div class="rate-block" title="'.concat(esc(b.basis || ""), '"><div class="rate-item">') + '<span class="rate-label">\u65E5\u5747\u6D88\u8017</span>' + '<b class="rate-amt">'.concat(cur).concat(fmtAmount(b.perDay), '<span class="cur">/\u5929</span></b></div></div>');
    }
    return "";
  }
  function walletHtml(st) {
    const bals = st.balances || [];
    const q = (st.extras || {}).quota;
    const blocks = [];
    if (q && q.amount != null) {
      const stale = q.fetchedAt && serverNow() - q.fetchedAt > 24 * 36e5;
      const failTag = q.lastError ? ' <span class="tag rf-failed" title="'.concat(esc(q.lastError), '">\u9700\u91CD\u65B0\u767B\u5F55</span>') : stale ? ' <span class="tag rf-failed">\u8D8524h\u672A\u66F4\u65B0</span>' : "";
      const qBrowser = q.browser ? " ".concat(esc(q.browser)) : "";
      blocks.push('<div class="wallet quota-wallet" title="\u6263\u8D39\u4F18\u5148\u4F7F\u7528 quota\uFF0C\u518D\u6263\u73B0\u91D1\uFF08\u4E0E\u73B0\u91D1 1:1\uFF09'.concat(q.note ? " \xB7 " + esc(q.note) : "", '">\n      <div class="wallet-label"><span class="wl-text">quota \u4F59\u989D <span class="muted">\xB7').concat(qBrowser, " \u6293\u53D6\u4E8E ").concat(fmtAgo(q.fetchedAt), "</span></span>") + failTag + '</div>\n      <div class="wallet-amt">'.concat(moneyText(q.amount, q.currency), "</div>\n    </div>"));
    }
    for (const b of bals) {
      const detail = (b.detail || []).filter((d) => d.amount != null).map((d) => '<span class="tag">'.concat(esc(d.label), " ").concat(fmtNum(d.amount), "</span>")).join("");
      const spend = b.dailySpend != null ? '<span class="wallet-spend">\u4ECA\u65E5\u6D88\u8017 <b>-'.concat(fmtNum(b.dailySpend), "</b> ").concat(esc(b.currency || ""), "</span>") : "";
      const staleTag = b.stale && b.fetchedAt != null ? ' <span class="tag" title="\u6700\u8FD1\u4E00\u6B21\u540C\u6B65\u79EF\u5206\u5931\u8D25\uFF0C\u663E\u793A\u4E0A\u6B21\u6210\u529F\u503C\uFF1B\u5728 MiniMax Code \u91CD\u65B0\u767B\u5F55\u540E\u4F1A\u6062\u590D\u66F4\u65B0">\u4E0A\u6B21\u540C\u6B65 '.concat(fmtAgo(b.fetchedAt), "</span>") : "";
      blocks.push('<div class="wallet">\n      <div class="wallet-label"><span class="wl-text">'.concat(esc(b.label), "</span>").concat(staleTag, '</div>\n      <div class="wallet-amt">').concat(moneyText(b.amount, b.currency), '</div>\n      <div class="wallet-sub">').concat(spend).concat(detail, "</div>\n    </div>"));
    }
    if (!blocks.length) return "";
    const notice = (st.extras || {}).apiNotice;
    const stackTitle = notice ? ' title="'.concat(esc(notice), '"') : "";
    return '<div class="wallet-stack"'.concat(stackTitle, ">").concat(blocks.join(""), "</div>");
  }
  function webMonthlyHtml(web) {
    const bits = [];
    const usage = web.totalUsage != null && web.totalUsage !== "" ? "<b>".concat(esc(web.totalUsage), "</b>") : web.usedRatio != null ? "<b>".concat(Number(web.usedRatio).toFixed(2), "%</b>") : "\u2014";
    bits.push("\u5F53\u6708\u7528\u91CF\uFF08\u603B\u4F7F\u7528\u91CF\uFF09".concat(usage));
    const resetTxt = web.resetAt ? fmtMonthDayTime(web.resetAt) : null;
    if (resetTxt) bits.push("\u8BFB\u53D6\u4E8E ".concat(fmtAgo(web.fetchedAt || 0)));
    return '<div class="info-line web-monthly" style="line-height:1.15" title="'.concat(esc(bits.join(" \xB7 ")), '">') + (resetTxt ? "\u6708\u5EA6\u91CD\u7F6E\u65F6\u95F4\uFF1A<b>".concat(resetTxt, "</b>") : "\u5F53\u6708\u7528\u91CF\uFF08\u603B\u4F7F\u7528\u91CF\uFF09".concat(usage)) + "</div>";
  }
  function dailyTotalsHtml(extras) {
    const entries = Object.entries(extras.dailyTotals || {}).filter(([, v]) => v != null).sort((a, b) => a[0] < b[0] ? -1 : 1);
    if (!entries.length) return "";
    const text = entries.map(([d, v]) => "".concat(d.slice(5), " ").concat(fmtNum(v))).join(" \xB7 ");
    const head = "\u8FD1".concat(extras.historyDays || 7, "\u65E5\u5404\u65E5\u7528\u91CF\uFF08\u5355\u65E5\u503C\xB7\u975E\u5408\u8BA1\xB7\u975E\u5E73\u5747\uFF09");
    const peak = extras.peakDailyTokens;
    const tail = peak ? "\uFF1B\u5355\u65E5\u5CF0\u503C <b>".concat(fmtNum(peak), "</b>").concat(extras.peakDay ? "\uFF08".concat(esc(extras.peakDay), "\uFF09") : "") : "";
    return '<div class="info-line daily-totals" title="'.concat(esc(head + "\uFF1A" + text + tail.replace(/<[^>]+>/g, "")), '">') + "".concat(head, "\uFF1A<b>").concat(esc(text), "</b>").concat(tail, "</div>");
  }
  function combinedHistoryHtml(extras) {
    const days = extras.historyDays || 7;
    const totals = extras.dailyTotals || {};
    const entries = Object.entries(totals).filter(([, v]) => v != null).sort((a, b) => a[0] < b[0] ? -1 : 1);
    if (!entries.length) return "";
    const peak = Math.max(1, extras.peakDailyTokens || Math.max(...entries.map(([, v]) => v)));
    const peakDay = extras.peakDay || "";
    const ex = extras.exhaustion || null;
    const exDay = ex ? ex.day || (ex.at ? fmtDateTime(ex.at).slice(0, 10) : "") : "";
    const keyOf = (ms) => {
      const d = new Date(ms);
      return "".concat(d.getFullYear(), "-").concat(String(d.getMonth() + 1).padStart(2, "0"), "-").concat(String(d.getDate()).padStart(2, "0"));
    };
    const todayKey = extras.currentDay || keyOf(serverNow());
    const todayMs = (/* @__PURE__ */ new Date(todayKey + "T00:00:00")).getTime();
    const slots = [];
    for (let i = days - 1; i >= 0; i--) slots.push(keyOf(todayMs - i * 864e5));
    const bars = slots.map((d, idx) => {
      const v = totals[d];
      const h = v == null ? 0 : Math.max(Math.round(v / peak * 100), 4);
      const isPeak = d === peakDay, isToday = d === todayKey;
      const cls = [
        "oc-bar",
        v == null ? "empty" : "",
        isPeak ? "peak" : "",
        d === exDay ? "exhausted" : "",
        isToday ? "today" : ""
      ].filter(Boolean).join(" ");
      const val = v != null ? '<span class="oc-val">'.concat(fmtCompact(v), "</span>") : "";
      const notes = [isPeak ? "\u8FD1\u671F\u5CF0\u503C" : "", d === exDay ? "\u4E0A\u6B21\u8017\u5C3D\u5F53\u65E5" : ""].filter(Boolean);
      const note = notes.length ? " \xB7 ".concat(notes.join(" \xB7 ")) : "";
      const exact = v == null ? "" : "".concat(v.toLocaleString("zh-CN"), " tokens");
      const slotW = 100 / slots.length;
      return '<div class="oc-slot" style="left:'.concat((idx * slotW).toFixed(3), "%;width:").concat(slotW.toFixed(3), '%" ') + 'title="'.concat(d, "\uFF1A").concat(v == null ? "\u65E0\u8BB0\u5F55" : exact).concat(note, '">') + '<div class="oc-track"><div class="'.concat(cls, '" style="height:').concat(h, '%">').concat(val, "</div></div>") + '<span class="oc-date">'.concat(tabletLayout() ? d.slice(8) : d.slice(5), "</span></div>");
    }).join("");
    return '<div class="oc-chart">'.concat(bars, "</div>");
  }
  function hbLineHtml(st, periodEnd) {
    const hb = (st && st.extras || {}).heartbeat || {};
    const stats = hb.success24h != null || hb.avgLatencyMs != null;
    const period = periodEnd ? '<span class="hb-period" title="\u5957\u9910\u6709\u6548\u671F\u81F3 '.concat(esc(fmtFullDate(periodEnd)), " ").concat(esc(fmtClock(periodEnd)), '\uFF08\u8BA2\u9605\u63A5\u53E3\uFF09">\u81F3 ').concat(fmtFullDate(periodEnd), "</span>") : "";
    if (!stats && !period) return "";
    if (!stats) return '<div class="info-line hb-line">'.concat(period, "</div>");
    const ok = hb.success24h == null ? null : Math.round(hb.success24h);
    return '<div class="info-line hb-line" title="\u6700\u8FD1 24 \u5C0F\u65F6\u8F6E\u8BE2\u5FC3\u8DF3\u7EDF\u8BA1"><span class="hb-stats">24h \u6210\u529F\u7387 ' + (ok == null ? "\u2014" : '<b class="'.concat(ok >= 95 ? "" : "warn-text", '">').concat(ok, "%</b>")) + (hb.avgLatencyMs != null ? " \xB7 \u5E73\u5747\u5EF6\u8FDF <b>".concat(fmtNum(hb.avgLatencyMs), "ms</b>") : "") + "</span>".concat(period, "</div>");
  }
  const REACH_STATE_LABELS = {
    ok: "\u53EF\u8FBE",
    available: "\u53EF\u7528",
    exhausted: "\u5DF2\u8017\u5C3D",
    not_listed: "\u672A\u5217\u51FA",
    unreachable: "\u4E0D\u53EF\u8FBE",
    temporarily_rate_limited: "\u6682\u65F6\u9650\u901F",
    unknown: "\u672A\u77E5"
  };
  function reachState(r) {
    return (r.remainingEstimate || {}).status || r.status || (r.reachable ? "ok" : "unreachable");
  }
  function reachStateText(state) {
    return REACH_STATE_LABELS[state] || state;
  }
  function reachTtft(r) {
    return r.perf && r.perf.ttftMs != null ? r.perf.ttftMs >= 1e3 ? "".concat((r.perf.ttftMs / 1e3).toFixed(1), "s") : "".concat(fmtNum(r.perf.ttftMs), "ms") : r.perfError ? "\u672A\u8FD4\u56DE" : "\u2014";
  }
  function reachTps(r) {
    return r.perf && r.perf.tokensPerSec ? "".concat(fmtNum(r.perf.tokensPerSec), " tok/s") : "\u2014";
  }
  function billTableHtml(summary, head, rowsHtml) {
    return '<div class="bill-list"><div class="bill-summary">'.concat(summary, "</div>") + '<table class="data-table bill-table" style="--amt-w:'.concat(head.amtW, 'ch">') + '<colgroup><col style="width:'.concat(head.c1w || "6em", '"><col><col style="width:13ch"></colgroup>') + '<tbody><tr class="tbl-head"><td>'.concat(head.c1, "</td><td>").concat(head.c2, "</td>") + '<td class="amt-cell"'.concat(head.c3Title ? ' title="'.concat(head.c3Title, '"') : "", ">").concat(head.c3, "</td></tr>") + "".concat(rowsHtml, "</tbody></table></div>");
  }
  function providerDetailsHtml(st, inst = {}, opts = {}) {
    const parts = [];
    const extras = st.extras || {};
    const issue = extras.currentIssue || extras.latestIssue;
    if (issue) {
      const current = Boolean(extras.currentIssue);
      const usage = "\u5DF2\u7528 ".concat(fmtNum(issue.used), " / ").concat(fmtNum(issue.total), " ").concat(issue.unit || "tokens") + '\uFF08<span class="issue-pct">'.concat(((issue.usageRatio || 0) * 100).toFixed(1), "%</span>\uFF09");
      parts.push('<div class="issue-box">\n      <div class="issue-title">'.concat(current ? "\u5F53\u524D" : "\u4E0A\u671F", " \xB7 ").concat(esc(issue.planName), "</div>\n      ").concat(current ? "" : '<div class="issue-usage">'.concat(usage, " \xB7 \u5DF2\u7ED3\u675F</div>"), '\n      <div class="issue-meta">').concat(extras.nextIssueAt ? '<span data-cd="'.concat(extras.nextIssueAt, '">').concat(fmtDur(extras.nextIssueAt - serverNow()), "</span>\u540E\u9884\u8BA1\u6D3E\u53D1") : "\u6709\u6548\u671F\u81F3 ".concat(fmtDateTime(issue.expiresAt))).concat(issue.lastActivityAt ? " \xB7 \u4E0A\u6B21\u8C03\u7528 ".concat(fmtAgo(issue.lastActivityAt)) : "", "</div>\n    </div>"));
    }
    if (extras.apiNotice) parts.push('<div class="info-line api-notice">'.concat(esc(extras.apiNotice), "</div>"));
    if (extras.monthlyNotice) parts.push('<div class="info-line">'.concat(esc(extras.monthlyNotice), "</div>"));
    if (extras.lastScrapeError && !(inst.type === "scnet" && st.ok && !extras.snapshotStale)) {
      const bridgeHint = {
        daemon_down: "\u672C\u5730 WebBridge \u5B88\u62A4\u8FDB\u7A0B\u5DF2\u9000\u51FA\uFF0C\u670D\u52A1\u4F1A\u81EA\u52A8\u5C1D\u8BD5\u62C9\u8D77",
        no_extension: "WebBridge \u5B88\u62A4\u8FDB\u7A0B\u5728\u7EBF\uFF0C\u4F46\u6D4F\u89C8\u5668\u6269\u5C55\u672A\u8FDE\u63A5\u2014\u2014\u6253\u5F00\u6216\u5524\u9192\u6D4F\u89C8\u5668\u5373\u53EF"
      }[extras.lastScrapeBridgeState];
      const text = "\u4E0A\u6B21\u6293\u53D6\u5931\u8D25\uFF1A".concat(extras.lastScrapeError).concat(bridgeHint ? "\uFF08".concat(bridgeHint, "\uFF09") : "");
      parts.push('<div class="info-line" title="'.concat(esc(text), '">').concat(esc(text), "</div>"));
    }
    if (Array.isArray(extras.warnings) && extras.warnings.length) {
      parts.push('<div class="info-line">'.concat(esc(extras.warnings.join("\uFF1B")), "</div>"));
    }
    if (extras.webMonthly) parts.push(webMonthlyHtml(extras.webMonthly));
    if (extras.dailyTotals) {
      parts.push(inst.type === "opencode" ? combinedHistoryHtml(extras) : dailyTotalsHtml(extras));
    }
    const days = extras.historyDays;
    const usages = st.usages || [];
    if (usages.length && inst.type !== "opencode" && inst.type !== "scnet") {
      const oneLine = inst.type === "volc_api";
      parts.push('<div class="usage-list">'.concat(usages.slice(0, 3).map((u) => {
        const tokens = u.tokens != null ? u.tokens : sumTokenFields(u);
        const equivalent = Number(u.equivalentCostUsd || 0);
        if (oneLine) {
          const last = u.lastObservedAt ? '\u4E0A\u6B21\u8C03\u7528 <span data-ago-ts="'.concat(u.lastObservedAt, '">').concat(fmtAgo(u.lastObservedAt), "</span>") : u.period ? "\u5B98\u65B9\u65E5\u805A\u5408" : "";
          const tokTxt = days ? "\u8FD1".concat(days, "\u65E5 <b>").concat(fmtNum(tokens), "</b>") : "<b>".concat(fmtNum(tokens), "</b> tokens");
          const tip = "".concat(u.model, " \xB7 \u8FD1").concat(days || "N", "\u65E5\u5408\u8BA1 ").concat(fmtNum(tokens), " tokens\uFF08\u520A\u4F8B\u7B49\u4EF7\uFF0C\u975E\u8D26\u5355\uFF09") + (equivalent ? " \xB7 \u520A\u4F8B\u7B49\u4EF7 $".concat(fmtAmount(equivalent)) : "");
          return '<div class="model-usage oneline" title="'.concat(esc(tip), '">\n          <div class="model-name">').concat(esc(u.model), '</div>\n          <div class="model-tokens">').concat(tokTxt, '</div>\n          <div class="model-last">').concat(last, "</div></div>");
        }
        const sub = u.currentDayTokens != null ? "\u4ECA\u65E5 ".concat(fmtNum(u.currentDayTokens), " \xB7 \u53C2\u8003\u5CF0\u503C ").concat(fmtNum(u.peakDailyTokens)) : u.requests != null ? "".concat(fmtNum(u.requests), " \u8BF7\u6C42") : u.period ? "".concat(esc(u.period), " \u805A\u5408") : u.unit ? esc(u.unit) : "\u5B98\u65B9\u7EDF\u8BA1";
        const tipBits = [];
        if (sub) tipBits.push(sub.replace(/<[^>]+>/g, ""));
        tipBits.push(u.lastObservedAt ? "\u4E0A\u6B21\u8C03\u7528 ".concat(fmtAgo(u.lastObservedAt)) : u.period ? "\u5B98\u65B9\u65E5\u805A\u5408" : "\u65E0\u9010\u8BF7\u6C42\u65F6\u95F4");
        if (equivalent) tipBits.push("\u520A\u4F8B\u7B49\u4EF7 $".concat(fmtAmount(equivalent), "\uFF08\u975E\u8D26\u5355\uFF09"));
        if (u.costSemantics || u.semantics) tipBits.push(u.costSemantics || u.semantics);
        return '<div class="model-usage oneline" title="'.concat(esc(tipBits.join(" \xB7 ")), '">\n        <div class="model-name" title="').concat(esc(u.model), '">').concat(esc(u.model), '</div>\n        <div class="model-tokens">').concat(days ? "\u8FD1".concat(days, "\u65E5 ") : "", "<b>").concat(fmtNum(tokens), "</b>").concat(u.unit === "%" ? "%" : " tokens", "</div>\n      </div>");
      }).join(""), "</div>"));
    }
    const reach = Array.isArray(extras.reachability) ? extras.reachability : [];
    if (reach.length && inst.type === "nvidia" && opts.tablet) {
      const available = reach.filter((r) => r.reachable).length;
      parts.push('<div class="reach-compact"><div class="rc-head">\u6A21\u578B\u53EF\u8FBE <b>'.concat(available, "/").concat(reach.length, '</b></div>\n      <table class="data-table reach-compact-table"><colgroup><col style="width:15%"><col style="width:21%"><col style="width:29%"><col style="width:35%"></colgroup>\n      <tbody>') + reach.map((r) => {
        const state = reachState(r);
        const label = reachStateText(state);
        const ttft = reachTtft(r);
        const tps = reachTps(r);
        const http = r.httpStatus ? "HTTP ".concat(r.httpStatus) : "HTTP \u2014";
        return '<tr class="rc-name-row"><td colspan="4" class="rc-name" title="'.concat(esc(r.model), "\uFF1A").concat(esc(label)) + " \xB7 ".concat(http, " \xB7 \u9996\u5305 ").concat(ttft, " \xB7 \u901F\u7387 ").concat(tps, '">').concat(esc(r.model), "</td></tr>") + '<tr class="rc-meta"><td class="rstat '.concat(r.reachable ? "ok" : "warn", '">').concat(esc(label), "</td>") + '<td class="rhttp">'.concat(http, '</td><td class="rperf">\u9996\u5305 ').concat(ttft, '</td><td class="rtps">').concat(tps, "</td></tr>");
      }).join("") + "</tbody></table></div>");
    } else if (reach.length && inst.type !== "opencode") {
      const available = reach.filter((r) => r.reachable).length;
      const rows = reach.map((r) => {
        const state = reachState(r);
        const label = reachStateText(state);
        const ttft = reachTtft(r);
        const ttftTitle = r.perfError ? "\u9996\u5305 90 \u79D2\u5185\u672A\u8FD4\u56DE\uFF0C\u5DF2\u81EA\u52A8\u8865\u6D4B\u4E00\u6B21\uFF1B\u4ECD\u65E0\u9996\u5305\u5219\u7B49\u4E0B\u4E00\u8F6E\u6D4B\u901F\u4E00\u5E76\u66F4\u65B0" : "\u6D41\u5F0F\u63A2\u6D4B\uFF1A\u9996\u5305\u65F6\u5EF6\uFF08TTFT\uFF09\uFF1B\u6BCF\u6B21\u4EC5\u751F\u6210\u5C11\u91CF token";
        const tps = reachTps(r);
        return '<tr><td class="usage-model" title="'.concat(esc(r.model), '">').concat(esc(r.model), "</td>") + '<td class="rstat '.concat(r.reachable ? "ok" : "warn", '">').concat(esc(label), "</td>") + '<td class="rhttp">'.concat(r.httpStatus ? "HTTP " + r.httpStatus : "\u5B98\u65B9\u91CD\u7F6E\u672A\u77E5", "</td></tr>") + '<tr class="rperf-row"><td></td>' + '<td class="rperf" title="'.concat(esc(ttftTitle), '">\u9996\u5305 ').concat(ttft, "</td>") + '<td class="rperf" title="\u6D41\u5F0F\u63A2\u6D4B\uFF1A\u51FA\u8BCD\u901F\u7387">\u901F\u7387 '.concat(tps, "</td></tr>");
      }).join("");
      parts.push('<div class="reach-list">\n      <table class="data-table reach-table"><colgroup><col style="width:54%"><col><col style="width:8.4em"></colgroup>\n      <tbody><tr class="tbl-head"><td>\u6A21\u578B</td>' + '<td title="\u76EE\u5F55/\u63A2\u6D4B\u53EF\u8FBE\u6570\u91CF\uFF1B\u975E\u7528\u91CF\u7EDF\u8BA1">\u53EF\u8FBE\u6027 <b>'.concat(available, "/").concat(reach.length, "</b></td>") + '<td title="\u6D41\u5F0F\u63A2\u6D4B\uFF1A\u9996\u5305\u65F6\u5EF6\u4E0E\u51FA\u8BCD\u901F\u7387">\u6027\u80FD</td></tr>'.concat(rows, "</tbody></table></div>"));
    }
    const bills = st.bills || [];
    if (bills.length) {
      const shownBills = bills.slice(0, 4);
      const billW = Math.max(6, ...shownBills.map((b) => fmtNum(b.amount).length + 2));
      const estimated = bills.some((b) => b.estimated);
      parts.push(billTableHtml(
        "\u8FD1\u671F\u8D26\u5355\uFF08\u5B98\u65B9\u8D26\u671F".concat(estimated ? " \xB7 \u5F53\u6708\u51FA\u8D26\u4E2D" : "", "\uFF09"),
        {
          c1: "\u8D26\u671F",
          c2: "\u7C7B\u578B",
          c3: "\u91D1\u989D\uFF08\xA5\uFF09",
          c3Title: estimated ? "\u5F53\u671F\u4ECD\u5728\u51FA\u8D26\uFF0C\u91D1\u989D\u975E\u6700\u7EC8" : "\u5B98\u65B9\u8D26\u5355\u5408\u8BA1",
          amtW: billW
        },
        shownBills.map((b) => '<tr title="'.concat(esc(b.semantics || "\u5B98\u65B9\u8D26\u5355")).concat(b.estimated ? "\uFF1B\u5F53\u671F\u4ECD\u5728\u51FA\u8D26\uFF0C\u91D1\u989D\u975E\u6700\u7EC8" : "", '">') + '<td class="bill-period muted">'.concat(esc(b.period), "</td>") + '<td class="bill-label muted"><span>'.concat(esc(b.label || "\u8D26\u6237\u8D26\u5355"), '</span><span class="bl-lead" aria-hidden="true"></span></td>') + '<td class="amt-cell"><b class="amt">'.concat(moneyHtml(b.amount), "</b></td></tr>")).join("")
      ));
    }
    const spendDaily = extras.spendDaily || [];
    if (spendDaily.length) {
      const shownSpend = spendDaily.slice(0, 5);
      const spendW = Math.max(4, ...shownSpend.map((e) => fmtNum(e.usage).split(".")[0].length));
      parts.push(billTableHtml(
        "\u8FD1\u671F\u6D88\u8017\uFF08\u6309\u4F59\u989D\u53D8\u5316\u63A8\u7B97\uFF09",
        // 日期列要放得下 "2026-11-27"（10 个字符），6em 会被截断成 "2026-11-2…"
        { c1: "\u65E5\u671F", c2: "\u7C7B\u578B", c3: "\u6D88\u8017\uFF08\xA5\uFF09", c3Title: "", amtW: spendW, c1w: "7.4em" },
        shownSpend.map((e) => '<tr title="\u5F53\u65E5\u6D88\u8017 = \u524D\u4E00\u65E5\u672B\u4F59\u989D \u2212 \u5F53\u65E5\u672B\u4F59\u989D\uFF08\u5B98\u65B9\u65E0\u8D26\u5355\u63A5\u53E3\uFF0C\u63A8\u7B97\u503C\uFF09">' + '<td class="bill-period muted">'.concat(esc(e.date), '</td><td class="bill-label muted"><span>\u4F59\u989D\u63A8\u7B97</span><span class="bl-lead" aria-hidden="true"></span></td>') + '<td class="amt-cell"><b class="amt">'.concat(moneyHtml(e.usage), "</b></td></tr>")).join("")
      ));
    }
    if (st.ok && st.error) parts.push('<div class="card-warning">'.concat(esc(String(st.error).slice(0, 120)), "</div>"));
    if (((st.extras || {}).snapshotStale || st.status === "stale") && (st.quality || {}).level !== "local_observation") {
      parts.push('<div class="quality-line">\u5B98\u65B9\u5BA2\u6237\u7AEF\u5386\u53F2\u5FEB\u7167</div>');
    }
    return parts.length ? '<div class="provider-details">'.concat(parts.join(""), "</div>") : "";
  }
  function setText(el, text) {
    if (el.textContent !== text) el.textContent = text;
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
        return at ? Math.max(0, Math.round((at - serverNow()) / 1e3)) : 0;
      });
      setText(el, due.length ? "\xB7 ".concat(Math.min(...due), "s\u540E\u66F4\u65B0") : "");
    });
  }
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
      const ask = nvidia ? "\u5C06\u5BF9\u6BCF\u4E2A\u53EF\u8FBE\u6A21\u578B\u5404\u53D1\u8D77\u4E00\u6B21\u771F\u5B9E\u63A8\u7406\u6D4B\u901F\uFF08\u6BCF\u6B21\u7EA6 16 tokens\uFF09\uFF1B\u9996\u5305 90 \u79D2\u672A\u8FD4\u56DE\u4F1A\u81EA\u52A8\u8865\u6D4B\u4E00\u6B21\uFF0C\u6700\u957F\u9700\u8981\u51E0\u5206\u949F\uFF0C\u7EE7\u7EED\uFF1F" : "\u5C06\u53D1\u8D77\u4E00\u6B21\u771F\u5B9E\u7684 OpenCode \u514D\u8D39\u6C60\u63A8\u7406\uFF0C\u7EE7\u7EED\uFF1F";
      if (!confirm(ask)) return;
      el.textContent = "\u63A2\u6D4B\u4E2D\u2026";
      try {
        await api("/api/probe/" + encodeURIComponent(el.dataset.probe), { method: "POST" });
        await pollOnce();
      } catch (e) {
        alert("\u63A2\u6D4B\u5931\u8D25: " + e);
      }
      el.textContent = label;
    });
    $$("[data-refresh-one]", root).forEach((el) => el.onclick = async () => {
      await api("/api/refresh", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ instance: el.dataset.refreshOne })
      });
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
  let dragId = null;
  function bindDrag() {
    $$(".card[draggable=true]").forEach((card) => {
      if (card.dataset.dragBound === "1") return;
      card.dataset.dragBound = "1";
      card.addEventListener("dragstart", (e) => {
        dragId = card.dataset.inst;
        card.classList.add("dragging");
        e.dataTransfer.effectAllowed = "move";
      });
      card.addEventListener("dragend", () => {
        card.classList.remove("dragging");
        saveManualOrder();
      });
      card.addEventListener("dragover", (e) => {
        e.preventDefault();
        card.classList.add("drop-target");
      });
      card.addEventListener("dragleave", () => card.classList.remove("drop-target"));
      card.addEventListener("drop", (e) => {
        e.preventDefault();
        card.classList.remove("drop-target");
        const src = $('.card[data-inst="'.concat(CSS.escape(dragId), '"]'));
        if (!src || src === card) return;
        const parent = card.parentElement;
        const after = src.compareDocumentPosition(card) & Node.DOCUMENT_POSITION_FOLLOWING;
        parent.insertBefore(src, after ? card.nextSibling : card);
      });
    });
  }
  function saveManualOrder() {
    const ids = $$(".card").map((c) => c.dataset.inst);
    api("/api/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ordering: "manual", manual_order: ids })
    }).then(loadConfig);
  }
  async function renderReport() {
    const days = $("#report-days").value;
    let data;
    try {
      data = await api("/api/report?days=" + days);
    } catch (e) {
      $("#report-body").innerHTML = "\u52A0\u8F7D\u5931\u8D25";
      return;
    }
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
          if (!e) return "<td></td>";
          const bar = '<span class="rbar" style="width:'.concat(Math.max(4, e.usage / maxUse * 220), 'px"></span>');
          const models = e.models && Object.keys(e.models).length ? ' title="'.concat(esc(Object.entries(e.models).map(([m, v]) => m + ": " + fmtNum(v)).join(", ")), '"') : "";
          return "<td".concat(models, ">").concat(bar).concat(fmtNum(e.usage), " ").concat(esc(e.unit)).concat(e.estimated ? ' <span class="muted">(\u4F30)</span>' : "", "</td>");
        }).join("");
        return "<tr><td>".concat(d, "</td>").concat(cells, "</tr>");
      }).join("");
      const dailyHtml = entries.length ? '<table class="report"><thead><tr><th>\u65E5\u671F</th>'.concat(units.map((u) => "<th>".concat(esc(u), "</th>")).join(""), "</tr></thead>\n      <tbody>").concat(rows, "</tbody></table>") : "";
      return '<div class="report-block"><h3>'.concat(esc(blk.name), "</h3>").concat(dailyHtml, "</div>");
    });
    $("#report-body").innerHTML = blocks.join("") || '<div class="muted">\u6682\u65E0\u62A5\u8868\u6570\u636E\u3002provider \u7528\u91CF\u3001\u4F59\u989D\u5DEE\u503C\u548C\u5B98\u65B9\u8D26\u5355\u4F1A\u5728\u5FEB\u7167\u79EF\u7D2F\u540E\u51FA\u73B0\u3002</div>';
  }
  async function renderActivity() {
    let data;
    try {
      data = await api("/api/activity?limit=120");
    } catch (e) {
      $("#activity-body").innerHTML = "\u52A0\u8F7D\u5931\u8D25";
      return;
    }
    const kindName = { usage: "\u7528\u91CF", spend: "\u6D88\u8017", reset: "\u91CD\u7F6E" };
    const html = data.events.map((e) => '<div class="activity-item">\n    <span class="time" data-ago-ts="'.concat(e.ts, '">').concat(fmtAgo(e.ts), '</span>\n    <span class="kind ').concat(esc(e.kind), '">').concat(kindName[e.kind] || esc(e.kind), "</span>\n    <span><b>").concat(esc(e.instanceName), "</b> ").concat(esc(e.detail), "</span>\n  </div>")).join("");
    $("#activity-body").innerHTML = html || "\u6682\u65E0\u6D3B\u52A8\u8BB0\u5F55 \u2014 \u68C0\u6D4B\u5230\u7528\u91CF/\u4F59\u989D\u53D8\u5316\u65F6\u4F1A\u51FA\u73B0\u5728\u8FD9\u91CC\u3002";
    $$("[data-ago-ts]", $("#activity-body")).forEach((el) => el.textContent = fmtAgo(Number(el.dataset.agoTs)));
  }
  async function renderDiag() {
    const sel = $("#diag-instance");
    if (!sel.options.length) {
      sel.innerHTML = S.status.instances.map((i) => '<option value="'.concat(esc(i.id), '">').concat(esc(i.name), "</option>")).join("");
      sel.onchange = () => {
        S.diagInstance = sel.value;
        renderDiag();
      };
    }
    const iid = S.diagInstance || sel.value;
    sel.value = iid;
    let raw;
    try {
      raw = await api("/api/raw?instance=" + encodeURIComponent(iid));
    } catch (e) {
      $("#diag-body").innerHTML = "\u52A0\u8F7D\u5931\u8D25";
      return;
    }
    const st = raw.state || {};
    const pretty = (v) => JSON.stringify(v, null, 2);
    const env = {
      innerWidth: window.innerWidth,
      innerHeight: window.innerHeight,
      clientWidth: document.documentElement.clientWidth,
      clientHeight: document.documentElement.clientHeight,
      dpr: window.devicePixelRatio,
      orientation: (screen.orientation || {}).type || "?",
      cssVh: getComputedStyle(document.documentElement).getPropertyValue("--vh").trim(),
      tabletLayout: tabletLayout(),
      cards: [...document.querySelectorAll(".card")].map((c) => ({
        id: c.dataset.inst,
        h: Math.round(c.getBoundingClientRect().height),
        bodyOverflow: (() => {
          const b = c.querySelector(".card-body");
          return b ? b.scrollHeight - b.clientHeight : null;
        })()
      }))
    };
    $("#diag-body").innerHTML = '\n    <div class="diag-section"><h3>\u663E\u793A\u73AF\u5883\uFF08\u7528\u4E8E\u6838\u5BF9\u771F\u673A\u4E0E\u684C\u9762\u5DEE\u5F02\uFF09</h3>\n      <pre>'.concat(esc(pretty(env)), '</pre></div>\n    <div class="diag-section"><h3>\u89E3\u6790\u7ED3\u679C</h3>\n      <pre>').concat(esc(pretty({
      ok: st.ok,
      status: st.status,
      quality: st.quality,
      error: st.error,
      fetchedAt: st.fetchedAt,
      latencyMs: st.latencyMs,
      windows: st.windows,
      balances: st.balances,
      usages: st.usages,
      bills: st.bills,
      extras: st.extras
    })), '</pre></div>\n    <div class="diag-section"><h3>\u539F\u59CB\u54CD\u5E94\u6587\u672C</h3>\n      <pre>').concat(esc(st.rawText || st.raw ? pretty(st.raw) : "(\u65E0)"), "</pre></div>");
  }
  async function renderSettings(preserveLocal = false) {
    if (!preserveLocal) await loadConfig();
    const cfg = S.config;
    const defs = S.meta.sourceDefs;
    const grp = $("#settings-body");
    const instCards = cfg.instances.map((inst) => instCardHtml(inst, defs[inst.type])).join("");
    grp.innerHTML = '\n    <div class="settings-section"><h3>\u663E\u793A\u4E0E\u6392\u5E8F</h3>\n      <div class="settings-grid">\n        <div class="field"><label>\u4E3B\u9898</label>\n          <select id="set-theme">\n            '.concat(["dark|\u6DF1\u8272\uFF08\u6307\u6325\u4E2D\u5FC3\uFF09", "light|\u6D45\u8272", "eink|\u58A8\u6C34\u5C4F\uFF08\u9AD8\u5BF9\u6BD4\uFF09"].map((v) => {
      const [val, name] = v.split("|");
      return '<option value="'.concat(val, '" ').concat(cfg.theme === val ? "selected" : "", ">").concat(name, "</option>");
    }).join(""), '\n          </select></div>\n        <div class="field"><label>\u5361\u7247\u6392\u5E8F</label>\n          <select id="set-ordering">\n            <option value="activity" ').concat(cfg.ordering === "activity" ? "selected" : "", '>\u52A8\u6001\uFF08\u6700\u8FD1\u6D88\u8017\u7684\u9760\u524D\uFF09</option>\n            <option value="manual" ').concat(cfg.ordering === "manual" ? "selected" : "", '>\u624B\u52A8\uFF08\u62D6\u62FD\u6392\u5E8F\uFF09</option>\n          </select></div>\n        <div class="field"><label>\u58A8\u6C34\u5C4F\u6574\u9875\u5237\u65B0\u5468\u671F\uFF08\u5206\u949F\uFF09</label>\n          <input id="set-eink" type="number" min="1" max="120" value="').concat(cfg.eink_reload_minutes, '"></div>\n      </div>\n      <div class="muted" style="font-size:12px;margin-top:8px">\u63D0\u793A\uFF1AURL \u52A0 ?theme=eink&amp;kiosk=1 \u53EF\u76F4\u63A5\u4EE5\u58A8\u6C34\u5C4F\u5E38\u9A7B\u6A21\u5F0F\u6253\u5F00\u3002\u53F3\u4E0A\u89D2\u300C\u6807\u51C6 / \u58A8\u6C34\u5C4F\u300D\u5F00\u5173\u53EA\u5F71\u54CD\u672C\u673A\uFF0C\u4E0D\u6539\u8FD9\u91CC\u7684\u670D\u52A1\u7AEF\u4E3B\u9898\u3002</div>\n      <div class="muted" style="font-size:12px;margin-top:4px">\u5361\u7247\u81EA\u52A8\u5237\u65B0\uFF1A\u8FD1\u671F\u6D3B\u8DC3 2 \u5206\u949F / \u684C\u9762\u7AEF\u524D 7 \u5F20\u4E3B\u5361 5 \u5206\u949F / \u805A\u5408\u5361\u4E0E\u5176\u4F59 10 \u5206\u949F\uFF08\u65E0\u9700\u9010\u5B9E\u4F8B\u8BBE\u7F6E\uFF09\u3002</div>\n    </div>\n\n    <div class="settings-section"><h3>\u9884\u8B66\u901A\u77E5</h3>\n      <div class="settings-grid">\n        <div class="field"><label>\u542F\u7528\u9884\u8B66</label>\n          <label style="display:flex;gap:6px;align-items:center;color:var(--text)">\n            <input type="checkbox" id="set-alert-en" ').concat(cfg.alerts.enabled ? "checked" : "", '> \u5F00\u542F</label></div>\n        <div class="field"><label>\u8B66\u544A\u9608\u503C\uFF08\u7A97\u53E3\u7528\u91CF %\uFF09</label>\n          <input id="set-warn" type="number" min="1" max="99" value="').concat(cfg.alerts.warn_pct, '"></div>\n        <div class="field"><label>\u63A5\u8FD1\u4E0A\u9650\u9608\u503C\uFF08\u7A97\u53E3\u7528\u91CF %\uFF09</label>\n          <input id="set-crit" type="number" min="2" max="100" value="').concat(cfg.alerts.crit_pct, '"></div>\n        <div class="field"><label>\u4F59\u989D\u544A\u8B66\u7EBF\uFF08\u4F4E\u4E8E\u6B64\u503C\u63D0\u9192\uFF09</label>\n          <input id="set-bal" type="number" min="0" step="0.01" value="').concat(cfg.alerts.balance_below, '"></div>\n        <div class="field"><label>Bark \u63A8\u9001 URL\uFF08iOS\uFF0C\u53EF\u9009\uFF09</label>\n          <input id="set-bark" type="text" placeholder="https://api.day.app/\u4F60\u7684Key" value="').concat(esc(cfg.alerts.bark_url), '"></div>\n        <div class="field"><label>\u901A\u7528 Webhook URL\uFF08\u53EF\u9009\uFF09</label>\n          <input id="set-hook" type="text" placeholder="POST JSON" value="').concat(esc(cfg.alerts.webhook_url), '"></div>\n        <div class="field"><label>\u684C\u9762\u901A\u77E5</label>\n          <button class="btn" id="set-notif">').concat("Notification" in window && Notification.permission === "granted" ? "\u5DF2\u6388\u6743 \u2713" : "\u6388\u6743\u684C\u9762\u901A\u77E5", '</button></div>\n      </div>\n    </div>\n\n    <div class="settings-section"><h3>\u6765\u6E90\u5B9E\u4F8B</h3>\n      <div class="settings-actions add-source">\n        <select id="empty-type" aria-label="\u9009\u62E9\u8981\u6DFB\u52A0\u7684\u6765\u6E90">').concat(Object.entries(defs).map(([k, d]) => '<option value="'.concat(k, '">').concat(esc(d.name), "</option>")).join(""), '</select>\n        <button class="btn" id="add-empty">\uFF0B \u6DFB\u52A0\u6765\u6E90\u5B9E\u4F8B</button>\n      </div>\n      <div id="inst-list">').concat(instCards || '<div class="empty-settings">\u6682\u65E0\u5B9E\u4F8B\uFF0C\u8BF7\u6DFB\u52A0\u4E00\u4E2A\u6765\u6E90\u3002</div>', '</div>\n    </div>\n\n    <div class="settings-section"><h3>\u5907\u4EFD / \u5BFC\u5165</h3>\n      <div class="settings-actions">\n        <a class="btn" href="/api/config/export" download="tokenmonitor-config.json">\u5BFC\u51FA\u914D\u7F6E\uFF08\u5BC6\u94A5\u8131\u654F\uFF09</a>\n        <button class="btn" id="export-secrets" title="\u5305\u542B\u660E\u6587\u5BC6\u94A5\uFF0C\u4EC5\u7528\u4E8E\u672C\u673A\u5907\u4EFD">\u5BFC\u51FA\u542B\u5BC6\u94A5\u2026</button>\n        <label class="btn">\u5BFC\u5165\u914D\u7F6E<input type="file" id="import-file" accept=".json" style="display:none"></label>\n        <button class="btn danger" id="save-all">\u4FDD\u5B58\u5168\u90E8\u8BBE\u7F6E</button>\n      </div>\n    </div>');
    bindSettingsEvents(grp, defs);
    if (S.settingsFocus) {
      const iid = S.settingsFocus;
      S.settingsFocus = null;
      setTimeout(() => {
        var _a;
        return (_a = $('[data-inst-edit="'.concat(CSS.escape(iid), '"]'))) == null ? void 0 : _a.scrollIntoView({ block: "center" });
      }, 50);
    }
  }
  function instCardHtml(inst, def) {
    const fields = (def.fields || []).map((f) => {
      const cur = (inst.credentials || {})[f.name] || "";
      return '<div class="field"><label>'.concat(esc(f.label)).concat(cur ? "\uFF08\u5DF2\u914D\u7F6E: ".concat(esc(maskText(cur)), "\uFF09") : "", '</label>\n      <input type="').concat(f.secret ? "password" : "text", '" data-cred="').concat(esc(f.name), '"\n        placeholder="').concat(cur ? "\u7559\u7A7A\u4FDD\u6301\u4E0D\u53D8" : "\u8BF7\u8F93\u5165", '" autocomplete="off"></div>');
    }).join("");
    const opts = (def.options || []).map((o) => {
      var _a;
      const cur = (_a = (inst.options || {})[o.name]) != null ? _a : o.default;
      if (o.choices_from === "observed_models") {
        const state = (S.status && S.status.instances.find((i) => i.id === inst.id) || {}).state || {};
        const observed = (state.usages || []).map((u) => u.model).filter(Boolean);
        const choices = [...new Set([cur, ...observed].filter(Boolean))];
        return '<div class="field"><label>'.concat(esc(o.label), '</label><select data-opt="').concat(esc(o.name), '">').concat(choices.map((c) => '<option value="'.concat(esc(c), '" ').concat(cur === c ? "selected" : "", ">").concat(esc(c), "</option>")).join(""), "</select></div>");
      }
      if (o.choices) {
        const choices = o.choices.map((c) => '<option value="'.concat(esc(c), '" ').concat(cur === c ? "selected" : "", ">").concat(esc(c), "</option>")).join("");
        return '<div class="field"><label>'.concat(esc(o.label), '</label><select data-opt="').concat(esc(o.name), '">').concat(choices, "</select></div>");
      }
      return '<div class="field"><label>'.concat(esc(o.label), '</label><input type="text" data-opt="').concat(esc(o.name), '" value="').concat(esc(cur), '"></div>');
    }).join("");
    const help = (def.help || []).map((h) => '<div class="help-block"><span>'.concat(esc(h.text), "</span>").concat(h.url ? '<a href="'.concat(esc(h.url), '" target="_blank" rel="noreferrer">\u67E5\u770B\u83B7\u53D6\u6B65\u9AA4 \u2192</a>') : "", "</div>")).join("");
    return '<div class="inst-card" data-inst-edit="'.concat(esc(inst.id), '" data-type="').concat(esc(inst.type), '">\n    <div class="inst-card-head">\n      <input type="checkbox" data-en ').concat(inst.enabled ? "checked" : "", ' title="\u542F\u7528\u76D1\u63A7">\n      <span class="name">').concat(esc(def.name), '</span>\n      <input class="inst-name" data-name value="').concat(esc(inst.name), '" title="\u663E\u793A\u540D\u79F0" aria-label="\u663E\u793A\u540D\u79F0">\n      <select class="group-select" data-group aria-label="\u6765\u6E90\u8BA1\u8D39\u7C7B\u578B">\n        <option value="plan" ').concat(inst.group === "plan" ? "selected" : "", '>Plan</option>\n        <option value="api" ').concat(inst.group === "api" ? "selected" : "", '>API</option>\n      </select>\n      <button class="btn small" data-test="').concat(esc(inst.id), '">\u6D4B\u8BD5\u8FDE\u63A5</button>\n      <button class="btn small danger" data-del="').concat(esc(inst.id), '">\u5220\u9664</button>\n    </div>\n    ').concat(help, '\n    <div class="settings-grid">').concat(fields).concat(opts, '</div>\n    <div class="test-result hidden"></div>\n    <div class="inst-card-actions">\n      <span>\u540C\u4E00 provider \u7684\u591A\u4E2A Key \u4F1A\u81EA\u52A8\u5408\u5E76\u989D\u5EA6\u4E0E\u7528\u91CF\u7EDF\u8BA1</span>\n      <button class="btn small" data-add-after="').concat(esc(inst.id), '">\uFF0B \u65B0\u589E\u540C\u6765\u6E90 Key</button>\n    </div>\n  </div>');
  }
  function maskText(v) {
    if (!v) return "";
    const s = String(v);
    return s.length <= 8 ? "****" : s.slice(0, 3) + "****" + s.slice(-3);
  }
  function bindSettingsEvents(root, defs) {
    $("#set-notif", root).onclick = async () => {
      if (!("Notification" in window)) return alert("\u8BE5\u6D4F\u89C8\u5668\u4E0D\u652F\u6301\u684C\u9762\u901A\u77E5");
      const p = await Notification.requestPermission();
      $("#set-notif").textContent = p === "granted" ? "\u5DF2\u6388\u6743 \u2713" : "\u672A\u6388\u6743: " + p;
    };
    const addInstance = (type, afterId = null) => {
      const def = defs[type];
      let n = S.config.instances.filter((i) => i.type === type).length + 1;
      let nid = "".concat(type, "-").concat(n);
      while (S.config.instances.some((i) => i.id === nid)) nid = "".concat(type, "-").concat(++n);
      const instance = {
        id: nid,
        type,
        name: def.name,
        group: def.default_group,
        enabled: true,
        interval: def.default_interval,
        credentials: mapEntries(def.fields.map((f) => [f.name, ""])),
        options: mapEntries(def.options.map((o) => [o.name, o.default]))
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
      if (!confirm("\u786E\u5B9A\u5220\u9664\u8BE5\u5B9E\u4F8B\uFF1F")) return;
      S.config.instances = S.config.instances.filter((i) => i.id !== el.dataset.del);
      renderSettings(true);
    });
    $$("[data-test]", root).forEach((el) => el.onclick = async () => {
      const card = el.closest(".inst-card");
      const out = $(".test-result", card);
      out.classList.remove("hidden", "ok", "fail");
      out.textContent = "\u6D4B\u8BD5\u4E2D\u2026";
      const credentials = {}, options = {};
      $$("[data-cred]", card).forEach((i) => {
        if (i.value.trim()) credentials[i.dataset.cred] = i.value.trim();
      });
      $$("[data-opt]", card).forEach((s) => {
        options[s.dataset.opt] = s.value;
      });
      try {
        const r = await api(
          "/api/test/" + encodeURIComponent(el.dataset.test),
          {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ credentials, options })
          }
        );
        if (r.ok) {
          out.classList.add("ok");
          const statusText = { ok: "\u6B63\u5E38", partial: "\u90E8\u5206\u6570\u636E", stale: "\u6570\u636E\u9648\u65E7" }[r.status] || r.status || "\u6B63\u5E38";
          out.textContent = "\u2713 \u8FDE\u63A5\u6210\u529F \xB7 ".concat(statusText, "\n\u989D\u5EA6\u7A97\u53E3 ").concat((r.windows || []).length, " \xB7 \u4F59\u989D ").concat((r.balances || []).length, " \xB7 \u6A21\u578B\u8BB0\u5F55 ").concat((r.usages || []).length);
        } else {
          out.classList.add("fail");
          out.textContent = "\u2717 " + (r.error || "\u5931\u8D25") + (r.rawText ? "\n" + r.rawText.slice(0, 400) : "");
        }
      } catch (e) {
        out.classList.add("fail");
        out.textContent = "\u2717 " + e;
      }
    });
    $("#export-secrets", root).onclick = async () => {
      if (!confirm("\u5BFC\u51FA\u6587\u4EF6\u5305\u542B\u660E\u6587\u5BC6\u94A5\uFF08API Key / AK / SK / \u63A8\u9001 URL\uFF09\uFF0C\u8BF7\u4EC5\u5728\u53EF\u4FE1\u8BBE\u5907\u4E0A\u4FDD\u5B58\u3002\u7EE7\u7EED\uFF1F")) return;
      const resp = await fetch(
        "/api/config/export?secrets=1",
        { headers: { "X-TokenMonitor-Confirm": "1" } }
      );
      if (!resp.ok) {
        alert("\u5BFC\u51FA\u5931\u8D25: HTTP " + resp.status);
        return;
      }
      const blob = await resp.blob();
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = "tokenmonitor-config-secrets.json";
      a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 3e4);
    };
    $("#import-file", root).onchange = async (e) => {
      const file = e.target.files[0];
      if (!file) return;
      try {
        const text = await file.text();
        await api("/api/config/import", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: text
        });
        alert("\u5BFC\u5165\u6210\u529F");
        await loadConfig();
        pollOnce();
      } catch (err) {
        alert("\u5BFC\u5165\u5931\u8D25: " + err);
      }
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
        webhook_url: $("#set-hook", root).value.trim()
      },
      instances: []
    };
    $$(".inst-card", root).forEach((card) => {
      const inst = {
        id: card.dataset.instEdit,
        type: card.dataset.type,
        name: $("[data-name]", card).value.trim() || card.dataset.instEdit,
        group: $("[data-group]", card).value,
        enabled: $("[data-en]", card).checked,
        credentials: {},
        options: {}
      };
      $$("[data-cred]", card).forEach((el) => {
        inst.credentials[el.dataset.cred] = el.value.trim() ? el.value.trim() : MASK;
      });
      $$("[data-opt]", card).forEach((el) => {
        inst.options[el.dataset.opt] = el.value;
      });
      patch.instances.push(inst);
    });
    return patch;
  }
  async function saveSettings(root) {
    const patch = collectSettings(root);
    try {
      await api("/api/config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(patch)
      });
      const btn = $("#save-all", root);
      btn.textContent = "\u5DF2\u4FDD\u5B58 \u2713";
      setTimeout(() => {
        btn.textContent = "\u4FDD\u5B58\u5168\u90E8\u8BBE\u7F6E";
      }, 1500);
      await loadConfig();
      pollOnce();
      try {
        localStorage.removeItem(THEME_LS_KEY);
      } catch (e) {
      }
      applyTheme();
      syncThemeSwitch();
      startEinkReload();
    } catch (e) {
      alert("\u4FDD\u5B58\u5931\u8D25: " + e);
    }
  }
  function maybeWizard(st) {
    if (S.wizardDone) return;
    const configured = st.instances.some((i) => i.configured);
    if (configured) {
      S.wizardDone = true;
      localStorage.setItem("tm-wizard-done", "1");
      return;
    }
    showWizard();
  }
  function showWizard() {
    $("#wizard").classList.remove("hidden");
    const defs = S.meta.sourceDefs;
    const body = $("#wizard-body");
    body.innerHTML = Object.entries(defs).map(([type, d]) => '\n    <div class="inst-card" data-wtype="'.concat(esc(type), '">\n      <div class="inst-card-head"><span class="name">').concat(esc(d.name), "</span>\n        <select data-wgroup>").concat(d.default_group === "plan" ? '<option value="plan" selected>Plan</option><option value="api">API</option>' : '<option value="api" selected>API</option><option value="plan">Plan</option>', "</select></div>\n      ").concat((d.help || []).map((h) => '<div class="help-block"><span>'.concat(esc(h.text), "</span>").concat(h.url ? '<a href="'.concat(esc(h.url), '" target="_blank" rel="noreferrer">\u67E5\u770B\u83B7\u53D6\u6B65\u9AA4 \u2192</a>') : "", "</div>")).join(""), '\n      <div class="settings-grid">').concat((d.fields || []).map((f) => '<div class="field"><label>'.concat(esc(f.label), '</label><input type="').concat(f.secret ? "password" : "text", '" data-wcred="').concat(esc(f.name), '" autocomplete="off"></div>')).join(""), "\n      ").concat((d.options || []).map((o) => o.choices ? '<div class="field"><label>'.concat(esc(o.label), '</label><select data-wopt="').concat(esc(o.name), '">').concat(o.choices.map((c) => "<option>".concat(esc(c), "</option>")).join(""), "</select></div>") : '<div class="field"><label>'.concat(esc(o.label), '</label><input type="text" data-wopt="').concat(esc(o.name), '" value="').concat(esc(o.default || ""), '"></div>')).join(""), "\n      </div>\n    </div>")).join("");
    $("#wizard-skip").textContent = "\u4FDD\u5B58\u5E76\u5B8C\u6210";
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
        $$("[data-wopt]", card).forEach((el) => {
          opts[el.dataset.wopt] = el.value;
        });
        instances.push({
          id: "".concat(type, "-main"),
          type,
          name: def.name,
          group: $("[data-wgroup]", card).value,
          enabled: true,
          interval: def.default_interval,
          credentials: creds,
          options: opts
        });
      });
      if (instances.length) {
        try {
          await api("/api/config", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ instances })
          });
        } catch (e) {
          alert("\u4FDD\u5B58\u5931\u8D25: " + e);
        }
      }
      S.wizardDone = true;
      localStorage.setItem("tm-wizard-done", "1");
      $("#wizard").classList.add("hidden");
      pollOnce();
    };
  }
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
    _pollTimer = setInterval(pollOnce, 6e4);
  }
  function syncThemeSwitch() {
    const btn = $("#theme-switch");
    if (!btn) return;
    const on = isEinkTheme();
    btn.classList.toggle("on", on);
    btn.setAttribute("aria-checked", on ? "true" : "false");
    const label = $("#theme-switch-text", btn);
    const text = on ? "\u58A8\u6C34\u5C4F" : "\u6807\u51C6";
    if (label && label.textContent !== text) label.textContent = text;
  }
  function bindThemeSwitch() {
    const btn = $("#theme-switch");
    if (!btn) return;
    btn.onclick = () => {
      const next = isEinkTheme() ? "dark" : "eink";
      try {
        localStorage.setItem(THEME_LS_KEY, next);
      } catch (e) {
      }
      if (THEME_OVERRIDE) {
        THEME_OVERRIDE = null;
        try {
          const url = new URL(location.href);
          url.searchParams.delete("theme");
          history.replaceState(null, "", url.pathname + url.search + url.hash);
        } catch (e) {
        }
      }
      applyTheme();
      syncThemeSwitch();
      startEinkReload();
      startPolling();
      pollOnce();
      if (S.status && S.tab === "dashboard") renderDashboard();
    };
    syncThemeSwitch();
  }
  let _einkTimer = null;
  function startEinkReload() {
    if (_einkTimer) {
      clearTimeout(_einkTimer);
      _einkTimer = null;
    }
    if (!isEinkTheme()) return;
    const minutes = S.status && S.status.settings.einkReloadMinutes || 10;
    _einkTimer = setTimeout(() => location.reload(), minutes * 6e4);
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
      if (S.tab !== "dashboard") switchTab(S.tab);
    } catch (e) {
      $("#conn-banner").classList.remove("hidden");
    }
    startPolling();
    setInterval(advanceAlert, 9e3);
    let _rsTimer = null;
    window.addEventListener("resize", () => {
      clearTimeout(_rsTimer);
      _rsTimer = setTimeout(() => {
        if (S.status && S.tab === "dashboard") renderDashboard();
      }, 180);
    });
    setInterval(() => {
      if (!S.status || S.tab !== "dashboard") return;
      const root = $("#dash-groups");
      refreshCountdowns(root);
      refreshPeakStrips(root);
    }, 1e3);
  }
  if (qs.has("env")) {
    const box = document.createElement("div");
    box.style.cssText = "position:fixed;right:6px;bottom:6px;z-index:99;background:#000c;color:#0ff;font:12px/1.5 monospace;padding:6px 10px;border-radius:6px;pointer-events:none";
    const renderEnv = () => {
      const cards = [...document.querySelectorAll(".card")];
      box.textContent = "iw=".concat(innerWidth, " ih=").concat(innerHeight, " ch=").concat(document.documentElement.clientHeight, " ") + "dpr=".concat(devicePixelRatio, " vh=").concat(getComputedStyle(document.documentElement).getPropertyValue("--vh").trim(), " ") + "card=".concat(cards[0] ? Math.round(cards[0].getBoundingClientRect().height) : "?", " n=").concat(cards.length);
      document.body.appendChild(box);
    };
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", renderEnv);
    else renderEnv();
    setTimeout(renderEnv, 6e3);
  }
  window.addEventListener("resize", applyViewportHeight);
  window.addEventListener("orientationchange", () => setTimeout(applyViewportHeight, 250));
  applyViewportHeight();
  let _resumeTimer = null;
  function resumeRefresh() {
    if (!S.status) return;
    if (S.lastDataTs && Date.now() - S.lastDataTs < 3e4) return;
    clearTimeout(_resumeTimer);
    _resumeTimer = setTimeout(() => pollOnce(), 150);
  }
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) resumeRefresh();
  });
  window.addEventListener("pageshow", resumeRefresh);
  window.addEventListener("focus", resumeRefresh);
  init();
})();
