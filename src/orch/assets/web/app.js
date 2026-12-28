"use strict";

// Shared DOM, formatting and read-only HTTP helpers.
const app = document.getElementById("app");
const notice = document.getElementById("notice");
const projectSelect = document.getElementById("project");
const stateNames = {
  draft: "草稿", queued: "排队", changes_requested: "要求修改", preparing: "准备中",
  coding: "编码中", checking: "检查中", building: "编译中", testing: "测试中", fixing: "修复中",
  auto_review: "自动审查", awaiting_review: "待审查", review_passed: "审查通过",
  awaiting_human: "等待人工", approved: "approved · not merged", merged: "已合并",
  failed: "失败", abandoned: "已放弃", planned: "计划中"
};
const alertNames = {failed: "失败", audit: "审计违规", budget: "超预算", stalled: "停滞", needs_human: "需人工介入"};
const runningStates = new Set(["preparing", "coding", "checking", "building", "testing", "fixing", "auto_review"]);
const columns = [
  ["排队", ["queued", "changes_requested", "draft"]],
  ["进行中", [...runningStates]], ["待审查", ["awaiting_review"]],
  ["待合并", ["review_passed", "awaiting_human"]], [stateNames.approved, ["approved"]], ["已合并", ["merged"]],
  ["失败 / 放弃", ["failed", "abandoned"]]
];
const enc = encodeURIComponent;
const pad = value => String(value).padStart(2, "0");
const stateName = value => stateNames[value] || value || "—";
const plain = value => value == null ? "—" : typeof value === "object" ? JSON.stringify(value) : String(value);
function el(tag, className = "", text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = plain(text);
  return node;
}
function link(text, href, className = "") {
  const node = el("a", className, text);
  node.href = href;
  return node;
}
function button(text, action, className = "") {
  const node = el("button", className, text);
  node.type = "button";
  node.addEventListener("click", action);
  return node;
}
function panel(title, parent = app) {
  const node = el("section", "panel");
  node.append(el("h2", "", title));
  const body = el("div");
  node.append(body);
  parent.append(node);
  return body;
}
function empty(parent, text = "暂无数据") { parent.append(el("p", "empty", text)); }
function timestamp(value) {
  if (value == null) return NaN;
  return new Date(value).getTime();
}
function localTime(value) {
  const date = new Date(value);
  if (value == null || !Number.isFinite(date.getTime())) return "—";
  return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}
function duration(seconds) {
  if (seconds == null || !Number.isFinite(Number(seconds))) return "—";
  const s = Math.max(0, Math.floor(seconds));
  if (s >= 3600) return `${Math.floor(s / 3600)}h${pad(Math.floor(s % 3600 / 60))}m`;
  return `${Math.floor(s / 60)}m${pad(s % 60)}s`;
}
function tokens(value) { return `${(Number(value || 0) / 1000).toFixed(1)}k`; }
function number(value) { return value == null ? "—" : Number(value).toFixed(1); }
function showError(error) { notice.textContent = `加载失败：${error.message}`; notice.hidden = false; }
async function get(path, asText = false, signal) {
  const response = await fetch(path, {signal, cache: "no-store"});
  if (!response.ok) {
    const error = new Error(`请求失败（${response.status}）`);
    error.status = response.status;
    throw error;
  }
  return asText ? response.text() : response.json();
}
function table(headers, rows) {
  const wrap = el("div", "scroll");
  const node = el("table");
  const head = el("thead");
  const tr = el("tr");
  headers.forEach(name => tr.append(el("th", "", name)));
  head.append(tr);
  const body = el("tbody");
  rows.forEach(cells => {
    const row = el("tr");
    cells.forEach(value => {
      const cell = el("td");
      if (value instanceof Node) cell.append(value);
      else cell.textContent = plain(value);
      row.append(cell);
    });
    body.append(row);
  });
  node.append(head, body);
  wrap.append(node);
  return wrap;
}

// SVG is constructed with DOM APIs. The namespace is an identifier, never a fetch.
const svgNS = "http:" + "//www.w3.org/2000/svg";
function svg(tag, attrs = {}, text) {
  const node = document.createElementNS(svgNS, tag);
  Object.entries(attrs).forEach(([key, value]) => node.setAttribute(key, String(value)));
  if (text !== undefined) node.textContent = plain(text);
  return node;
}
function tooltip(node, text) { node.append(svg("title", {}, text)); return node; }
function color(state) {
  if (state === "merged") return "var(--green)";
  if (state === "failed" || state === "abandoned") return "var(--red)";
  if (runningStates.has(state)) return "var(--blue)";
  if (["queued", "changes_requested", "awaiting_review", "awaiting_human", "review_passed"].includes(state)) return "var(--amber)";
  return "var(--grey)";
}
function legend(parent, entries) {
  const node = el("div", "legend");
  entries.forEach(([name, fill, outline]) => {
    const item = el("span", "legend-item");
    const swatch = el("span", "swatch");
    swatch.style.background = outline ? "transparent" : fill;
    swatch.style.border = `1px solid ${fill}`;
    item.append(swatch, document.createTextNode(name));
    node.append(item);
  });
  parent.append(node);
}

// Navigation and global project / alert state.
let projects = [];
let project = "";
try { project = localStorage.getItem("orch.project") || ""; } catch (_) { /* Storage may be disabled. */ }
let tasks = [];
let tasksLoaded = false;
let taskListRequest = null;
let current = null;
let refreshTimer = null;
function route() {
  const [path, query = ""] = location.hash.slice(1).split("?");
  const parts = (path || "/board").split("/").filter(Boolean);
  try {
    return {view: parts[0] || "board", id: decodeURIComponent(parts[1] || ""),
      alert: new URLSearchParams(query).get("alert") || ""};
  } catch (_) { return {view: "board", id: "", alert: ""}; }
}
function filteredTasks() { return tasks.filter(task => !project || task.project === project); }
function hasAlert(task, kind) { return (task.alerts || []).some(value => value.split(":")[0] === kind); }
function renderAlerts() {
  const container = document.getElementById("alerts");
  const active = route();
  container.replaceChildren();
  Object.entries(alertNames).forEach(([kind, name]) => {
    const count = filteredTasks().filter(task => hasAlert(task, kind)).length;
    const selected = active.view === "board" && active.alert === kind;
    const chip = button(`${name} ${count}`, () => {
      location.hash = selected ? "#/board" : `#/board?alert=${kind}`;
    }, `chip${selected ? " active" : ""}`);
    chip.setAttribute("aria-pressed", String(selected));
    container.append(chip);
  });
}
function saveProject(value) {
  project = value;
  projectSelect.value = value;
  try { localStorage.setItem("orch.project", value); } catch (_) { /* Optional persistence. */ }
  renderAlerts();
}
projectSelect.addEventListener("change", () => {
  saveProject(projectSelect.value);
  if (current?.view === "gantt") location.hash = project ? `#/gantt/${enc(project)}` : "#/gantt";
  else navigate();
});
async function refreshTasks() {
  if (taskListRequest) return taskListRequest;
  taskListRequest = (async () => {
    tasks = await get("/api/tasks");
    tasksLoaded = true;
    renderAlerts();
    if (current?.view === "board") renderBoard(current);
  })();
  try { await taskListRequest; } finally { taskListRequest = null; }
}
function scheduleRefresh() {
  clearTimeout(refreshTimer);
  refreshTimer = setTimeout(() => {
    refreshTasks().catch(showError);
    refreshView();
  }, 300);
}
function navigate() {
  if (current) {
    current.controller.abort();
    clearInterval(current.interval);
    current.observer?.disconnect();
  }
  notice.hidden = true;
  const next = route();
  if (!["board", "task", "agents", "gantt"].includes(next.view)) {
    location.hash = "#/board";
    return;
  }
  current = {...next, controller: new AbortController(), busy: false, again: false};
  app.replaceChildren();
  document.querySelectorAll("nav a").forEach(node => {
    if (node.dataset.view === next.view) node.setAttribute("aria-current", "page");
    else node.removeAttribute("aria-current");
  });
  renderAlerts();
  if (next.view === "board") {
    renderBoard(current);
    refreshTasks().catch(showError);
  } else if (next.view === "task") {
    mountTask(current);
    refreshView();
  } else if (next.view === "agents") {
    app.append(el("h1", "", "Agent 池"));
    current.body = el("div");
    app.append(current.body);
    empty(current.body, "正在加载…");
    refreshView();
    current.interval = setInterval(refreshView, 3000);
  } else {
    mountGantt(current);
    refreshView();
  }
}
async function refreshView() {
  const ctx = current;
  if (!ctx || ctx.view === "board") return;
  if (ctx.busy) { ctx.again = true; return; }
  ctx.busy = true;
  try {
    if (ctx.view === "task") await refreshTask(ctx);
    else if (ctx.view === "agents") await refreshAgents(ctx);
    else if (ctx.id) await refreshGantt(ctx);
    if (ctx === current) notice.hidden = true;
  } catch (error) {
    if (ctx === current && error.name !== "AbortError") showError(error);
  } finally {
    ctx.busy = false;
    if (ctx === current && ctx.again) { ctx.again = false; refreshView(); }
  }
}

// Board: all columns remain visible when a filter has no results.
function renderBoard(ctx) {
  const scroll = app.querySelector(".board")?.scrollLeft || 0;
  app.replaceChildren(el("h1", "", "任务看板"));
  if (ctx.alert && alertNames[ctx.alert]) {
    app.append(link(`当前筛选：${alertNames[ctx.alert]} · 清除`, "#/board"));
  }
  const board = el("div", "board");
  board.setAttribute("aria-label", "任务状态列");
  const selected = filteredTasks().filter(task => !ctx.alert || hasAlert(task, ctx.alert));
  columns.forEach(([name, states]) => {
    const column = el("section", "column");
    const items = selected.filter(task => states.includes(task.state));
    const heading = el("h2", "", name);
    heading.append(el("span", "count", items.length));
    column.append(heading);
    items.forEach(task => {
      const card = link("", `#/task/${enc(task.id)}`, "card");
      const head = el("div", "card-head");
      const status = task.state === "failed" || hasAlert(task, "stalled") ? "red" :
        task.waiting || task.state.startsWith("awaiting_") ? "amber" :
          task.driver_alive && runningStates.has(task.state) ? "green" : "grey";
      const dot = el("span", `dot ${status}`);
      dot.title = stateName(task.state);
      head.append(dot, document.createTextNode(task.id));
      const title = el("div", "card-title", task.title);
      title.title = task.title || "";
      const meta = el("div", "card-meta", `${task.project} · ${task.profile || "—"}`);
      const stats = el("div", "card-meta", `第 ${task.round || 0} 轮 · 审查 ${task.review_rounds || 0} 轮 · ${tokens(task.tokens_billable)}`);
      const age = el("div", "card-meta", `更新于 ${duration((Date.now() - timestamp(task.updated)) / 1000)} 前`);
      age.title = localTime(task.updated);
      const badges = el("div", "badges");
      if (task.waiting) badges.append(el("span", "badge", "等待调度"));
      (task.alerts || []).forEach(value => {
        const badge = el("span", "badge alert", alertNames[value.split(":")[0]] || value);
        badge.title = value;
        badges.append(badge);
      });
      card.append(head, title, meta, stats, age, badges);
      column.append(card);
    });
    if (!items.length) empty(column, tasksLoaded ? "暂无任务" : "正在加载…");
    board.append(column);
  });
  app.append(board);
  board.scrollLeft = scroll;
}

// Task detail: stable panels preserve expanded files, diff and log position.
function mountTask(ctx) {
  app.append(link("← 返回看板", "#/board"));
  ctx.heading = el("h1", "", `任务 ${ctx.id}`);
  app.append(ctx.heading);
  ctx.metaBody = panel("任务信息");
  ctx.timelineBody = panel("时间线");
  ctx.errorsBody = panel("最近检查错误");
  ctx.diffBody = panel("Diff");
  ctx.diffButton = button("加载 diff", () => loadDiff(ctx));
  ctx.diffOutput = el("div");
  ctx.diffBody.append(ctx.diffButton, ctx.diffOutput);
  const logBody = panel("实时事件");
  ctx.log = el("ol", "event-log");
  ctx.log.setAttribute("aria-label", "实时事件，最新事件在底部");
  ctx.log.tabIndex = 0;
  logBody.append(ctx.log);
  const grid = el("div", "detail-grid");
  app.append(grid);
  ctx.roundsBody = panel("各轮结果", grid);
  ctx.reviewsBody = panel("审查记录", grid);
  ctx.fileBody = panel("文件内容");
  empty(ctx.fileBody, "选择结果或审查记录以查看内容");
  ctx.auditBody = panel("审计");
  const reportBody = panel("报告");
  const details = el("details");
  details.append(el("summary", "", "展开报告"));
  ctx.report = el("pre", "", "暂无报告");
  details.append(ctx.report);
  reportBody.append(details);
  ctx.events = [];
  ctx.cursor = 0;
  ctx.eventsReady = false;
  ctx.pending = [];
  ctx.syncing = false;
  ctx.needSync = true;
  ctx.observer = new ResizeObserver(() => {
    if (ctx === current) renderTimeline(ctx);
  });
  ctx.observer.observe(ctx.timelineBody);
}
async function refreshTask(ctx) {
  const data = await get(`/api/tasks/${enc(ctx.id)}`, false, ctx.controller.signal);
  if (ctx !== current) return;
  ctx.heading.textContent = `${ctx.id} · ${data.meta.title || ""}`;
  const m = data.meta;
  const list = el("dl", "metadata");
  [["状态", stateName(m.state)], ["项目", m.project], ["档案", m.profile],
    ["轮次", `${m.round || 0}（审查 ${m.review_rounds || 0}）`], ["计费 tokens", tokens(m.tokens_billable)],
    ["更新时间", localTime(m.updated)], ["分支", m.branch], ["工作树", m.worktree]].forEach(([name, value]) => {
    const item = el("div");
    item.append(el("dt", "", name), el("dd", "", value));
    list.append(item);
  });
  ctx.metaBody.replaceChildren(list);
  renderFiles(ctx, ctx.roundsBody, "rounds", data.rounds || []);
  renderFiles(ctx, ctx.reviewsBody, "reviews", data.reviews || []);
  ctx.report.textContent = data.report || "暂无报告";
  if (ctx.needSync || !ctx.eventsReady) {
    ctx.needSync = false;
    try { await syncEvents(ctx); } catch (error) { ctx.needSync = true; throw error; }
  }
  if (ctx === current) renderEventPanels(ctx);
}
async function syncEvents(ctx) {
  ctx.syncing = true;
  let synced = false;
  try {
    const data = await get(`/api/tasks/${enc(ctx.id)}/events?after=${ctx.cursor}`, false, ctx.controller.signal);
    if (ctx !== current) return;
    ctx.events = ctx.events.concat(data.events);
    appendLog(ctx, data.events);
    ctx.cursor = data.next;
    ctx.eventsReady = true;
    synced = true;
  } finally {
    ctx.syncing = false;
    if (ctx === current && synced && !ctx.needSync) {
      const pending = ctx.pending.sort((a, b) => a.line - b.line);
      ctx.pending = [];
      pending.forEach(packet => acceptEvent(ctx, packet));
    }
  }
}
function acceptEvent(ctx, packet) {
  if (!ctx.eventsReady || ctx.syncing || ctx.needSync) { ctx.pending.push(packet); return; }
  if (packet.line <= ctx.cursor) return;
  ctx.cursor = packet.line;
  ctx.events.push(packet.event);
  appendLog(ctx, [packet.event]);
}
function summary(event) {
  switch (event.type) {
    case "state": return `${stateName(event.from)} → ${stateName(event.to)}${event.reason ? ` · ${event.reason}` : ""}`;
    case "agent_event": return `${event.kind || ""} ${event.cmd || event.text || event.message || ""}`;
    case "agent_turn": return `${event.profile || ""} ${event.model || "default"} / ${event.effort || "default"} · ${duration(event.duration_s)} · 输入 ${tokens(event.tokens_in)} / 输出 ${tokens(event.tokens_out)}`;
    case "check": {
      const count = event.error_count ?? event.issues?.length ?? 0;
      const result = checkFailed(event) ? "失败" : event.flaky ? "passed (flaky)" : "通过";
      return `${event.name || "检查"} · ${result} · ${duration(event.duration_s)}` + (count > 0 ? ` · ${count} 个错误` : "");
    }
    case "review": return `${event.by || ""} · ${event.verdict || ""} · 意见 ${plain(event.comments)}`;
    case "audit": return `变更 ${(event.changed || []).length} 个文件 · HEAD ${event.head_moved ? "已移动" : "未移动"} · 违规 ${(event.violations || []).length} 项`;
    default: return plain(event.message || event.reason || event.error || event.text || event);
  }
}
function checkFailed(event) {
  if (event.ok != null) return !event.ok;
  return event.passed === false || Number(event.failed) > 0 || (event.exit != null && event.exit !== 0);
}
function appendLog(ctx, events) {
  const log = ctx.log;
  const atBottom = log.scrollHeight - log.clientHeight - log.scrollTop < 32;
  const fragment = document.createDocumentFragment();
  events.slice(-2000).forEach(event => {
    const text = `${localTime(event.ts)} · 第 ${event.round ?? "—"} 轮 · ${event.type} · ${summary(event).replace(/\s+/g, " ")}`;
    fragment.append(el("li", "", text));
  });
  log.append(fragment);
  let removed = 0;
  while (log.children.length > 2000) {
    removed += log.firstElementChild.getBoundingClientRect().height;
    log.firstElementChild.remove();
  }
  if (atBottom) log.scrollTop = log.scrollHeight;
  else log.scrollTop = Math.max(0, log.scrollTop - removed);
}
function renderEventPanels(ctx) {
  renderTimeline(ctx);
  const checks = ctx.events.filter(event => event.type === "check");
  const latestRound = checks.at(-1)?.round;
  const issues = checks.filter(event => event.round === latestRound).flatMap(event => event.issues ?? []);
  ctx.errorsBody.replaceChildren();
  if (issues.length) ctx.errorsBody.append(table(["文件", "行", "代码", "信息"],
    issues.map(error => [error.file, error.line, error.code, error.msg])));
  else empty(ctx.errorsBody, checks.length ? "最近一轮检查没有错误" : "暂无检查记录");
  const audit = [...ctx.events].reverse().find(event => event.type === "audit");
  ctx.auditBody.replaceChildren();
  if (!audit) empty(ctx.auditBody, "暂无审计记录");
  else {
    ctx.auditBody.append(el("p", "", `变更文件：${(audit.changed || []).length} · HEAD 移动：${audit.head_moved ? "是" : "否"}`));
    const list = el("ul");
    (audit.violations || []).forEach(value => list.append(el("li", "", value)));
    if (list.children.length) ctx.auditBody.append(list);
    else empty(ctx.auditBody, "无违规");
  }
}
function renderFiles(ctx, parent, category, names) {
  parent.replaceChildren();
  if (!names.length) { empty(parent, "暂无文件"); return; }
  const list = el("ul", "file-list");
  names.forEach(name => {
    const item = el("li");
    item.append(button(name, async () => {
      const request = (ctx.fileRequest || 0) + 1;
      ctx.fileRequest = request;
      ctx.fileBody.replaceChildren(el("p", "muted", "正在加载…"));
      try {
        const text = await get(`/api/tasks/${enc(ctx.id)}/files/${enc(category)}/${enc(name)}`, true, ctx.controller.signal);
        if (ctx !== current || ctx.fileRequest !== request) return;
        ctx.fileBody.replaceChildren(el("h3", "", name), el("pre", "", text));
      } catch (error) {
        if (ctx === current && ctx.fileRequest === request && error.name !== "AbortError") {
          ctx.fileBody.replaceChildren(el("p", "", `读取失败：${error.message}`));
        }
      }
    }));
    list.append(item);
  });
  parent.append(list);
}
async function loadDiff(ctx) {
  ctx.diffButton.disabled = true;
  ctx.diffOutput.replaceChildren(el("p", "muted", "正在加载摘要…"));
  try {
    const stat = await get(`/api/tasks/${enc(ctx.id)}/diff?stat=1`, true, ctx.controller.signal);
    if (ctx !== current) return;
    ctx.diffOutput.replaceChildren(el("pre", "", stat || "无差异"));
    const diff = await get(`/api/tasks/${enc(ctx.id)}/diff`, true, ctx.controller.signal);
    if (ctx !== current) return;
    const pre = el("pre", "diff");
    diff.split("\n").forEach(line => {
      const kind = /^(diff |index |--- |\+\+\+ )/.test(line) ? "file" : line.startsWith("@@") ? "hunk" :
        line.startsWith("+") ? "add" : line.startsWith("-") ? "del" : "";
      pre.append(el("span", kind ? `diff-${kind}` : "", line));
    });
    ctx.diffOutput.append(pre);
  } catch (error) {
    if (ctx === current && error.name !== "AbortError") {
      ctx.diffOutput.append(el("p", "", error.status === 404 ? "无 worktree" : `加载失败：${error.message}`));
    }
  } finally { ctx.diffButton.disabled = false; }
}

// Timeline: five lanes share a local-time axis and native SVG tooltips.
function renderTimeline(ctx) {
  const events = ctx.events.filter(event => Number.isFinite(timestamp(event.ts))).slice()
    .sort((a, b) => timestamp(a.ts) - timestamp(b.ts));
  ctx.timelineBody.replaceChildren();
  if (!events.length) { empty(ctx.timelineBody, "暂无事件"); return; }
  const width = Math.max(240, ctx.timelineBody.clientWidth);
  const left = 42, right = width - 12, top = 52, step = 32;
  const lanes = ["状态", "Worker", "检查", "审查", "异常"];
  const bottom = top + lanes.length * step;
  const start = timestamp(events[0].ts);
  const end = Math.max(start + 60000, timestamp(events[events.length - 1].ts));
  const x = time => left + (Math.max(start, Math.min(end, time)) - start) / (end - start) * (right - left);
  const chart = svg("svg", {class: "timeline", viewBox: `0 0 ${width} ${bottom + 36}`, role: "img", "aria-label": "任务事件时间线"});
  const ticks = Math.max(1, Math.floor((right - left) / 110));
  for (let i = 0; i <= ticks; i++) {
    const time = start + (end - start) * i / ticks;
    const pos = x(time);
    chart.append(svg("line", {x1: pos, y1: 36, x2: pos, y2: bottom, class: "grid"}));
    chart.append(svg("text", {x: pos, y: 20, "text-anchor": i === 0 ? "start" : i === ticks ? "end" : "middle"}, localTime(time)));
  }
  lanes.forEach((name, i) => {
    chart.append(svg("text", {x: 0, y: top + i * step + 13}, name));
    chart.append(svg("line", {x1: left, x2: right, y1: top + i * step + 23, y2: top + i * step + 23, class: "grid"}));
  });
  const states = events.filter(event => event.type === "state");
  states.forEach((event, i) => {
    const from = x(timestamp(event.ts));
    const to = x(i + 1 < states.length ? timestamp(states[i + 1].ts) : end);
    chart.append(tooltip(svg("rect", {x: from, y: top, width: Math.max(1, to - from), height: 19,
      fill: color(event.to)}), `${localTime(event.ts)} · ${summary(event)}`));
  });
  events.forEach(event => {
    const lane = {agent_turn: 1, check: 2, review: 3, error: 4, audit: 4}[event.type];
    if (lane === undefined || (event.type === "audit" && !event.violations?.length)) return;
    const y = top + lane * step;
    const to = x(timestamp(event.ts));
    let node;
    if (lane <= 2) {
      const from = x(timestamp(event.ts) - Math.max(0, Number(event.duration_s) || 0) * 1000);
      const bad = event.type === "check" && checkFailed(event);
      node = svg("rect", {x: from, y, width: Math.max(2, to - from), height: 19, rx: 2,
        fill: bad ? "var(--red)" : lane === 1 ? "var(--blue)" : event.flaky ? "var(--amber)" : "var(--green)"});
    } else {
      node = svg("path", {d: `M ${to} ${y} l 6 9 l -6 9 l -6 -9 Z`, fill: lane === 4 ? "var(--red)" : "var(--purple)"});
    }
    chart.append(tooltip(node, `${localTime(event.ts)} · ${summary(event)}\n${plain(event)}`));
  });
  ctx.timelineBody.append(chart);
  legend(ctx.timelineBody, [["运行 / Worker", "var(--blue)"], ["合并 / 成功", "var(--green)"],
    ["等待 / 重试通过", "var(--amber)"], ["失败 / 异常", "var(--red)"], ["审查", "var(--purple)"], ["其他状态", "var(--grey)"]]);
}

// Live driver table. Keep the user's expanded child-process groups on polling.
async function refreshAgents(ctx) {
  const agents = await get("/api/agents", false, ctx.controller.signal);
  if (ctx !== current) return;
  const expanded = new Set([...ctx.body.querySelectorAll("details[open]")].map(node => node.dataset.task));
  ctx.body.replaceChildren();
  const shown = agents.filter(agent => !project || tasks.some(task => task.id === agent.task && task.project === project));
  if (!shown.length) { empty(ctx.body, "当前没有运行中的 driver"); return; }
  ctx.body.append(table(["任务", "状态", "PID", "已运行", "CPU %", "RSS MB", "子进程"], shown.map(agent => {
    const children = el("details");
    children.dataset.task = agent.task;
    children.open = expanded.has(agent.task);
    children.append(el("summary", "", `${agent.children.length} 个子进程`));
    const list = el("ul");
    agent.children.forEach(child => list.append(el("li", "", `${child.name} · PID ${child.pid} · ${number(child.rss_mb)} MB`)));
    children.append(list);
    return [link(agent.task, `#/task/${enc(agent.task)}`), stateName(agent.state), agent.pid,
      duration(agent.elapsed_s), number(agent.cpu_percent), number(agent.rss_mb), children];
  })));
}

// Project gantt. Calendar dates use UTC day numbers to avoid DST-length days.
const dayMs = 86400000;
function day(value) {
  if (!value) return NaN;
  return Date.parse(`${String(value).slice(0, 10)}T00:00:00Z`) / dayMs;
}
function todayDay() {
  const now = new Date();
  return Date.UTC(now.getFullYear(), now.getMonth(), now.getDate()) / dayMs;
}
function dateLabel(value) { return new Date(value * dayMs).toISOString().slice(5, 10); }
function mountGantt(ctx) {
  app.append(el("h1", "", ctx.id ? `${ctx.id} · 项目甘特图` : "项目甘特图"));
  const label = el("label", "", "选择项目 ");
  const select = el("select");
  select.append(el("option", "", "请选择项目"));
  select.firstChild.value = "";
  projects.forEach(name => { const option = el("option", "", name); option.value = name; select.append(option); });
  select.value = ctx.id;
  select.addEventListener("change", () => {
    saveProject(select.value);
    location.hash = select.value ? `#/gantt/${enc(select.value)}` : "#/gantt";
  });
  label.append(select);
  app.append(label);
  if (!ctx.id) { empty(app, "选择一个项目以查看计划与实际进度"); return; }
  if (projects.includes(ctx.id)) saveProject(ctx.id);
  ctx.chartBody = panel("计划与实际");
  ctx.footer = panel("进度提醒与导出");
}
async function refreshGantt(ctx) {
  const [data, progress] = await Promise.all([
    get(`/api/projects/${enc(ctx.id)}/gantt`, false, ctx.controller.signal),
    get(`/api/projects/${enc(ctx.id)}/progress`, false, ctx.controller.signal)
  ]);
  if (ctx !== current) return;
  renderGantt(ctx, data);
  ctx.footer.replaceChildren();
  if (progress.warnings.length) {
    const list = el("ul");
    progress.warnings.forEach(warning => list.append(el("li", "", warning)));
    ctx.footer.append(list);
  } else empty(ctx.footer, "暂无进度警告");
  ctx.footer.append(el("p", "", "复制命令以导出 CSV（可将 jira 改为 generic）："));
  const argument = /^[A-Za-z0-9._-]+$/.test(ctx.id) ? ctx.id : `'${ctx.id.replace(/'/g, "''")}'`;
  ctx.footer.append(el("code", "cli", `orch gantt ${argument} --format csv --dialect jira -o <file>`));
}
function renderGantt(ctx, data) {
  const oldScroll = ctx.chartBody.querySelector(".scroll");
  const scrollLeft = oldScroll?.scrollLeft || 0;
  ctx.chartBody.replaceChildren();
  const sections = data.milestones.map(milestone => ({milestone,
    rows: data.rows.filter(row => row.milestone === milestone.id)}));
  const known = new Set(data.milestones.map(milestone => milestone.id));
  const unassigned = data.rows.filter(row => !known.has(row.milestone));
  if (unassigned.length) sections.push({milestone: null, rows: unassigned});
  if (!sections.length) { empty(ctx.chartBody, "暂无计划任务"); return; }
  const dates = [todayDay()];
  data.rows.forEach(row => [row.planned_start, row.planned_end, row.actual_start, row.actual_end].forEach(value => {
    const d = day(value); if (Number.isFinite(d)) dates.push(d);
  }));
  data.milestones.forEach(milestone => { if (Number.isFinite(day(milestone.due))) dates.push(day(milestone.due)); });
  const first = Math.min(...dates) - 1, last = Math.max(...dates) + 1;
  const labelWidth = 220, cell = 34, header = 42, rowHeight = 44;
  const rowCount = sections.reduce((count, section) => count + 1 + section.rows.length, 0);
  const width = labelWidth + (last - first + 1) * cell + 10;
  const height = header + rowCount * rowHeight + 12;
  const x = value => labelWidth + (value - first) * cell;
  const chart = svg("svg", {class: "gantt", width, height, viewBox: `0 0 ${width} ${height}`,
    role: "group", "aria-label": `${data.project} 项目甘特图`});
  chart.append(svg("text", {x: 10, y: 24}, "任务 / 里程碑"));
  for (let d = first; d <= last; d++) {
    const weekday = new Date(d * dayMs).getUTCDay();
    if (weekday === 0 || weekday === 6) chart.append(svg("rect", {x: x(d), y: 0, width: cell, height, class: "weekend"}));
    chart.append(svg("line", {x1: x(d), x2: x(d), y1: 0, y2: height, class: weekday === 1 ? "grid week" : "grid"}));
    chart.append(tooltip(svg("text", {x: x(d) + cell / 2, y: 24, "text-anchor": "middle"}, dateLabel(d)),
      new Date(d * dayMs).toISOString().slice(0, 10)));
  }
  const connectors = svg("g", {"aria-label": "任务依赖", "pointer-events": "none"});
  const bars = svg("g");
  chart.append(bars, connectors);
  const positions = new Map();
  let index = 0;
  sections.forEach(({milestone, rows}) => {
    const sectionY = header + index++ * rowHeight;
    bars.append(svg("rect", {x: 0, y: sectionY, width, height: rowHeight, class: "section-bg"}));
    const title = milestone ? milestone.title : "未分组";
    bars.append(tooltip(svg("text", {x: 10, y: sectionY + 26}, truncate(title, 23)), title));
    if (milestone && Number.isFinite(day(milestone.due))) {
      const dx = x(day(milestone.due)) + cell / 2, dy = sectionY + 21;
      bars.append(tooltip(svg("path", {d: `M ${dx} ${dy - 7} l 7 7 l -7 7 l -7 -7 Z`, fill: "var(--purple)"}),
        `${milestone.title} · 截止 ${milestone.due}`));
    }
    rows.forEach(row => {
      const y = header + index++ * rowHeight;
      const group = svg("g", {class: row.state !== "planned" ? "row-link" : ""});
      group.append(svg("rect", {x: 0, y, width, height: rowHeight, fill: "transparent", class: "row-bg"}));
      const label = `${row.id} ${row.title}`;
      group.append(tooltip(svg("text", {x: 10, y: y + 26}, truncate(label, 25)), `${label} · ${stateName(row.state)}`));
      group.append(svg("line", {x1: 0, x2: width, y1: y + rowHeight, y2: y + rowHeight, class: "grid"}));
      if (row.state !== "planned") {
        group.setAttribute("tabindex", "0");
        group.setAttribute("role", "link");
        group.setAttribute("aria-label", `${label}，查看任务详情`);
        const open = () => { location.hash = `#/task/${enc(row.id)}`; };
        group.addEventListener("click", open);
        group.addEventListener("keydown", event => {
          if (event.key === "Enter" || event.key === " ") { event.preventDefault(); open(); }
        });
      }
      [["planned", row.planned_start, row.planned_end, 6], ["actual", row.actual_start, row.actual_end, 24]].forEach(([kind, start, end, offset]) => {
        if (!Number.isFinite(day(start))) return;
        const inset = kind === "actual" ? 2 : 0;
        const from = x(day(start)) + inset;
        const to = x(Math.max(day(start), Number.isFinite(day(end)) ? day(end) : day(start)) + 1) - inset;
        const fill = kind === "actual" && row.state !== "planned" ? color(row.state) : "none";
        const node = svg("rect", {x: from, y: y + offset, width: Math.max(2, to - from), height: 12, rx: 2,
          fill, stroke: color(row.state), class: `bar${row.late ? " late" : ""}`});
        group.append(tooltip(node, `${label}\n${kind === "planned" ? "计划" : "实际"}：${start} — ${end || start}\n${stateName(row.state)}${row.late ? " · 已延期" : ""}`));
        positions.set(row.id, {start: from, end: to, y: y + offset + 6});
      });
      bars.append(group);
    });
  });
  data.rows.forEach(row => (row.depends_on || []).forEach(dependency => {
    const from = positions.get(dependency), to = positions.get(row.id);
    if (!from || !to) return;
    const mid = from.end + 8;
    connectors.append(tooltip(svg("path", {d: `M ${from.end} ${from.y} H ${mid} V ${to.y} H ${to.start} m -4 -3 l 4 3 l -4 3`, class: "dependency"}), `${dependency} → ${row.id}`));
  }));
  const todayX = x(todayDay()) + cell / 2;
  chart.append(tooltip(svg("line", {x1: todayX, x2: todayX, y1: 30, y2: height, class: "today"}), "今天"));
  const scroll = el("div", "scroll");
  scroll.tabIndex = 0;
  scroll.setAttribute("aria-label", "甘特图，可横向滚动");
  scroll.append(chart);
  ctx.chartBody.append(scroll);
  scroll.scrollLeft = scrollLeft;
  legend(ctx.chartBody, [["计划", "var(--grey)", true], ["运行", "var(--blue)"], ["已合并", "var(--green)"],
    ["等待", "var(--amber)"], ["失败", "var(--red)"], ["延期（红色边框）", "var(--red)", true], ["里程碑", "var(--purple)"]]);
}
function truncate(value, length) {
  const chars = Array.from(String(value || ""));
  return chars.length > length ? chars.slice(0, length - 1).join("") + "…" : chars.join("");
}

// A single SSE connection with explicit resume tokens and bounded backoff.
let stream = null;
let lastToken = "";
let reconnectTimer = null;
let reconnectAttempt = 0;
function connection(connected) {
  const node = document.getElementById("connection");
  node.classList.toggle("connected", connected);
  node.lastElementChild.textContent = connected ? "已连接" : "重新连接中";
}
function connect() {
  clearTimeout(reconnectTimer);
  stream?.close();
  const source = new EventSource(lastToken ? `/api/stream?since=${enc(lastToken)}` : "/api/stream");
  stream = source;
  source.addEventListener("ready", event => {
    if (stream !== source) return;
    lastToken = event.lastEventId || lastToken;
    reconnectAttempt = 0;
    connection(true);
    if (current?.view === "task") current.needSync = true;
    scheduleRefresh();
  });
  source.addEventListener("task-event", event => {
    if (stream !== source) return;
    lastToken = event.lastEventId || lastToken;
    let packet;
    try { packet = JSON.parse(event.data); } catch (_) { return; }
    if (!packet.event || !Number.isInteger(packet.line)) return;
    const openTask = current?.view === "task" && current.id === packet.task;
    if (openTask) acceptEvent(current, packet);
    if (packet.event.type === "state" || openTask) scheduleRefresh();
  });
  source.addEventListener("error", () => {
    if (stream !== source) return;
    source.close();
    stream = null;
    connection(false);
    const delay = [1000, 2000, 5000, 10000][Math.min(reconnectAttempt++, 3)];
    reconnectTimer = setTimeout(connect, delay);
  });
}

// Bootstrap and fallback polling.
window.addEventListener("hashchange", navigate);
window.addEventListener("pagehide", () => { clearTimeout(reconnectTimer); stream?.close(); });
window.addEventListener("pageshow", event => { if (event.persisted) connect(); });
async function start() {
  try {
    const config = await get("/api/config");
    projects = config.projects;
    projects.forEach(name => {
      const option = el("option", "", name);
      option.value = name;
      projectSelect.append(option);
    });
    if (!projects.includes(project)) project = "";
    projectSelect.value = project;
  } catch (error) { showError(error); }
  if (!location.hash) history.replaceState(null, "", "#/board");
  navigate();
  refreshTasks().catch(showError);
  connect();
  setInterval(() => { refreshTasks().catch(showError); }, 15000);
}
start();
