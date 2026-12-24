import { task, report } from "./views.js";
export const $ = (s) => document.querySelector(s),
  main = $("main");
export const esc = (x) =>
  String(x ?? "").replace(
    /[&<>"']/g,
    (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[
        c
      ],
  );
export const date = (t) =>
  t
    ? new Date(t).toLocaleString("zh-CN", {
        hour12: false,
        timeZone: "Asia/Shanghai",
      })
    : "—";
export const done = (s) => ["Completed", "Partial"].includes(s),
  active = (s) => ["Running", "Pending", "Retrying"].includes(s);
export const badge = (s, label) =>
  `<span class="badge ${esc(s)}">${esc(label ?? { Pending: "待执行", Running: "执行中", Retrying: "重试中", Completed: "已完成", Failed: "失败", Partial: "部分完成", Cancelled: "已取消" }[s] ?? s)}</span>`;
export const mode = (j) => (j.mock ? "模拟数据" : "Yahoo Finance");
const icons = {
  search: "M17 17l5 5 M19 10.5a8.5 8.5 0 1 1-17 0 8.5 8.5 0 0 1 17 0",
  arrow: "M4 12h16m-7-7 7 7-7 7",
  history: "M3 4v6h6 M3 10a9 9 0 1 1 1 7 M12 7v5l4 2",
  moon: "M21 14A9 9 0 0 1 10 3 9 9 0 1 0 21 14Z",
  sun: "M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1 1m12 12 1 1M5 19l1-1M18 6l1-1M17 12a5 5 0 1 1-10 0 5 5 0 0 1 10 0",
  gear: "M10 2h4l1 3 2 1 3-.5 2 4-2 2v2l2 2-2 4-3-.5-2 1-1 2h-4l-1-2-2-1-3 .5-2-4 2-2v-2l-2-2 2-4L7 6l2-1Z M15.5 12a3.5 3.5 0 1 1-7 0 3.5 3.5 0 0 1 7 0",
  doc: "M5 2h9l5 5v15H5Z M14 2v6h5 M9 12h6m-6 4h5",
  plus: "M4 12h16M12 4v16",
};
export const icon = (k) =>
  `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${icons[k]}"/></svg>`;
const logo =
  '<img src="/static/logo.svg" width="34" height="34" alt=""><span>FBS <b>AI Bot</b></span>';
let cfg,
  jobs,
  draft,
  timer,
  cleanup,
  revision = 0;
export function notice(message) {
  $("#toast").textContent = message;
  clearTimeout(timer);
  timer = setTimeout(() => ($("#toast").textContent = ""), 4500);
}
window.addEventListener("unhandledrejection", (e) => notice(e.reason.message));
export async function api(path, method = "GET", data) {
  const r = await fetch("/api/" + path, {
    method,
    ...(method === "GET" && {
      cache: "no-store",
      signal: AbortSignal.timeout?.(30000),
    }),
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(data),
  });
  if (!r.ok)
    throw Error((await r.json().catch(() => ({}))).detail || "服务暂时不可用");
  return r.json();
}
export function redo(j) {
  draft = j;
  location.hash = "home";
}
function nav(page) {
  $("header").innerHTML =
    `<a href="#home" class="logo">${logo}</a><nav><a class="${page === "home" ? "on" : ""}" href="#home">${icon("plus")}新建研究</a><a class="${page === "history" ? "on" : ""}" href="#history">${icon("history")}研究历史</a></nav><div class="grow"></div><a class="mode" href="#settings">${cfg.configured ? "模型已配置" : "未配置模型"}</a><button id="theme" aria-label="切换主题">${icon(document.body.className ? "sun" : "moon")}</button><a href="#settings" aria-label="系统设置">${icon("gear")}</a>`;
  $("#theme").onclick = () => {
    document.body.classList.toggle("dark");
    localStorage.theme = document.body.className;
    nav(page);
  };
}
function list(rows, full = false) {
  return rows.length
    ? rows
        .map(
          (j) =>
            `<div class="record"><a href="#${done(j.status) ? "report" : "task"}/${j.id}" class="grow"><span class="file">${icon("doc")}</span><div class="grow"><b>${esc(j.symbol)}</b>　${esc(j.name)}<small>${date(j.end || j.start)} · ${mode(j)}</small></div>${badge(j.status)}</a>${full ? `<a href="#task/${j.id}">过程</a><button data-redo="${j.id}">复研</button><button data-delete="${j.id}">删除</button>` : ""}</div>`,
        )
        .join("")
    : `<div class="empty">${icon("doc")}${full ? "没有符合条件的记录" : "开始首次研究后，报告将显示在这里"}</div>`;
}
function sphere() {
  // A slightly tilted Fibonacci sphere; the nearer half reads as larger, denser dots.
  let dots = "";
  const count = 1400,
    tilt = 0.42;
  for (let i = 0; i < count; i++) {
    const y = 1 - (2 * (i + 0.5)) / count,
      r = Math.sqrt(1 - y * y),
      a = i * 2.39996,
      x = Math.cos(a) * r,
      z = Math.sin(a) * r,
      y2 = y * Math.cos(tilt) - z * Math.sin(tilt),
      z2 = y * Math.sin(tilt) + z * Math.cos(tilt),
      wobble = 1 + 0.06 * Math.sin(3 * a + 5 * y);
    dots += `<circle cx="${(200 + 180 * x * wobble).toFixed(1)}" cy="${(200 + 180 * y2 * wobble).toFixed(1)}" r="${(0.6 + 0.65 * (z2 + 1)).toFixed(2)}" opacity="${(0.2 + 0.8 * ((z2 + 1) / 2)).toFixed(2)}"/>`;
  }
  return `<svg class="land" viewBox="0 0 400 400" aria-hidden="true">${dots}</svg>`;
}
function home() {
  const d = draft;
  draft = null;
  main.innerHTML = `${sphere()}<div class="home"><div class="intro"><div class="eyebrow">AI EQUITY RESEARCH</div><h1>股票深度研究</h1><p>从公司基本面到市场预期，生成一份可追溯的投资研报</p></div>
 <form id="query" class="card"><div class="symbol">${icon("search")}<input id="symbol" aria-label="股票代码或公司名称" autocomplete="off" required placeholder="输入股票代码或公司名称" value="${esc(d?.symbol)}"><span id="match"></span></div><div id="options"></div>
 <textarea id="question" maxlength="2000" aria-label="补充研究要求" placeholder="补充研究要求（选填），例如：未来三年的增长能否支撑当前估值？">${esc(d?.question)}</textarea>
 <div class="row"><small>${cfg.configured ? "各角色独立联网，多轮搜索可能产生额外费用" : "开始研究前，请先配置模型和 API Key"}</small><button class="primary" ${cfg.configured ? "" : "formnovalidate"}>${cfg.configured ? "开始研究" : "配置模型"} ${icon("arrow")}</button></div></form>
 <div class="examples">试一试 ${["NVDA 英伟达", "MU 美光科技", "AAPL 苹果", "0700.HK 腾讯"].map((x) => `<button data-pick="${x.split(" ")[0]}">${x}</button>`).join("")}</div>
 <div class="row recent"><h3>${icon("history")}最近研究</h3><a href="#history">查看全部 ${icon("arrow")}</a></div>${list(jobs.slice(0, 4))}</div>`;
  const field = $("#symbol"),
    opts = $("#options"),
    match = $("#match"),
    q = $("#question"),
    form = $("#query");
  let delay;
  function choose(x) {
    field.value = x.symbol;
    match.textContent = x.name + " · " + x.market;
    opts.innerHTML = "";
  }
  async function lookup(submit = false) {
    const text = field.value.trim();
    if (!text) return;
    const choices = await api("search?q=" + encodeURIComponent(text));
    if (text !== field.value.trim() || !field.isConnected) return;
    const exact = choices.filter((x) => x.symbol === text.toUpperCase());
    if (exact.length === 1 || (choices.length === 1 && submit)) {
      const x = exact[0] || choices[0];
      choose(x);
      return x;
    }
    opts.innerHTML =
      choices
        .map(
          (x) =>
            `<button type="button">${esc(x.symbol)}　${esc(x.name)} · ${esc(x.market)}</button>`,
        )
        .join("") || "<p>未找到证券</p>";
    Array.from(opts.children).forEach(
      (el, i) => (el.onclick = () => choices[i] && choose(choices[i])),
    );
    if (submit && choices.length) notice("请确认证券");
  }
  field.oninput = () => {
    clearTimeout(delay);
    opts.innerHTML = match.textContent = "";
    delay = setTimeout(() => lookup(), 300);
  };
  field.onpaste = (e) => {
    const [first, ...rest] = e.clipboardData
      .getData("text")
      .trim()
      .split(/\r?\n/);
    if (rest.length) {
      e.preventDefault();
      field.value = first;
      q.value = rest.join("\n");
      field.oninput();
    }
  };
  document.querySelectorAll("[data-pick]").forEach(
    (b) =>
      (b.onclick = () => {
        field.value = b.dataset.pick;
        lookup();
        q.focus();
      }),
  );
  if (d) lookup();
  form.onsubmit = async (e) => {
    e.preventDefault();
    clearTimeout(delay);
    if (!cfg.configured) {
      draft = { symbol: field.value, question: q.value };
      location.hash = "settings";
      return;
    }
    const btn = form.querySelector(".primary");
    if (btn.disabled) return;
    btn.disabled = true;
    try {
      const x = await lookup(true);
      if (!x) return;
      const result = await api("jobs", "POST", {
        symbol: x.symbol,
        question: q.value,
      });
      location.hash = "live/" + result.id;
    } finally {
      btn.disabled = false;
    }
  };
}
function historyPage(filter) {
  main.innerHTML = `<div class="page"><h1>研究历史</h1><div class="row filters"><input aria-label="搜索历史" placeholder="股票代码或公司名称" value="${esc(filter)}"><select aria-label="日期排序"><option>最新优先</option><option>最早优先</option></select></div><div id="rows"></div></div>`;
  const input = $(".filters input"),
    sort = $(".filters select");
  function render() {
    const rows = jobs
      .filter((j) =>
        (j.symbol + " " + j.name)
          .toUpperCase()
          .includes(input.value.toUpperCase()),
      )
      .sort(
        (a, b) =>
          (sort.selectedIndex ? 1 : -1) *
          (a.end || a.start).localeCompare(b.end || b.start),
      );
    $("#rows").innerHTML = list(rows, true);
  }
  input.oninput = sort.onchange = render;
  render();
  $("#rows").onclick = async (e) => {
    const d = e.target.dataset;
    if (d.redo) redo(jobs.find((x) => x.id === d.redo));
    if (d.delete && confirm("永久删除这份研究及报告？")) {
      await api("jobs/" + d.delete, "DELETE");
      jobs = jobs.filter((j) => j.id !== d.delete);
      render();
    }
  };
}
async function settings() {
  const budgets = cfg.search_budgets || {
    plan: 2,
    business: 3,
    industry: 3,
    quality: 4,
    review: 2,
  };
  const field = (key, title, attrs, val = cfg[key]) =>
    `<label>${title}<input name="${key}" value="${esc(val)}" ${attrs}></label>`;
  main.innerHTML = `<div class="page"><h1>系统设置</h1>
 <form id="settings">
 <h3>自定义 OpenAI 兼容接口</h3>
 <div class="grid model-service">
 ${field("base", "Base URL", 'type=url placeholder="https://example.com/v1"')}
 ${field("model", "模型名称", 'placeholder="输入接口提供的模型 ID"')}
 ${field("key", "API Key", `type=password autocomplete=new-password placeholder="${cfg.configured ? "已设置，留空保留" : "仅保存在服务端"}"`, "")}
 </div>
 <p>${cfg.configured ? '更换地址需重新填写密钥。<label><input type="checkbox" name="clear"> 清除已存密钥</label>' : "填写以上三项并保存后即可开始研究。"}</p>
 <p>所有角色共用此模型。研究要求和材料会发给模型服务。研究时会检查 /responses 的原生 web_search 调用和网页引用，无法核验时停止生成报告。保存设置不会测试联网。</p>
 <h3>执行设置</h3><div class="grid">${[
   ["concurrency", "并发数", 1, 6],
   ["timeout", "单次请求时限（秒）", 5, 600],
   ["retries", "自动重试次数", 0, 4],
   ["max_depth", "追问最大深度", 0, 2],
 ]
   .map(([k, t, min, max]) =>
     field(k, t, `type=number min=${min} max=${max} required`),
   )
   .join("")}</div>
 <h3>节点搜索轮次预算（Token 控制）</h3>
 <div class="grid">${[
   ["plan", "规划 (plan)"],
   ["business", "业务 (business)"],
   ["industry", "行业 (industry)"],
   ["quality", "财务 (quality)"],
   ["review", "终审 (review)"],
 ]
   .map(([k, t]) =>
     field(
       "budget_" + k,
       t,
       "type=number min=1 max=6 required",
       budgets[k] ?? 3,
     ),
   )
   .join("")}</div>
 <small>限制每个节点最多发起的联网轮次；降低预算与追问深度可显著节省生产 Token 并减少冗余待核实项。</small>
 <p><label><input type="checkbox" name="background" ${cfg.background === true ? "checked" : ""}> 启用后台生成</label></p>
 <small>仅当供应商的 Responses 接口同时支持 background 和 store 时才能启用。启用后，供应商将保存请求和响应数据，单次请求时限为后台轮询窗口。关闭时发送 store: false。</small>
 <p><label><input type="checkbox" name="include_candles" ${cfg.include_candles === true ? "checked" : ""}> 在量价章节附加近期 20 日 K 线图</label></p>
 <button class="primary">保存设置</button></form>
 <section id="prompts-panel" class="prompts-panel">
 <div class="row"><h3>Prompt 模板配置</h3><button type="button" class="outline" id="reset-all-prompts">全部恢复默认</button></div>
 <p>所有研究节点与估值方法的 Prompt 均可在线调整，留空或点击恢复默认将回退系统内置模板。保存后对新发起或恢复的研究立即生效。</p>
 <div id="prompts-list"><p class="empty">加载 Prompt 配置…</p></div>
 </section></div>`;
  const f = $("#settings");
  f.onsubmit = async (e) => {
    e.preventDefault();
    const raw = Object.fromEntries(new FormData(f));
    const search_budgets = {};
    for (const k of ["plan", "business", "industry", "quality", "review"]) {
      search_budgets[k] = Number(raw["budget_" + k]);
      delete raw["budget_" + k];
    }
    raw.search_budgets = search_budgets;
    raw.background = f.elements.background.checked;
    raw.include_candles = f.elements.include_candles.checked;
    if (!raw.base) raw.base = null;
    cfg = await api("settings", "PUT", raw);
    notice("设置已保存");
    location.hash = "home";
  };

  async function renderPrompts() {
    const { items } = await api("prompts");
    const groups = {};
    for (const item of items) (groups[item.group] ||= []).push(item);
    $("#prompts-list").innerHTML =
      Object.entries(groups)
        .map(
          ([group, list]) => `<details class="prompt-group" ${group === "通用规范" ? "open" : ""}>
        <summary><b class="grow">${esc(group)}</b><small>${list.filter((x) => x.customized).length} / ${list.length} 已自定义</small></summary>
        ${list
          .map(
            (item) => `<div class="prompt-card" data-key="${esc(item.key)}">
          <div class="row"><b>${esc(item.label)}</b><span class="grow"></span>${item.customized ? '<span class="badge Completed">已自定义</span>' : ""}${item.customized ? `<button type="button" class="outline" data-reset="${esc(item.key)}">恢复默认</button>` : ""}</div>
          <small>${esc(item.description)}（<code>${esc(item.key)}</code>）</small>
          <textarea data-prompt="${esc(item.key)}" maxlength="4000" rows="3">${esc(item.value)}</textarea>
        </div>`,
          )
          .join("")}
      </details>`,
        )
        .join("") +
      '<div class="prompt-actions"><button type="button" class="primary" id="save-prompts">保存 Prompt 配置</button></div>';

    $("#save-prompts").onclick = async () => {
      const overrides = {};
      document.querySelectorAll("[data-prompt]").forEach((el) => {
        overrides[el.dataset.prompt] = el.value;
      });
      await api("prompts", "PUT", { overrides });
      notice("Prompt 配置已保存");
      await renderPrompts();
    };
    $("#prompts-list").onclick = async (e) => {
      const key = e.target.dataset?.reset;
      if (!key) return;
      await api("prompts/" + encodeURIComponent(key), "DELETE");
      notice("已恢复该项默认 Prompt");
      await renderPrompts();
    };
  }
  $("#reset-all-prompts").onclick = async () => {
    if (!confirm("确认将全部 Prompt 恢复为系统默认值？")) return;
    await api("prompts", "DELETE");
    notice("已全部恢复默认 Prompt");
    await renderPrompts();
  };
  await renderPrompts();
}
export async function route() {
  cleanup?.();
  const token = ++revision;
  const [page, id] = location.hash.slice(1).split("/");
  window.scrollTo(0, 0);
  let result;
  try {
    result = await Promise.all([api("settings"), api("jobs")]);
  } catch {
    if (token === revision) {
      if (!cfg) $("header").innerHTML = `<span class="logo">${logo}</span>`;
      main.innerHTML =
        '<div class="empty">暂时无法连接研究服务。<button class="outline" id="reconnect">重新连接</button></div>';
      $("#reconnect").onclick = route;
    }
    return;
  }
  if (token !== revision) return;
  [cfg, jobs] = result;
  nav(page || "home");
  if (page === "settings") return settings();
  if (page === "history") return historyPage(id);
  if (!id || !/^[a-f0-9]{32}$/.test(id)) return home();
  main.innerHTML = '<p class="empty">读取研究记录…</p>';
  let job;
  try {
    job = await api("jobs/" + id);
  } catch (error) {
    if (token === revision)
      main.innerHTML = `<div class="empty">${esc(error.message)} <a href="#history">返回历史</a></div>`;
    return;
  }
  if (token !== revision) return;
  if (page === "previous" && job.previous_report)
    report(job, job.previous_report);
  else if (page === "report" && done(job.status)) report(job);
  else cleanup = task(job, page === "live" || active(job.status));
}
document.body.className = localStorage.theme === "dark" ? "dark" : "";
window.onhashchange = route;
route();
