/* 可观测日志平台 前端：原生 JS + 原生 SVG，无外部依赖 */
(function () {
  "use strict";

  const BASE = (document.querySelector("base")?.getAttribute("href") || "/").replace(/\/$/, "");
  const state = {
    user: null,
    csrf: null,
    route: "overview",
    refreshTimer: null,
    logSource: null,
    resource: { service: "_host", rangeMs: 3600000, step: "auto" },
    alertsTab: "active",
    servicesCache: null,
    logs: { service: null, rangeMs: 7 * 86400000, level: "", q: "", live: false, serviceFilter: "" },
  };

  const SERVICE_METRICS = {
    _host: ["cpu_percent", "mem_used_percent", "disk_used_percent", "load1"],
    _log: ["log_process_cpu_percent", "log_process_rss_mb", "log_db_size_mb", "log_ingest_lag_ms"],
  };
  const METRIC_LABELS = {
    cpu_percent: "CPU 使用率", mem_used_percent: "内存使用率", disk_used_percent: "磁盘使用率", load1: "1 分钟负载",
    service_up: "服务健康", health_latency_ms: "健康检查耗时", process_rss_mb: "进程内存", process_fd_count: "进程句柄数",
    log_process_cpu_percent: "平台进程 CPU", log_process_rss_mb: "平台进程内存", log_db_size_mb: "数据库体积",
    log_ingest_lag_ms: "采集延迟", log_rows: "日志行数", log_truncation_events: "日志截断次数",
  };
  const STATUS_TEXT = { healthy: "健康", degraded: "降级", unhealthy: "不可用", unknown: "未知" };
  const ALERT_STATUS_TEXT = { firing: "触发中", acknowledged: "已确认", silenced: "已静默", resolved: "已恢复", pending: "待触发" };
  const SEVERITY_TEXT = { critical: "严重", high: "高", medium: "中", low: "低", info: "提示" };

  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));

  function esc(value) {
    return String(value === null || value === undefined ? "" : value)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }
  function fmtTime(ms, short) {
    if (!ms) return "-";
    const d = new Date(Number(ms));
    if (Number.isNaN(d.getTime())) return String(ms);
    const p = (n) => String(n).padStart(2, "0");
    if (short) return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
  }
  function fmtAgo(ms) {
    if (!ms) return "-";
    const sec = Math.max(0, Math.floor((Date.now() - Number(ms)) / 1000));
    if (sec < 60) return `${sec} 秒前`;
    if (sec < 3600) return `${Math.floor(sec / 60)} 分钟前`;
    if (sec < 86400) return `${Math.floor(sec / 3600)} 小时前`;
    return `${Math.floor(sec / 86400)} 天前`;
  }
  function fmtVal(v, digits) {
    if (v === null || v === undefined || Number.isNaN(Number(v))) return "-";
    const n = Number(v);
    if (Math.abs(n) >= 10000) return n.toLocaleString("zh-CN", { maximumFractionDigits: 0 });
    return n.toFixed(digits === undefined ? (Math.abs(n) < 10 ? 2 : 1) : digits);
  }
  function badge(text, cls) { return `<span class="badge ${esc(cls || "unknown")}">${esc(text)}</span>`; }
  function statusBadge(status) { return badge(STATUS_TEXT[status] || status || "未知", status || "unknown"); }
  function alertStatusBadge(status) { return badge(ALERT_STATUS_TEXT[status] || status, status); }
  function severityBadge(sev) { return badge(SEVERITY_TEXT[sev] || sev, sev === "critical" || sev === "high" ? "critical" : sev === "medium" ? "warn" : "info"); }

  function toast(message, isError) {
    const el = $("#toast");
    el.textContent = message;
    el.className = "toast" + (isError ? " error" : "");
    clearTimeout(el._timer);
    el._timer = setTimeout(() => el.classList.add("hidden"), 3500);
  }

  async function api(path, options) {
    const opts = Object.assign({ credentials: "same-origin", headers: {} }, options || {});
    opts.headers = Object.assign({}, opts.headers);
    if (opts.body && !(opts.body instanceof FormData) && !opts.headers["Content-Type"]) {
      opts.headers["Content-Type"] = "application/json";
      if (typeof opts.body !== "string") opts.body = JSON.stringify(opts.body);
    }
    const method = (opts.method || "GET").toUpperCase();
    if (method !== "GET" && method !== "HEAD" && state.csrf) opts.headers["X-CSRF-Token"] = state.csrf;
    const resp = await fetch(BASE + path, opts);
    let data = null;
    const text = await resp.text();
    try { data = text ? JSON.parse(text) : null; } catch (_) { data = text; }
    if (resp.status === 401) {
      showLogin();
      throw new Error((data && data.error && data.error.message) || "请先登录");
    }
    if (!resp.ok) {
      const msg = (data && data.error && data.error.message) || `请求失败（${resp.status}）`;
      throw new Error(msg);
    }
    return data;
  }

  /* ---------- 登录与外壳 ---------- */
  function showLogin() {
    closeLogStream();
    clearRefresh();
    state.user = null;
    $("#app-shell").classList.add("hidden");
    $("#login-view").classList.remove("hidden");
    setTimeout(() => $("#login-username")?.focus(), 30);
  }
  function showApp() {
    $("#login-view").classList.add("hidden");
    $("#app-shell").classList.remove("hidden");
    $("#user-label").textContent = `${state.user.username}（${state.user.role}）`;
  }
  async function boot() {
    $("#login-form").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const err = $("#login-error");
      err.classList.add("hidden");
      try {
        const res = await fetch(BASE + "/api/auth/login", {
          method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ username: $("#login-username").value.trim(), password: $("#login-password").value }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error((data.error && data.error.message) || "登录失败");
        state.user = data.user; state.csrf = data.csrf_token;
        showApp();
        if (!location.hash) location.hash = "#/logs";
        route();
      } catch (e) {
        err.textContent = e.message; err.classList.remove("hidden");
      }
    });
    $("#logout-btn").addEventListener("click", async () => {
      try { await api("/api/auth/logout", { method: "POST" }); } catch (_) {}
      showLogin();
    });
    $("#refresh-btn").addEventListener("click", () => route(true));
    $("#modal-close").addEventListener("click", closeModal);
    $("#modal").addEventListener("click", (e) => { if (e.target.id === "modal") closeModal(); });
    window.addEventListener("hashchange", () => route());
    try {
      const me = await api("/api/me");
      state.user = me; state.csrf = me.csrf_token;
      showApp();
      if (!location.hash) location.hash = "#/logs";
      route();
    } catch (_) { showLogin(); }
  }

  /* ---------- 路由 ---------- */
  function clearRefresh() { if (state.refreshTimer) { clearInterval(state.refreshTimer); state.refreshTimer = null; } }
  function closeLogStream() { if (state.logSource) { state.logSource.close(); state.logSource = null; } }
  function parseHash() {
    const raw = (location.hash || "#/overview").replace(/^#\/?/, "");
    const parts = raw.split("?");
    return { path: parts[0] || "overview", query: new URLSearchParams(parts[1] || "") };
  }
  function route(force) {
    if (!state.user) return;
    closeLogStream(); clearRefresh();
    const { path, query } = parseHash();
    let navKey = path.split("/")[0];
    if (navKey === "services") navKey = "logs";
    state.route = navKey;
    $$("#nav a").forEach((a) => a.classList.toggle("active", a.dataset.route === navKey));
    const content = $("#content");
    content.innerHTML = `<div class="empty">加载中…</div>`;
    if (path.startsWith("services/")) {
      const id = decodeURIComponent(path.slice("services/".length));
      const tab = query.get("tab") || "logs";
      setTitle(tab === "overview" ? "服务概览" : "服务日志", id);
      renderServiceDetail(id, tab).catch(showPageError);
    } else if (path === "logs") {
      const service = query.get("service");
      if (service) state.logs.service = service;
      setTitle("日志", "选择服务后查看日志、搜索与实时跟踪");
      renderLogs().catch(showPageError);
    } else if (path === "resources") {
      const service = query.get("service");
      if (service) state.resource.service = service;
      setTitle("资源趋势", "主机、服务与平台自身的资源占用变化");
      renderResources().catch(showPageError);
    } else if (path === "alerts") {
      setTitle("告警中心", "告警事件、处置与规则");
      renderAlerts().catch(showPageError);
    } else if (path === "self") {
      setTitle("平台自检", "平台自身状态、资源与日志采集健康");
      renderSelf().catch(showPageError);
    } else if (path === "settings") {
      setTitle("设置与用户", "配置状态、用户与审计");
      renderSettings().catch(showPageError);
    } else {
      setTitle("总览", "服务健康与关键信号");
      renderOverview().catch(showPageError);
    }
  }
  function setTitle(title, subtitle) { $("#page-title").textContent = title; $("#page-subtitle").textContent = subtitle || ""; }
  function showPageError(err) {
    $("#content").innerHTML = `<div class="card"><h4>加载失败</h4><p>${esc(err.message || err)}</p><button class="btn" onclick="location.reload()">重新加载</button></div>`;
  }

  /* ---------- SVG 图表 ---------- */
  function fmtAxis(v) {
    const a = Math.abs(v);
    if (a >= 1000) return (v / 1000).toFixed(a % 1000 === 0 ? 0 : 1) + "k";
    if (a >= 10) return v.toFixed(0);
    if (a >= 1) return v.toFixed(a % 1 === 0 ? 0 : 1);
    if (a === 0) return "0";
    return v.toFixed(2);
  }
  function chartSvg(points, opts) {
    opts = opts || {};
    const W = opts.width || 720, H = opts.height || 210;
    const pad = opts.spark ? { l: 2, r: 2, t: 2, b: 2 } : { l: 56, r: 18, t: 18, b: 26 };
    const thresholds = opts.thresholds || [];
    const vals = points.map((p) => Number(p.avg)).filter((v) => Number.isFinite(v));
    if (!vals.length) return `<div class="empty">暂无数据</div>`;
    const dataMin = Math.min(...vals), dataMax = Math.max(...vals);
    let min = dataMin, max = dataMax;
    if (min === max) { const d = Math.abs(min) || 1; min -= d * 0.15; max += d * 0.15; }
    else { const s = max - min; min -= s * 0.18; max += s * 0.18; }
    if (dataMin >= 0 && min < 0) min = 0;
    if (dataMax <= 0 && max > 0) max = 0;
    // 按数据自身范围取整刻度，避免阈值远高于数据时把曲线压成一条直线
    let axisMin = min, axisMax = max, ticks = [];
    if (!opts.spark) {
      const rough = (max - min) / 4;
      const mag = Math.pow(10, Math.floor(Math.log10(rough || 1)));
      const norm = rough / mag;
      const step = (norm <= 1 ? 1 : norm <= 2 ? 2 : norm <= 2.5 ? 2.5 : norm <= 5 ? 5 : 10) * mag;
      axisMin = Math.floor(min / step) * step;
      axisMax = Math.ceil(max / step) * step;
      if (dataMin >= 0 && axisMin < 0) axisMin = 0;
      const count = Math.max(2, Math.round((axisMax - axisMin) / step));
      for (let i = 0; i <= count; i++) ticks.push(axisMin + ((axisMax - axisMin) * i) / count);
      min = axisMin; max = axisMax;
    }
    const plotW = W - pad.l - pad.r, plotH = H - pad.t - pad.b;
    const x = (i) => pad.l + (points.length <= 1 ? plotW / 2 : (i / (points.length - 1)) * plotW);
    const y = (v) => pad.t + (1 - (v - min) / (max - min || 1)) * plotH;
    const color = opts.color || "#1f7a8c";
    const fmt = (v) => fmtVal(v);
    let svg = `<svg viewBox="0 0 ${W} ${H}" role="img" preserveAspectRatio="none">`;
    if (!opts.spark) {
      ticks.forEach((tv) => {
        const gy = y(tv);
        svg += `<line x1="${pad.l}" y1="${gy.toFixed(1)}" x2="${W - pad.r}" y2="${gy.toFixed(1)}" stroke="#eef2f6" stroke-width="1"/>`;
        svg += `<text x="${pad.l - 7}" y="${(gy + 4).toFixed(1)}" text-anchor="end" font-size="11" fill="#7b8a9a">${esc(fmtAxis(tv))}</text>`;
      });
      const tickCount = Math.min(4, points.length);
      for (let i = 0; i < tickCount; i++) {
        const idx = tickCount === 1 ? 0 : Math.round((i * (points.length - 1)) / (tickCount - 1));
        const tx = x(idx);
        const label = new Date(points[idx].ts).toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit", hour12: false });
        svg += `<text x="${tx}" y="${H - 7}" text-anchor="${i === 0 ? "start" : i === tickCount - 1 ? "end" : "middle"}" font-size="10.5" fill="#7b8a9a">${esc(label)}</text>`;
      }
      thresholds.forEach((t) => {
        if (typeof t.value !== "number" || t.value < min || t.value > max) return;
        const ty = y(t.value);
        const tc = t.severity === "critical" ? "#d04545" : "#d88a1f";
        svg += `<line x1="${pad.l}" y1="${ty.toFixed(1)}" x2="${W - pad.r}" y2="${ty.toFixed(1)}" stroke="${tc}" stroke-width="1" stroke-dasharray="4 4"/>`;
        svg += `<text x="${W - pad.r}" y="${(ty - 4).toFixed(1)}" text-anchor="end" font-size="10.5" fill="${tc}">${esc(t.name || "阈值")} ${esc(fmt(t.value))}${esc(opts.unit || "")}</text>`;
      });
    }
    const dPath = points.map((p, i) => `${i === 0 ? "M" : "L"}${x(i).toFixed(1)},${y(Number(p.avg)).toFixed(1)}`).join(" ");
    if (!opts.spark && points.length > 1) {
      const area = `${dPath} L${x(points.length - 1).toFixed(1)},${(pad.t + plotH).toFixed(1)} L${x(0).toFixed(1)},${(pad.t + plotH).toFixed(1)} Z`;
      svg += `<path d="${area}" fill="${color}" opacity="0.08"/>`;
    }
    svg += `<path d="${dPath}" fill="none" stroke="${color}" stroke-width="${opts.spark ? 1.5 : 2}" stroke-linejoin="round" stroke-linecap="round"/>`;
    if (!opts.spark) {
      points.forEach((p, i) => {
        svg += `<circle cx="${x(i).toFixed(1)}" cy="${y(Number(p.avg)).toFixed(1)}" r="2" fill="${color}"><title>${esc(fmtTime(p.ts))}\n${esc(fmt(p.avg))}${esc(opts.unit || "")}</title></circle>`;
      });
      if (points.length) {
        const li = points.length - 1, lp = points[li], lx = x(li), ly = y(Number(lp.avg));
        const anchor = lx > W - 90 ? "end" : "middle";
        const label = `${fmt(lp.avg)}${opts.unit || ""}`;
        svg += `<circle cx="${lx.toFixed(1)}" cy="${ly.toFixed(1)}" r="4" fill="${color}" stroke="#fff" stroke-width="1.5"/>`;
        svg += `<text x="${(lx + (anchor === "end" ? 0 : 0)).toFixed(1)}" y="${Math.max(12, ly - 9).toFixed(1)}" text-anchor="${anchor}" font-size="11" font-weight="700" fill="${color}">${esc(label)}</text>`;
      }
    }
    svg += `</svg>`;
    return svg;
  }

  function chartStats(points) {
    const vals = points.map((p) => Number(p.avg)).filter((v) => Number.isFinite(v));
    if (!vals.length) return "";
    const latest = vals[vals.length - 1];
    const avg = vals.reduce((a, b) => a + b, 0) / vals.length;
    return { latest, avg, min: Math.min(...vals), max: Math.max(...vals) };
  }
  function chartMetaHtml(points, thresholds, unit) {
    const s = chartStats(points);
    if (!s) return "";
    const th = (thresholds || []).map((t) => `阈值 ${esc(fmtVal(t.value))}${esc(unit || "")}`).join(" · ");
    return `<div class="chart-stats">
      <span>最新 <b>${esc(fmtVal(s.latest))}${esc(unit || "")}</b></span>
      <span>平均 <b>${esc(fmtVal(s.avg))}${esc(unit || "")}</b></span>
      <span>最小 <b>${esc(fmtVal(s.min))}${esc(unit || "")}</b></span>
      <span>最大 <b>${esc(fmtVal(s.max))}${esc(unit || "")}</b></span>
      ${th ? `<span class="chart-threshold">${th}</span>` : ""}
    </div>`;
  }

  function chartCard(title, points, thresholds, unit, color) {
    const s = chartStats(points);
    return `<div class="chart-box">
      <div class="chart-title"><strong>${esc(title)}</strong><span>最新：${esc(s ? fmtVal(s.latest) : "-")}${esc(unit || "")}</span></div>
      ${chartMetaHtml(points, thresholds, unit)}
      ${chartSvg(points, { thresholds: thresholds || [], unit: unit || "", color: color || "#1f7a8c" })}
    </div>`;
  }

  function sparkline(points) {
    if (!points || !points.length) return `<div class="spark"></div>`;
    return `<div class="spark">${chartSvg(points, { spark: true, height: 42, color: "#1f7a8c" })}</div>`;
  }

  /* ---------- 总览 ---------- */
  async function renderOverview() {
    const d = await api("/api/overview");
    const s = d.services;
    const host = d.host || {};
    const trends = d.host_trends || {};
    const kpis = `
      <div class="grid c4 page-section">
        <div class="card kpi"><h4>服务健康</h4><div class="value">${s.healthy}/${s.total}</div><div class="sub">健康 · 降级 ${s.degraded} · 不可用 ${s.unhealthy}</div></div>
        <div class="card kpi"><h4>活跃告警</h4><div class="value" style="color:${d.active_alerts ? "var(--bad)" : "var(--ok)"}">${d.active_alerts}</div><div class="sub">最近 1 小时错误日志 ${d.error_count_1h} 条</div></div>
        <div class="card kpi"><h4>主机 CPU</h4><div class="value">${fmtVal(host.cpu_percent)}%</div><div class="sub">1 分钟负载 ${fmtVal(host.load1)}</div></div>
        <div class="card kpi"><h4>主机内存 / 磁盘</h4><div class="value">${fmtVal(host.mem_used_percent)}%</div><div class="sub">磁盘已用 ${fmtVal(host.disk_used_percent)}%</div></div>
      </div>`;
    const trendCards = `
      <div class="grid c3 page-section">
        <div class="card"><h4>CPU 近 24 小时 · 最新 ${esc(fmtVal((chartStats(trends.cpu_percent || []) || {}).latest))}%</h4>${sparkline(trends.cpu_percent || [])}</div>
        <div class="card"><h4>内存近 24 小时 · 最新 ${esc(fmtVal((chartStats(trends.mem_used_percent || []) || {}).latest))}%</h4>${sparkline(trends.mem_used_percent || [])}</div>
        <div class="card"><h4>磁盘近 24 小时 · 最新 ${esc(fmtVal((chartStats(trends.disk_used_percent || []) || {}).latest))}%</h4>${sparkline(trends.disk_used_percent || [])}</div>
      </div>`;
    const rows = (d.service_items || []).map((svc) => `
      <tr class="clickable" onclick="location.hash='#/services/${encodeURIComponent(svc.id)}'">
        <td><strong>${esc(svc.name)}</strong><div class="small muted">${esc(svc.id)}${svc.group ? " · " + esc(svc.group) : ""}</div></td>
        <td>${statusBadge(svc.status)}</td>
        <td>${svc.active_alerts ? badge(String(svc.active_alerts), "bad") : "0"}</td>
        <td class="small">${svc.last_ok_at ? fmtAgo(svc.last_ok_at) : "-"}</td>
        <td class="small">${svc.last_latency_ms !== null && svc.last_latency_ms !== undefined ? fmtVal(svc.last_latency_ms, 0) + " ms" : "-"}</td>
        <td class="small muted">${esc(svc.last_error || "")}</td>
      </tr>`).join("");
    const alerts = (d.active_alert_items || []).map((a) => `
      <tr><td class="small nowrap">${fmtTime(a.started_at, true)}</td><td>${severityBadge(a.severity)}</td><td>${esc(a.service_id)}</td><td>${esc(a.summary || a.rule_id)}</td><td>${alertStatusBadge(a.status)}</td></tr>`).join("");
    const deploys = (d.recent_deploys || []).map((x) => `
      <tr><td class="small nowrap">${fmtTime(x.ts, true)}</td><td>${esc(x.service_id)}</td><td>${esc(x.version || "-")}</td><td>${esc(x.status || "-")}</td><td>${esc(x.operator || "-")}</td></tr>`).join("");
    $("#content").innerHTML = `${kpis}${trendCards}
      <div class="page-section card">
        <div class="section-head"><h3>服务列表</h3><span class="muted small">点击行进入该服务的日志页，页面内可切到服务概览</span></div>
        <div class="table-wrap"><table><thead><tr><th>服务</th><th>状态</th><th>活跃告警</th><th>最近正常</th><th>最近耗时</th><th>最近错误</th></tr></thead>
        <tbody>${rows || `<tr><td colspan="6" class="empty">暂无服务配置</td></tr>`}</tbody></table></div>
      </div>
      <div class="grid c2 page-section">
        <div class="card"><div class="section-head"><h3>活跃告警</h3><a href="#/alerts" class="small">查看全部 →</a></div>
          <div class="table-wrap"><table><thead><tr><th>开始</th><th>级别</th><th>服务</th><th>摘要</th><th>状态</th></tr></thead><tbody>${alerts || `<tr><td colspan="5" class="empty">当前没有活跃告警</td></tr>`}</tbody></table></div></div>
        <div class="card"><div class="section-head"><h3>最近发布</h3></div>
          <div class="table-wrap"><table><thead><tr><th>时间</th><th>服务</th><th>版本</th><th>状态</th><th>操作人</th></tr></thead><tbody>${deploys || `<tr><td colspan="5" class="empty">暂无发布记录</td></tr>`}</tbody></table></div></div>
      </div>`;
    clearRefresh();
    state.refreshTimer = setInterval(() => { if (state.route === "overview") renderOverview().catch(() => {}); }, 30000);
  }

  /* ---------- 资源趋势 ---------- */
  async function ensureServices() {
    if (!state.servicesCache) state.servicesCache = await api("/api/services");
    return state.servicesCache.items || [];
  }
  async function renderResources() {
    const services = await ensureServices();
    const svcOptions = [`<option value="_host" ${state.resource.service === "_host" ? "selected" : ""}>主机</option>`,
      `<option value="_log" ${state.resource.service === "_log" ? "selected" : ""}>平台自身</option>`]
      .concat(services.map((s) => `<option value="${esc(s.id)}" ${state.resource.service === s.id ? "selected" : ""}>${esc(s.name)} (${esc(s.id)})</option>`)).join("");
    const rangeOptions = [[3600000, "最近 1 小时"], [6 * 3600000, "最近 6 小时"], [24 * 3600000, "最近 24 小时"], [7 * 86400000, "最近 7 天"]]
      .map(([v, t]) => `<option value="${v}" ${Number(state.resource.rangeMs) === v ? "selected" : ""}>${t}</option>`).join("");
    const stepOptions = [["auto", "自动"], ["60", "60 秒"], ["300", "5 分钟"], ["3600", "1 小时"]]
      .map(([v, t]) => `<option value="${v}" ${String(state.resource.step) === v ? "selected" : ""}>${t}</option>`).join("");
    $("#content").innerHTML = `
      <div class="card page-section">
        <div class="toolbar">
          <label>对象<select id="res-service">${svcOptions}</select></label>
          <label>时间范围<select id="res-range">${rangeOptions}</select></label>
          <label>聚合步长<select id="res-step">${stepOptions}</select></label>
          <button id="res-reload" class="btn primary">刷新</button>
          <span class="muted small">阈值线来自告警规则；点击图例可查看具体时间点</span>
        </div>
        <div id="res-charts" class="grid c2"><div class="empty">加载中…</div></div>
      </div>`;
    const bind = () => {
      $("#res-service").addEventListener("change", (e) => { state.resource.service = e.target.value; loadResourceCharts(); });
      $("#res-range").addEventListener("change", (e) => { state.resource.rangeMs = Number(e.target.value); loadResourceCharts(); });
      $("#res-step").addEventListener("change", (e) => { state.resource.step = e.target.value; loadResourceCharts(); });
      $("#res-reload").addEventListener("click", () => loadResourceCharts());
    };
    bind();
    await loadResourceCharts();
    clearRefresh();
    state.refreshTimer = setInterval(() => { if (state.route === "resources") loadResourceCharts().catch(() => {}); }, 30000);
  }
  async function loadResourceCharts() {
    const service = state.resource.service;
    const metrics = SERVICE_METRICS[service] || ["service_up", "health_latency_ms", "process_rss_mb", "process_fd_count"];
    const to = Date.now(), from = to - Number(state.resource.rangeMs);
    const qs = new URLSearchParams({ service, metric: metrics.join(","), from: String(from), to: String(to), step: state.resource.step });
    const data = await api("/api/metrics/query?" + qs.toString());
    const box = $("#res-charts");
    if (!box) return;
    const byMetric = {};
    (data.series || []).forEach((s) => { byMetric[s.metric] = s; });
    box.innerHTML = metrics.map((m) => {
      const s = byMetric[m] || { points: [], unit: "", metric: m };
      const ths = (data.thresholds || []).filter((t) => t.metric === m);
      const latest = s.points.length ? s.points[s.points.length - 1].avg : null;
      return `<div class="chart-box">
        <div class="chart-title"><strong>${esc(METRIC_LABELS[m] || m)} <span class="muted small">${esc(m)}</span></strong><span>最新：${esc(fmtVal(latest))}${esc(s.unit || "")}</span></div>
        ${chartMetaHtml(s.points || [], ths, s.unit || "")}
        ${chartSvg(s.points || [], { thresholds: ths, unit: s.unit || "", color: m.includes("cpu") ? "#2c6eaa" : m.includes("mem") || m.includes("rss") ? "#7b5ea7" : m.includes("disk") || m.includes("db") ? "#d88a1f" : "#1f7a8c" })}
      </div>`;
    }).join("");
  }

  /* ---------- 告警中心 ---------- */
  async function renderAlerts() {
    const tab = state.alertsTab;
    $("#content").innerHTML = `
      <div class="tabs">
        <button data-tab="active" class="${tab === "active" ? "active" : ""}">活跃告警</button>
        <button data-tab="all" class="${tab === "all" ? "active" : ""}">全部事件</button>
        <button data-tab="rules" class="${tab === "rules" ? "active" : ""}">规则</button>
      </div>
      <div id="alerts-body"><div class="empty">加载中…</div></div>`;
    $$(".tabs button").forEach((b) => b.addEventListener("click", () => { state.alertsTab = b.dataset.tab; renderAlerts().catch(showPageError); }));
    if (tab === "rules") return renderAlertRules();
    const q = tab === "active" ? "?status=active&limit=300" : "?limit=300";
    const data = await api("/api/alerts" + q);
    const rows = (data.items || []).map((a) => {
      let actions = `<button class="btn sm" data-detail="${a.id}">详情</button>`;
      if (["firing", "acknowledged", "silenced"].includes(a.status)) {
        if (state.user.role !== "viewer") {
          if (a.status === "firing") actions += ` <button class="btn sm" data-ack="${a.id}">确认</button>`;
          actions += ` <button class="btn sm" data-silence="${a.id}">静默</button> <button class="btn sm danger" data-resolve="${a.id}">手工关闭</button>`;
        }
      }
      return `<tr>
        <td class="small nowrap">${fmtTime(a.started_at, true)}</td>
        <td>${severityBadge(a.severity)}</td>
        <td>${esc(a.service_id)}</td>
        <td><div>${esc(a.summary || a.rule_id)}</div><div class="small muted">${esc(a.rule_id)}${a.ended_at ? " · 结束 " + fmtTime(a.ended_at, true) : ""}</div></td>
        <td>${alertStatusBadge(a.status)}</td>
        <td class="nowrap">${actions}</td>
      </tr>`;
    }).join("");
    $("#alerts-body").innerHTML = `<div class="card table-wrap"><table>
      <thead><tr><th>开始时间</th><th>级别</th><th>服务</th><th>摘要</th><th>状态</th><th>操作</th></tr></thead>
      <tbody>${rows || `<tr><td colspan="6" class="empty">暂无告警事件</td></tr>`}</tbody></table></div>`;
    $$("#alerts-body [data-detail]").forEach((b) => b.addEventListener("click", () => showAlertDetail(b.dataset.detail)));
    $$("#alerts-body [data-ack]").forEach((b) => b.addEventListener("click", async () => {
      try { await api(`/api/alerts/${b.dataset.ack}/ack`, { method: "POST" }); toast("已确认"); renderAlerts(); } catch (e) { toast(e.message, true); }
    }));
    $$("#alerts-body [data-silence]").forEach((b) => b.addEventListener("click", async () => {
      const hours = prompt("静默多少小时？（默认 1，最大 720）", "1");
      if (hours === null) return;
      try { await api(`/api/alerts/${b.dataset.silence}/silence`, { method: "POST", body: { hours: Number(hours) } }); toast("已静默"); renderAlerts(); } catch (e) { toast(e.message, true); }
    }));
    $$("#alerts-body [data-resolve]").forEach((b) => b.addEventListener("click", async () => {
      const reason = prompt("手工关闭原因（必填）", "已确认业务恢复");
      if (reason === null) return;
      try { await api(`/api/alerts/${b.dataset.resolve}/resolve`, { method: "POST", body: { reason } }); toast("已关闭"); renderAlerts(); } catch (e) { toast(e.message, true); }
    }));
  }
  async function renderAlertRules() {
    const data = await api("/api/alert-rules");
    const rows = (data.items || []).map((r) => `<tr>
      <td class="small mono">${esc(r.id)}</td><td>${esc(r.name)}<div class="small muted">${esc(r.description || "")}</div></td>
      <td>${severityBadge(r.severity)}</td><td>${esc(r.type)}</td><td>${esc(r.service)}</td>
      <td class="small mono">${esc(JSON.stringify(r.condition))}</td>
      <td>${r.effective_value !== undefined && r.effective_value !== null ? esc(fmtVal(r.effective_value)) : "-"}</td>
      <td>${esc(r.for_sec)}s</td><td>${r.enabled ? badge("启用", "ok") : badge("停用", "unknown")}</td>
    </tr>`).join("");
    $("#alerts-body").innerHTML = `<div class="card table-wrap"><table>
      <thead><tr><th>规则 ID</th><th>名称</th><th>级别</th><th>类型</th><th>对象</th><th>条件</th><th>有效阈值</th><th>持续时间</th><th>状态</th></tr></thead>
      <tbody>${rows || `<tr><td colspan="9" class="empty">暂无告警规则</td></tr>`}</tbody></table></div>`;
  }
  async function showAlertDetail(id) {
    try {
      const a = await api(`/api/alerts/${id}`);
      let details = a.details_json;
      try { details = JSON.stringify(JSON.parse(a.details_json || "{}"), null, 2); } catch (_) {}
      openModal(`告警 #${a.id}`, `<div class="kv">
        <div>摘要</div><div>${esc(a.summary || "")}</div>
        <div>规则 / 服务</div><div>${esc(a.rule_id)} / ${esc(a.service_id)}</div>
        <div>级别 / 状态</div><div>${severityBadge(a.severity)} ${alertStatusBadge(a.status)}</div>
        <div>开始 / 结束</div><div>${fmtTime(a.started_at)} / ${a.ended_at ? fmtTime(a.ended_at) : "-"}</div>
        <div>确认</div><div>${a.ack_by ? esc(a.ack_by) + " @ " + fmtTime(a.ack_at) : "-"}</div>
        <div>静默到</div><div>${a.silenced_until ? fmtTime(a.silenced_until) : "-"}</div>
        <div>详情</div><div><pre class="mono" style="white-space:pre-wrap">${esc(details)}</pre></div>
      </div>`);
    } catch (e) { toast(e.message, true); }
  }

  /* ---------- 日志工作区与服务详情 ---------- */
  function serviceTabsHtml(id, tab) {
    const enc = encodeURIComponent(id);
    return `<div class="tabs service-tabs">
      <a class="${tab === "logs" ? "active" : ""}" href="#/services/${enc}">日志</a>
      <a class="${tab === "overview" ? "active" : ""}" href="#/services/${enc}?tab=overview">服务概览</a>
    </div>`;
  }
  function logRangeOptions() {
    return [[3600000, "最近 1 小时"], [6 * 3600000, "最近 6 小时"], [24 * 3600000, "最近 24 小时"], [7 * 86400000, "最近 7 天"]]
      .map(([v, t]) => `<option value="${v}" ${Number(state.logs.rangeMs) === v ? "selected" : ""}>${t}</option>`).join("");
  }
  function renderLogServiceList(services) {
    const box = $("#log-service-list");
    if (!box) return;
    const kw = (state.logs.serviceFilter || "").trim().toLowerCase();
    const items = services.filter((s) => s.has_logs).filter((s) => !kw || `${s.name} ${s.id} ${s.group || ""}`.toLowerCase().includes(kw));
    box.innerHTML = items.length ? items.map((s) => `<button type="button" class="log-service-item ${s.id === state.logs.service ? "active" : ""}" data-service="${esc(s.id)}">
      <span class="dot ${esc(s.status || "unknown")}"></span>
      <span class="log-service-name"><strong>${esc(s.name)}</strong><small class="mono">${esc(s.id)}</small></span>
    </button>`).join("") : `<div class="empty small">没有匹配的服务</div>`;
    $$(".log-service-item", box).forEach((b) => b.addEventListener("click", () => {
      if (state.logs.service === b.dataset.service) return;
      closeLogStream();
      state.logs.service = b.dataset.service;
      state.logs.live = false;
      try { history.replaceState(null, "", "#/logs?service=" + encodeURIComponent(state.logs.service)); } catch (_) {}
      renderLogWorkspace({ showSidebar: true });
    }));
  }
  async function renderLogs() {
    await renderLogWorkspace({ showSidebar: true });
  }
  async function renderLogWorkspace(opts) {
    opts = opts || {};
    const services = await ensureServices();
    const logServices = services.filter((s) => s.has_logs);
    if (opts.fixedService) state.logs.service = opts.fixedService;
    if (!state.logs.service || !services.some((s) => s.id === state.logs.service)) {
      state.logs.service = (logServices[0] || services[0] || {}).id || null;
    }
    if (!state.logs.rangeMs) state.logs.rangeMs = 7 * 86400000;
    const svc = services.find((s) => s.id === state.logs.service) || { id: state.logs.service || "", name: state.logs.service || "未选择服务", has_logs: false };
    const side = opts.showSidebar ? `<aside class="card log-side">
        <div class="section-head"><h3>服务</h3><span class="muted small">${logServices.length} 个日志源</span></div>
        <input id="log-service-filter" class="log-service-filter" placeholder="筛选服务名称 / ID" value="${esc(state.logs.serviceFilter)}">
        <div id="log-service-list" class="log-service-list"></div>
        <div class="log-side-note">静态站点访问日志统一查看 nginx</div>
      </aside>` : "";
    const enc = encodeURIComponent(svc.id);
    const overviewLink = opts.showSidebar
      ? `<a class="btn sm" href="#/services/${enc}?tab=overview">服务概览</a>`
      : `<a class="btn sm" href="#/resources?service=${enc}">资源趋势</a>`;
    $("#content").innerHTML = `${opts.prependHtml || ""}
      <div class="${opts.showSidebar ? "logs-layout" : "logs-single"}">
        ${side}
        <section class="card log-main">
          <div class="log-head">
            <div><h3>${esc(svc.name || svc.id)} <span class="muted small mono">${esc(svc.id || "")}</span></h3>
              <div class="muted small">${svc.has_logs ? `日志路径：${esc((svc.log_paths || []).join("、"))}` : "该服务没有独立日志文件"}</div></div>
            <div class="log-head-actions">${overviewLink}<a class="btn sm" href="#/overview">返回总览</a></div>
          </div>
          <div class="toolbar log-toolbar" id="log-toolbar">
            <label>时间范围<select id="log-range">${logRangeOptions()}</select></label>
            <label>级别<select id="log-level">
              ${["", "ERROR", "FATAL", "WARN", "INFO", "DEBUG", "UNKNOWN"].map((lv) => `<option value="${lv}" ${state.logs.level === lv ? "selected" : ""}>${lv || "全部"}</option>`).join("")}
            </select></label>
            <label>关键词<input id="log-q" placeholder="全文搜索（≥3 字走 FTS）" style="width:230px" value="${esc(state.logs.q || "")}"></label>
            <label class="check-label"><input id="log-live" type="checkbox" ${state.logs.live ? "checked" : ""}> 实时跟随</label>
            <button id="log-search" class="btn primary">查询</button>
            <button id="log-reset" class="btn ghost">重置</button>
            <span id="log-meta" class="muted small"></span>
          </div>
          <div id="log-static-note" class="notice hidden"></div>
          <div id="log-list" class="log-list"><div class="empty">加载中…</div></div>
          <div class="log-more"><button id="log-more" class="btn hidden">加载更多</button></div>
        </section>
      </div>`;
    if (opts.showSidebar) {
      renderLogServiceList(services);
      $("#log-service-filter").addEventListener("input", (e) => { state.logs.serviceFilter = e.target.value; renderLogServiceList(services); });
    }
    if (!svc.has_logs) {
      const tb = $("#log-toolbar");
      if (tb) tb.classList.add("hidden");
      const note = $("#log-static-note");
      note.classList.remove("hidden");
      note.innerHTML = `该服务是静态站点或没有独立日志文件，访问日志统一采集在 <strong>nginx</strong> 中。<a class="btn sm" href="#/logs?service=nginx">查看 nginx 日志</a>`;
      $("#log-list").innerHTML = `<div class="empty">暂无独立日志；请查看 nginx 服务日志</div>`;
      $("#log-meta").textContent = "无独立日志源";
      return;
    }
    const search = () => {
      state.logs.level = $("#log-level").value;
      state.logs.q = $("#log-q").value.trim();
      state.logs.rangeMs = Number($("#log-range").value);
      loadServiceLogs(svc.id, true).catch((e) => toast(e.message, true));
    };
    $("#log-search").addEventListener("click", search);
    $("#log-q").addEventListener("keydown", (e) => { if (e.key === "Enter") search(); });
    $("#log-level").addEventListener("change", search);
    $("#log-range").addEventListener("change", search);
    $("#log-reset").addEventListener("click", () => {
      state.logs = { service: svc.id, rangeMs: 7 * 86400000, level: "", q: "", live: false, serviceFilter: state.logs.serviceFilter };
      renderLogWorkspace(opts);
    });
    const live = $("#log-live");
    const syncLive = () => {
      state.logs.live = live.checked;
      if (live.checked) startLogStream(svc.id); else closeLogStream();
    };
    live.addEventListener("change", syncLive);
    $("#log-more").addEventListener("click", () => loadMoreLogs(svc.id).catch((e) => toast(e.message, true)));
    await loadServiceLogs(svc.id, true);
  }
  function appendLogRows(items) {
    const list = $("#log-list");
    if (!list) return;
    const html = items.map(logRowHtml).join("");
    const empty = $(".empty", list);
    if (empty) empty.remove();
    list.insertAdjacentHTML("beforeend", html);
    $$(".log-row", list).forEach((row) => {
      if (row.dataset.bound) return;
      row.dataset.bound = "1";
      row.addEventListener("click", () => { if (/^\d+$/.test(row.dataset.id)) showLogContext(row.dataset.id); });
    });
  }
  async function loadServiceLogs(serviceId, reset) {
    const list = $("#log-list");
    if (!list) return;
    if (reset) {
      closeLogStream();
      state.logs.cursor = null;
      list.innerHTML = `<div class="empty">加载中…</div>`;
    }
    const rangeMs = Number(state.logs.rangeMs || 7 * 86400000);
    const params = new URLSearchParams({ service: serviceId, limit: "200" });
    const now = Date.now();
    params.set("from", String(now - rangeMs));
    params.set("to", String(now));
    if (state.logs.level) params.set("level", state.logs.level);
    if (state.logs.q) params.set("q", state.logs.q);
    if (reset) {
      const data = await api("/api/logs?" + params.toString());
      const items = data.items || [];
      state.logs.cursor = data.next_cursor || null;
      state.logs.loaded = items.length;
      list.innerHTML = items.length ? items.map(logRowHtml).join("") : `<div class="empty">该时间范围内没有匹配日志，可切换到最近 7 天或放宽级别/关键词</div>`;
      $$(".log-row", list).forEach((row) => {
        if (/^\d+$/.test(row.dataset.id)) row.addEventListener("click", () => showLogContext(row.dataset.id));
      });
    }
    updateLogMeta();
    const more = $("#log-more");
    if (more) more.classList.toggle("hidden", !state.logs.cursor);
    if (state.logs.live) startLogStream(serviceId);
  }
  async function loadMoreLogs(serviceId) {
    if (!state.logs.cursor) return;
    const params = new URLSearchParams({ service: serviceId, limit: "200", cursor: state.logs.cursor });
    const now = Date.now();
    params.set("from", String(now - Number(state.logs.rangeMs || 7 * 86400000)));
    params.set("to", String(now));
    if (state.logs.level) params.set("level", state.logs.level);
    if (state.logs.q) params.set("q", state.logs.q);
    const data = await api("/api/logs?" + params.toString());
    const items = data.items || [];
    state.logs.cursor = data.next_cursor || null;
    state.logs.loaded = (state.logs.loaded || 0) + items.length;
    // API 返回按 ts 倒序，加载更多接在已有列表后面（更旧）
    appendLogRows(items);
    updateLogMeta();
    const more = $("#log-more");
    if (more) more.classList.toggle("hidden", !state.logs.cursor);
  }
  function updateLogMeta() {
    const meta = $("#log-meta");
    if (!meta) return;
    const rangeText = Number(state.logs.rangeMs) === 3600000 ? "最近 1 小时" : Number(state.logs.rangeMs) === 6 * 3600000 ? "最近 6 小时" : Number(state.logs.rangeMs) === 24 * 3600000 ? "最近 24 小时" : "最近 7 天";
    const parts = [`显示 ${state.logs.loaded || 0} 条`, rangeText];
    if (state.logs.level) parts.push(`级别 ${state.logs.level}`);
    if (state.logs.q) parts.push(`关键词“${state.logs.q}”`);
    if (state.logs.cursor) parts.push("可继续加载");
    meta.textContent = parts.join(" · ");
  }
  function logRowHtml(item) {
    return `<div class="log-row" data-id="${esc(item.id)}">
      <span class="mono muted">${esc(fmtTime(item.ts, true))}</span>
      <span class="lv-${esc(item.level)}">${esc(item.level || "UNKNOWN")}</span>
      <span class="msg">${esc(item.message || item.raw || "")}</span>
    </div>`;
  }
  function startLogStream(serviceId) {
    closeLogStream();
    const list = $("#log-list");
    if (!list) return;
    const qs = new URLSearchParams({ service: serviceId });
    if (state.logs.level) qs.set("level", state.logs.level);
    const es = new EventSource(BASE + "/api/logs/stream?" + qs.toString());
    state.logSource = es;
    es.addEventListener("log", (ev) => {
      try {
        const data = JSON.parse(ev.data);
        const entry = Object.assign({}, data.entry || {}, { id: "live-" + Date.now() + "-" + Math.random() });
        state.logs.loaded = (state.logs.loaded || 0) + 1;
        const empty = $(".empty", list);
        if (empty) empty.remove();
        list.insertAdjacentHTML("afterbegin", logRowHtml(entry));
        updateLogMeta();
      } catch (_) {}
    });
    es.onerror = () => {};
  }
  async function showLogContext(entryId) {
    try {
      const d = await api(`/api/logs/${entryId}/context?before=20&after=20`);
      const all = [...(d.before || []), d.entry, ...(d.after || [])];
      const html = all.map((x) => `<span class="${x.id === d.entry.id ? "hl" : ""}">${esc(fmtTime(x.ts))} ${esc(x.level)} ${esc(x.message)}</span>`).join("");
      openModal("日志上下文", `<div class="log-ctx">${html}</div>`);
    } catch (e) { toast(e.message, true); }
  }
  async function renderServiceDetail(id, tab) {
    if (tab !== "overview") {
      await renderLogWorkspace({ fixedService: id, showSidebar: false, prependHtml: serviceTabsHtml(id, "logs") });
      return;
    }
    const d = await api(`/api/services/${encodeURIComponent(id)}`);
    const svc = d.service, st = d.state || {};
    const healthRows = (d.health_checks || []).map((h) => `<tr><td class="small">${fmtTime(h.ts, true)}</td><td>${h.ok ? badge("正常", "ok") : badge("失败", "bad")}</td><td>${esc(h.status_code || "-")}</td><td>${h.latency_ms !== null && h.latency_ms !== undefined ? fmtVal(h.latency_ms, 0) + " ms" : "-"}</td><td class="small">${esc(h.error || "")}</td></tr>`).join("");
    const deployRows = (d.deployments || []).map((x) => `<tr><td class="small">${fmtTime(x.received_at, true)}</td><td>${esc(x.version || "-")}</td><td>${esc(x.status || "-")}</td><td>${esc(x.action || "-")}</td><td>${esc(x.operator || "-")}</td></tr>`).join("");
    const alertRows = (d.alerts || []).map((a) => `<tr><td class="small">${fmtTime(a.started_at, true)}</td><td>${severityBadge(a.severity)}</td><td>${esc(a.summary || a.rule_id)}</td><td>${alertStatusBadge(a.status)}</td></tr>`).join("");
    $("#content").innerHTML = `${serviceTabsHtml(id, "overview")}
      <div class="page-section">
        <div class="card">
          <div class="section-head"><h3>${esc(svc.name)} ${statusBadge(st.status || "unknown")}</h3>
            <div><a class="btn sm" href="#/services/${encodeURIComponent(svc.id)}">查看日志</a> <a class="btn sm" href="#/resources?service=${encodeURIComponent(svc.id)}">查看资源趋势</a></div></div>
          <div class="kv">
            <div>服务 ID</div><div class="mono">${esc(svc.id)}</div>
            <div>分组 / 负责人</div><div>${esc(svc.group || "-")} / ${esc(svc.owner || "-")}</div>
            <div>systemd 单元</div><div class="mono">${esc(svc.systemd_unit || "-")}</div>
            <div>日志路径</div><div class="mono">${esc((svc.log_paths || []).join(", ") || "-")}</div>
            <div>最近正常</div><div>${st.last_ok_at ? fmtTime(st.last_ok_at) : "-"}（${st.last_ok_at ? fmtAgo(st.last_ok_at) : "-"}）</div>
            <div>最近错误</div><div>${esc(st.last_error || "-")}</div>
          </div>
        </div>
      </div>
      <div class="grid c2 page-section">
        <div class="card"><div class="section-head"><h3>近期健康检查</h3></div><div class="table-wrap"><table><thead><tr><th>时间</th><th>结果</th><th>状态码</th><th>耗时</th><th>错误</th></tr></thead><tbody>${healthRows || `<tr><td colspan="5" class="empty">暂无</td></tr>`}</tbody></table></div></div>
        <div class="card"><div class="section-head"><h3>近期发布</h3></div><div class="table-wrap"><table><thead><tr><th>时间</th><th>版本</th><th>状态</th><th>动作</th><th>操作人</th></tr></thead><tbody>${deployRows || `<tr><td colspan="5" class="empty">暂无</td></tr>`}</tbody></table></div></div>
      </div>
      <div class="page-section card"><div class="section-head"><h3>近期告警</h3></div><div class="table-wrap"><table><thead><tr><th>开始</th><th>级别</th><th>摘要</th><th>状态</th></tr></thead><tbody>${alertRows || `<tr><td colspan="4" class="empty">暂无</td></tr>`}</tbody></table></div></div>`;
  }

  /* ---------- 平台自检 ---------- */
  async function renderSelf() {
    const d = await api("/api/self/health");
    const checks = Object.entries(d.checks || {}).map(([k, v]) => `<div class="card kpi"><h4>${esc(k === "alert_engine" ? "告警引擎" : k === "collector" ? "日志采集" : k === "db" ? "数据库" : k)}</h4><div class="value" style="font-size:20px">${v === "ok" ? badge("正常", "ok") : badge(v, "bad")}</div></div>`).join("");
    const metrics = d.metrics || {};
    const truncs = (d.recent_truncations || []).map((t) => `<tr><td class="small">${fmtTime(t.ts, true)}</td><td>${esc(t.service_id)}</td><td class="mono small">${esc(t.file_path)}</td><td>${esc(t.old_offset)} → ${esc(t.new_size)}</td><td>${esc(t.estimated_lost_bytes)} B</td></tr>`).join("");
    $("#content").innerHTML = `
      <div class="grid c4 page-section">${checks}</div>
      <div class="grid c4 page-section">
        <div class="card kpi"><h4>平台进程内存</h4><div class="value">${fmtVal(metrics.log_process_rss_mb)}<span class="small"> MB</span></div><div class="sub">CPU ${fmtVal(metrics.log_process_cpu_percent)}%</div></div>
        <div class="card kpi"><h4>数据库体积</h4><div class="value">${fmtVal(metrics.log_db_size_mb)}<span class="small"> MB</span></div><div class="sub">写入延迟 ${fmtVal(metrics.log_db_write_latency_ms)} ms</div></div>
        <div class="card kpi"><h4>采集延迟</h4><div class="value">${fmtVal(metrics.log_ingest_lag_ms, 0)}<span class="small"> ms</span></div><div class="sub">日志行数 ${fmtVal(metrics.log_rows, 0)}</div></div>
        <div class="card kpi"><h4>通知失败（5 分钟）</h4><div class="value" style="color:${metrics.log_notify_failures > 0 ? "var(--bad)" : "var(--ok)"}">${fmtVal(metrics.log_notify_failures, 0)}</div><div class="sub">告警评估耗时 ${fmtVal(metrics.log_alert_eval_ms)} ms</div></div>
      </div>
      <div class="notice page-section">数值说明：日志行数与数据库体积包含首次接入时的历史日志回填，以及 SQLite FTS5 全文索引占用；平台进程内存包含 Python 运行时与 SQLite 页缓存，属于常驻开销。历史日志会按保留策略滚动清理，当前为 7 天。</div>
      <div class="page-section card">
        <div class="section-head"><h3>平台自身资源趋势（最近 1 小时）</h3></div>
        <div id="self-charts" class="grid c2"><div class="empty">加载中…</div></div>
      </div>
      <div class="grid c2 page-section">
        <div class="card"><div class="section-head"><h3>运行状态</h3></div>
          <div class="kv">
            <div>版本</div><div>${esc(d.version)}</div><div>运行时长</div><div>${esc(d.uptime_sec)} 秒</div>
            <div>最近采集扫描</div><div>${d.last_scan_at ? fmtTime(d.last_scan_at) + "（" + fmtAgo(d.last_scan_at) + "）" : "-"}</div>
            <div>最近扫描错误</div><div>${esc(d.last_scan_error || "-")}</div>
            <div>最近告警评估</div><div>${d.last_eval_at ? fmtTime(d.last_eval_at) : "-"}</div>
            <div>最近清理</div><div>${d.cleanup && d.cleanup.last_run_at ? fmtTime(d.cleanup.last_run_at) + "，释放 " + fmtVal(d.cleanup.last_freed_mb) + " MB" : "-"}</div>
          </div>
        </div>
        <div class="card"><div class="section-head"><h3>最近日志截断（copytruncate）</h3></div>
          <div class="table-wrap"><table><thead><tr><th>时间</th><th>服务</th><th>文件</th><th>偏移变化</th><th>估算损失</th></tr></thead>
          <tbody>${truncs || `<tr><td colspan="5" class="empty">未检测到截断</td></tr>`}</tbody></table></div>
        </div>
      </div>`;
    try {
      const to = Date.now(), from = to - 3600000;
      const qs = new URLSearchParams({ service: "_log", metric: "log_process_cpu_percent,log_process_rss_mb,log_db_size_mb,log_ingest_lag_ms", from: String(from), to: String(to), step: "auto" });
      const data = await api("/api/metrics/query?" + qs.toString());
      const box = $("#self-charts"); if (!box) return;
      box.innerHTML = (data.series || []).map((s) => {
        const ths = (data.thresholds || []).filter((t) => t.metric === s.metric);
        return chartCard(METRIC_LABELS[s.metric] || s.metric, s.points || [], ths, s.unit || "", s.metric.includes("cpu") ? "#2c6eaa" : s.metric.includes("mem") || s.metric.includes("rss") ? "#7b5ea7" : s.metric.includes("disk") || s.metric.includes("db") ? "#d88a1f" : "#1f7a8c");
      }).join("");
    } catch (e) { const box = $("#self-charts"); if (box) box.innerHTML = `<div class="empty">${esc(e.message)}</div>`; }
  }

  /* ---------- 设置与用户 ---------- */
  async function renderSettings() {
    const status = await api("/api/config/status");
    const isAdmin = state.user.role === "admin";
    let settingsHtml = `<div class="card page-section"><div class="section-head"><h3>配置状态</h3>${isAdmin ? `<button id="cfg-reload" class="btn primary">重新加载配置</button>` : ""}</div>
      <div class="kv"><div>配置目录</div><div class="mono">${esc(status.config_dir || status.dir || "-")}</div>
      <div>加载状态</div><div>${status.last_error ? badge("加载失败", "bad") + " " + esc(status.last_error) : badge("已加载", "ok")}</div>
      <div>最近成功时间</div><div>${status.last_loaded_at ? fmtTime(status.last_loaded_at) : "-"}</div>
      <div>服务 / 规则 / 通知渠道</div><div>${status.services !== undefined ? status.services : "-"} / ${status.rules !== undefined ? status.rules : "-"} / ${status.notifications !== undefined ? status.notifications : "-"}</div></div></div>`;
    if (!isAdmin) {
      $("#content").innerHTML = settingsHtml + `<div class="card"><h4>权限提示</h4><p class="muted">仅 admin 角色可以管理用户、重新加载配置和查看审计日志。</p></div>`;
      return;
    }
    const [users, audit] = await Promise.all([api("/api/users"), api("/api/audit?limit=100")]);
    const userRows = (users.items || []).map((u) => `<tr>
      <td>${esc(u.username)}</td><td>${badge(u.role, u.role === "admin" ? "bad" : u.role === "operator" ? "warn" : "info")}</td>
      <td>${u.disabled ? badge("已禁用", "unknown") : badge("启用", "ok")}</td>
      <td class="small">${fmtTime(u.created_at, true)}</td>
      <td class="nowrap"><button class="btn sm" data-reset="${u.id}">重置密码</button> <button class="btn sm" data-toggle="${u.id}" data-disabled="${u.disabled ? "1" : "0"}">${u.disabled ? "启用" : "禁用"}</button></td>
    </tr>`).join("");
    const auditRows = (audit.items || []).map((a) => `<tr><td class="small nowrap">${fmtTime(a.ts, true)}</td><td>${esc(a.username || "-")}</td><td>${esc(a.action)}</td><td>${esc(a.target || "-")}</td><td>${esc(a.result)}</td><td class="small muted">${esc(a.ip || "")}</td></tr>`).join("");
    $("#content").innerHTML = settingsHtml + `
      <div class="card page-section">
        <div class="section-head"><h3>用户管理</h3></div>
        <form id="user-create-form" class="toolbar">
          <label>用户名<input id="new-username" required style="width:140px"></label>
          <label>初始密码<input id="new-password" type="text" required placeholder="至少 12 位，三类字符" style="width:220px"></label>
          <label>角色<select id="new-role"><option value="viewer">viewer</option><option value="operator">operator</option><option value="admin">admin</option></select></label>
          <button class="btn primary" type="submit">新增用户</button>
        </form>
        <div class="table-wrap"><table><thead><tr><th>用户名</th><th>角色</th><th>状态</th><th>创建时间</th><th>操作</th></tr></thead><tbody>${userRows}</tbody></table></div>
      </div>
      <div class="card page-section"><div class="section-head"><h3>最近审计日志</h3></div>
        <div class="table-wrap"><table><thead><tr><th>时间</th><th>用户</th><th>动作</th><th>对象</th><th>结果</th><th>来源 IP</th></tr></thead><tbody>${auditRows || `<tr><td colspan="6" class="empty">暂无审计记录</td></tr>`}</tbody></table></div></div>`;
    const reloadBtn = $("#cfg-reload");
    if (reloadBtn) reloadBtn.addEventListener("click", async () => {
      try { const r = await api("/api/config/reload", { method: "POST" }); toast(`配置已重载：${r.services} 个服务，${r.rules} 条规则`); renderSettings(); } catch (e) { toast(e.message, true); }
    });
    $("#user-create-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        await api("/api/users", { method: "POST", body: { username: $("#new-username").value.trim(), password: $("#new-password").value, role: $("#new-role").value } });
        toast("用户已创建"); state.servicesCache = null; renderSettings();
      } catch (err) { toast(err.message, true); }
    });
    $$("[data-reset]").forEach((b) => b.addEventListener("click", async () => {
      if (!confirm("重置该用户密码？该用户所有会话会立即失效。")) return;
      try { const r = await api(`/api/users/${b.dataset.reset}/reset-password`, { method: "POST" }); openModal("密码已重置", `<p>用户：<strong>${esc(r.username)}</strong></p><p>临时密码：<code class="mono">${esc(r.initial_password)}</code></p><p class="muted">请通过安全渠道交给用户，并要求首次登录后修改。</p>`); } catch (e) { toast(e.message, true); }
    }));
    $$("[data-toggle]").forEach((b) => b.addEventListener("click", async () => {
      const disabled = b.dataset.disabled === "1";
      try { await api(`/api/users/${b.dataset.toggle}`, { method: "PATCH", body: { disabled: !disabled } }); toast(disabled ? "已启用" : "已禁用"); renderSettings(); } catch (e) { toast(e.message, true); }
    }));
  }

  function openModal(title, html) {
    $("#modal-title").textContent = title;
    $("#modal-body").innerHTML = html;
    $("#modal").classList.remove("hidden");
  }
  function closeModal() { $("#modal").classList.add("hidden"); $("#modal-body").innerHTML = ""; }

  // 路由变化时由 route() 维护 state.route，便于定时器判断
  boot();
})();