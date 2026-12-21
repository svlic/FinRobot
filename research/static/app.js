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
  t ? new Date(t).toLocaleString("zh-CN", { hour12: false }) : "—";
export const done = (s) => ["Completed", "Partial"].includes(s),
  active = (s) => ["Running", "Pending", "Retrying"].includes(s);
export const badge = (s) =>
  `<span class="badge ${s}">${{ Pending: "待执行", Running: "执行中", Retrying: "重试中", Completed: "已完成", Failed: "失败", Partial: "部分完成", Cancelled: "已取消" }[s]}</span>`;
export const mode = (j) => (j.mock ? "模拟数据" : "Yahoo Finance");
const icons = {
  search: "M17 17l5 5 M19 10.5a8.5 8.5 0 1 1-17 0 8.5 8.5 0 0 1 17 0",
  arrow: "M4 12h16m-7-7 7 7-7 7",
  history: "M3 4v6h6 M3 10a9 9 0 1 1 1 7 M12 7v5l4 2",
  moon: "M21 14A9 9 0 0 1 10 3 9 9 0 1 0 21 14Z",
  sun: "M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1 1m12 12 1 1M5 19l1-1M18 6l1-1M17 12a5 5 0 1 1-10 0 5 5 0 0 1 10 0",
  gear: "M10 2h4l1 3 2 1 3-.5 2 4-2 2v2l2 2-2 4-3-.5-2 1-1 2h-4l-1-2-2-1-3 .5-2-4 2-2v-2l-2-2 2-4L7 6l2-1Z M15.5 12a3.5 3.5 0 1 1-7 0 3.5 3.5 0 0 1 7 0",
  layers: "M2 7l10-5 10 5-10 5Z M2 12l10 5 10-5M2 17l10 5 10-5",
  doc: "M5 2h9l5 5v15H5Z M14 2v6h5 M9 12h6m-6 4h5",
  plus: "M4 12h16M12 4v16",
};
export const icon = (k) =>
  `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${icons[k]}"/></svg>`;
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
    headers: { "X-Research": "1", "Content-Type": "application/json" },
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
    `<a href="#home" class="logo"><svg width="32" height="32" viewBox="0 0 32 32" fill="currentColor"><path d="M2 10 29 2v6L2 16zm0 9 19-6v6L2 25zm0 9 8-2.5V30H2Z"/></svg>FinRobot</a><nav><a class="${page === "home" ? "on" : ""}" href="#home">${icon("plus")}新建研究</a><a class="${page === "history" ? "on" : ""}" href="#history">${icon("history")}研究历史</a></nav><div class="grow"></div><a class="mode" href="#settings">${cfg.source === "Mock" ? "模拟模式" : "真实模式"}</a><button id="theme" aria-label="切换主题">${icon(document.body.className ? "sun" : "moon")}</button><a href="#settings" aria-label="系统设置">${icon("gear")}</a>`;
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
            `<div class="record"><a href="#${done(j.status) ? "report" : "task"}/${j.id}" class="grow"><span class="file">${icon("doc")}</span><div class="grow"><b>${esc(j.symbol)}</b>　${esc(j.name)}<small>${date(j.end || j.start)} · ${j.depth}研究 · ${mode(j)}</small></div>${badge(j.status)}</a>${full ? `<a href="#task/${j.id}">过程</a><button data-redo="${j.id}">复研</button><button data-delete="${j.id}">删除</button>` : ""}</div>`,
        )
        .join("")
    : `<div class="empty">${icon("doc")}${full ? "没有符合条件的记录" : "开始首次研究后，报告将显示在这里"}</div>`;
}
function landscape() {
  let paths = "";
  for (let n = 0; n < 55; n++) {
    const t = n / 54;
    paths += `<path d="M-5 ${90 + 235 * t} C160 ${-50 + 500 * t} 195 ${315 - 90 * t} 390 ${240 + 110 * t} S830 340 1050 ${250 + 90 * t} S1280 ${-20 + 460 * t} 1445 ${48 + 290 * t}"/>`;
  }
  return `<svg class="land" viewBox="0 0 1440 430" preserveAspectRatio="none" fill="none" aria-hidden="true">${paths}</svg>`;
}
function home() {
  const d = draft;
  draft = null;
  main.innerHTML = `${landscape()}<div class="home"><div class="intro"><div class="eyebrow">EQUITY RESEARCH</div><h1>股票深度研究</h1><p>从公司基本面到市场预期，生成一份可追溯的投资研报</p></div>
 <form id="query" class="card"><div class="symbol">${icon("search")}<input id="symbol" aria-label="股票代码或公司名称" autocomplete="off" required placeholder="输入股票代码或公司名称" value="${esc(d?.symbol)}"><span id="match"></span></div><div id="options"></div>
 <textarea id="question" maxlength="2000" aria-label="补充研究要求" placeholder="补充研究要求（选填），例如：未来三年的增长能否支撑当前估值？">${esc(d?.question)}</textarea>
 <div class="row"><label class="depth">${icon("layers")}<select aria-label="研究深度" id="depth"><option value="标准">标准研究</option><option value="深入">深入研究</option></select></label><button class="primary">开始研究 ${icon("arrow")}</button></div></form>
 <div class="examples">试一试 ${["NVDA 英伟达", "MU 美光科技", ...(cfg.source === "Mock" ? [] : ["AAPL 苹果", "0700.HK 腾讯"])].map((x) => `<button data-pick="${x.split(" ")[0]}">${x}</button>`).join("")}</div>
 <div class="row recent"><h3>${icon("history")}最近研究</h3><a href="#history">查看全部 ${icon("arrow")}</a></div>${list(jobs.slice(0, 4))}</div>`;
  const field = $("#symbol"),
    opts = $("#options"),
    match = $("#match"),
    q = $("#question"),
    form = $("#query");
  $("#depth").value = d?.depth || cfg.depth;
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
        .join("") ||
      `<p>${cfg.source === "Mock" ? "模拟模式仅提供 NVDA 和 MU" : "未找到证券"}</p>`;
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
    const btn = form.querySelector(".primary");
    btn.disabled = true;
    try {
      const x = await lookup(true);
      if (!x) return;
      const result = await api("jobs", "POST", {
        symbol: x.symbol,
        question: q.value,
        depth: $("#depth").value,
        source: cfg.source,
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
function settings() {
  const providers = {
    OpenAI: ["https://api.openai.com/v1", "gpt-4.1-mini"],
    DeepSeek: ["https://api.deepseek.com/v1", "deepseek-chat"],
    Gemini: [
      "https://generativelanguage.googleapis.com/v1beta/openai",
      "gemini-2.5-flash",
    ],
    OpenRouter: ["https://openrouter.ai/api/v1", "openai/gpt-4.1-mini"],
    Anthropic: ["https://api.anthropic.com/v1", "claude-sonnet-4-6"],
    自定义: ["", ""],
  };
  const field = (key, title, choices) =>
    `<label>${title}${Array.isArray(choices) ? `<select name="${key}">${choices.map((x) => `<option ${cfg[key] === x ? "selected" : ""}>${x}</option>`).join("")}</select>` : `<input name="${key}" value="${esc(cfg[key])}" ${choices || ""}>`}</label>`;
  main.innerHTML = `<form class="page" id="settings"><h1>系统设置</h1><h3>数据与研究偏好</h3><div class="grid">${field("source", "金融数据源", ["Mock", "Yahoo"])}${field("search", "新闻搜索", ["Yahoo", "关闭"])}${field("language", "分析语言", ["简体中文", "繁體中文", "English"])}${field("depth", "默认研究深度", ["标准", "深入"])}</div><p>Mock 仅使用虚构样本和固定文案。Yahoo 模式会将研究要求和公开资料发送至下方模型服务。</p>
 <h3>模型服务</h3><div class="grid">${field("provider", "提供商", Object.keys(providers))}${field("model", "模型名称", "required")}${field("base", "Base URL", "required type=url")}${field("key", "API Key", `type=password autocomplete=new-password placeholder="${cfg.configured ? "已设置，留空保留" : "仅保存在服务端"}"`)}</div><p>更换地址需重新填写密钥。<label><input type="checkbox" name="clear"> 清除已存密钥</label></p>
 <details><summary>分别指定角色模型（默认共用）</summary><div class="grid">${field("lead", "研究主管")}${field("fundamental", "公司与行业")}${field("finance", "财务估值")}</div></details>
 <h3>执行与成本</h3><div class="grid">${[
   ["concurrency", "并发数", 1, 6],
   ["timeout", "超时（秒）", 5, 600],
   ["retries", "重试次数", 0, 4],
   ["budget", "单次预算（美元，0 不限）", 0],
   ["rate", "估算单价（美元 / 百万 Token）", 0],
 ]
   .map(([k, t, min, max]) =>
     field(
       k,
       t,
       `type=number min=${min} ${max ? "max=" + max : "step=any"} required`,
     ),
   )
   .join(
     "",
   )}</div><p>按已返回费用或单价估算，达到预算或无法计费时停止发起新调用。在途请求仍可能超支。</p><button class="primary">保存设置</button></form>`;
  const f = $("#settings");
  f.elements.provider.onchange = (e) => {
    [f.elements.base.value, f.elements.model.value] = providers[e.target.value];
    f.elements.key.value = "";
  };
  f.onsubmit = async (e) => {
    e.preventDefault();
    cfg = await api("settings", "PUT", Object.fromEntries(new FormData(f)));
    notice("设置已保存");
    location.hash = "home";
  };
}
export async function route() {
  cleanup?.();
  const token = ++revision;
  const [page, id] = location.hash.slice(1).split("/");
  window.scrollTo(0, 0);
  const result = await Promise.all([api("settings"), api("jobs")]);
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
  if (page === "report" && done(job.status)) report(job);
  else cleanup = task(job, page === "live" || active(job.status));
}
document.body.className = localStorage.theme === "dark" ? "dark" : "";
window.onhashchange = route;
route();
