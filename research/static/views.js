import {
  $,
  main,
  esc,
  date,
  done,
  active,
  badge,
  mode,
  api,
  redo,
  route,
  notice,
  icon,
} from "./app.js";

function graph(steps) {
  const levels = {},
    positions = {},
    width = 950;
  for (const [k, s] of Object.entries(steps))
    levels[k] = Math.max(-1, ...s.deps.map((x) => levels[x])) + 1;
  const nodes = Object.keys(steps).map((k) => {
    const level = levels[k],
      peers = Object.keys(steps).filter((x) => levels[x] === level),
      x =
        peers.length === 1 && steps[k].deps.length === 1
          ? positions[steps[k].deps[0]].x
          : (width * (peers.indexOf(k) + 0.5)) / peers.length,
      y = level * 104 + 36;
    positions[k] = { x, y };
    const s = steps[k];
    return `<button data-node="${esc(k)}" class="node ${esc(s.status)}" style="top:${y - 35}px;left:${x - 88}px">${esc(s.title)}<small>${esc(s.role)} · ${badge(s.status)}</small></button>`;
  });
  const paths = Object.entries(steps).flatMap(([k, s]) =>
    s.deps.map((dep) => {
      const { x, y } = positions[dep],
        to = positions[k];
      return `<path d="M${x} ${y + 35} C${x} ${y + 54} ${to.x} ${to.y - 54} ${to.x} ${to.y - 35}"/>`;
    }),
  );
  return `<div class="scroll"><div class="graph"><svg width="950" height="710" fill="none" stroke="currentColor" stroke-width="1.5">${paths.join("")}</svg>${nodes.join("")}</div></div>`;
}
function content(value) {
  if (value === null) return "暂无";
  if (typeof value !== "object") return esc(value);
  return `<dl>${Object.entries(value)
    .map(([k, v]) => `<dt>${esc(k)}</dt><dd>${content(v)}</dd>`)
    .join("")}</dl>`;
}
function citation({ url, title }, label) {
  if (!/^https?:\/\//i.test(url)) return esc(label);
  return `<a href="${esc(url)}" title="${esc(title)}" target="_blank" rel="noreferrer">${esc(label)}</a>`;
}
function activity(steps, open) {
  const turns = steps.flatMap((s) => s.rounds || []);
  const calls = turns.flatMap((t) => t.calls);
  const urls = new Set(
    turns.flatMap((t) => Object.values(t.citations).map((c) => c.url)),
  );
  if (!calls.length)
    return steps.some(
      (s) => s.actor !== "tool" && ["Running", "Retrying"].includes(s.status),
    )
      ? `<p>等待模型返回联网记录…</p>`
      : "";
  return `<div class="activity"><div class="row"><b class="grow">原生联网记录</b><small>${calls.length} 次工具调用 · ${urls.size} 个引用网址</small></div>
    ${steps
      .map((s) =>
        (s.rounds || [])
          .map((turn, i) => {
            const id = `web-${s.title}-${i}`;
            const links = Object.entries(turn.citations);
            return `<details id="${esc(id)}" ${open.includes(id) ? "open" : ""}><summary><span class="index">第 ${i + 1} 轮</span><b class="grow">${esc(s.title)}</b><small>${turn.calls.length} 次调用 · ${links.length} 条引用</small></summary>
        ${turn.calls
          .map((c) => {
            const action =
              new Map([
                ["search", "搜索"],
                ["open_page", "打开网页"],
                ["find_in_page", "页内查找"],
              ]).get(c.type) || "联网调用";
            const info = [c.queries || c.query, c.pattern, c.url]
              .flat()
              .filter(Boolean)
              .join(" · ");
            return `<p><small>${action} · ${c.status === "completed" ? "完成" : esc(c.status || "状态未知")}</small> ${esc(info)}</p>`;
          })
          .join("")}
        ${links.map(([ref, link]) => citation(link, `[${ref}] ${link.title}`)).join("")}
        ${turn.follow_up ? `<p>模型追问：${esc(turn.follow_up)}</p>` : ""}</details>`;
          })
          .join(""),
      )
      .join("")}</div>`;
}
function progress(s) {
  const parts = [];
  if (s.units?.length) {
    const leaves = s.units.filter((u) => u.status !== "Partial");
    const count = leaves.filter((u) => u.status === "Completed").length;
    parts.push(`子任务已完成 ${count} / ${leaves.length}`);
    const deferred = s.units.filter((u) => u.deferred).length;
    if (deferred) parts.push(`${deferred} 项补充核查待核实`);
  }
  if (s.requests != null) parts.push(`累计生成请求 ${esc(s.requests)} 次`);
  return parts.length ? `<small>${parts.join(" · ")}</small>` : "";
}
function execution(s) {
  const units = (s.units || []).map((u) => {
    const depth = Math.min(6, Math.max(0, Number(u.depth) || 0));
    const notes = Array.isArray(u.notes) ? u.notes : [u.notes];
    return `<li style="margin-inline-start:${depth}em">
      <div class="row"><b class="grow">${esc(u.title)}</b>${badge(u.status, u.deferred ? "待核实" : u.status === "Partial" ? "已拆解" : undefined)}</div>
      <small>${u.kind === "format" ? "格式整理" : "联网搜索"} · 尝试 ${esc(u.attempts)} 次</small>
      ${notes
        .filter(Boolean)
        .map((n) => `<small>${esc(n)}</small>`)
        .join("")}
      ${u.error ? `<small class="error">${esc(u.error)}</small>` : ""}</li>`;
  });
  return `${units.length ? `<ul class="units">${units.join("")}</ul>` : ""}
    ${s.unresolved?.length ? `<b>待核实问题</b>${s.unresolved.map((q) => `<p>${esc(q)}</p>`).join("")}` : ""}
    ${Object.keys(s.draft || {}).length ? `<b>已保存的结论</b>${content(s.draft)}` : ""}
    ${s.events?.length ? `<b>执行记录</b><ol class="events">${s.events.map((event) => `<li>${esc(event)}</li>`).join("")}</ol>` : ""}`;
}
export function task(job, auto) {
  let source,
    clock,
    flow = false,
    selected = "plan";
  function tick() {
    const elapsed = Math.max(
      0,
      Math.floor(
        ((job.end ? Date.parse(job.end) : Date.now()) - Date.parse(job.start)) /
          1000,
      ),
    );
    if ($("#clock"))
      $("#clock").textContent =
        `${Math.floor(elapsed / 60)} 分 ${elapsed % 60} 秒`;
  }
  function render() {
    const j = job,
      steps = j.steps,
      running = active(j.status),
      list = Object.values(steps),
      count = list.filter((s) => done(s.status)).length,
      open = [...document.querySelectorAll("details[open]")].map((el) => el.id);
    if (done(j.status) && auto) {
      location.replace("#report/" + j.id);
      return;
    }
    const info = (k) => {
      const s = steps[k];
      return `<div class="info"><b>${esc(s.title)}</b> · ${esc(s.role)} · 尝试 ${esc(s.attempts)} 次${flow ? progress(s) : ""}
        <p>${date(s.start)} → ${date(s.end)}</p>${s.deps.length ? "依赖：" + s.deps.map((x) => esc(steps[x].title)).join("、") : ""}<p>${esc(s.sources?.join("；"))}</p>
        ${s.error ? `<p class="error">${esc(s.error)}</p>` : ""}
        ${!j.mock && !running && ["Partial", "Failed", "Cancelled"].includes(s.status) ? `<button class="outline" data-action="retry?step=${encodeURIComponent(k)}">重试此项与下游任务</button>` : ""}
        ${execution(s)}
        ${s.result ? (k === "report" ? `<a href="#report/${esc(j.id)}">阅读报告</a>` : content(s.result)) : ""}</div>`;
    };
    main.innerHTML = `<div class="page work"><div class="row"><div><div class="eyebrow">${mode(j)}</div><h1>${esc(j.symbol)}　${esc(j.name)}</h1></div>${done(j.status) ? `<a class="primary" href="#report/${j.id}">阅读报告 ${icon("arrow")}</a>` : j.mock ? "" : `<button class="outline" data-action="${running ? "cancel" : "retry"}">${running ? "取消研究" : "恢复研究"}</button>`}</div><p>${esc(j.question || "综合研究")}</p>
 <div class="card summary"><div class="row">${badge(j.status)}<b class="grow">${
   list
     .filter((s) => ["Running", "Retrying"].includes(s.status))
     .map((s) => esc(s.title))
     .join(" · ") || "研究进度"
 }</b>${count} / ${list.length}</div><progress max="${list.length}" value="${count}"></progress><small>用时 <span id="clock"></span></small>
 ${j.previous_report ? `<p>本次刷新尚未生成新报告。<a href="#previous/${j.id}">查看刷新前的报告</a></p>` : ""}
 ${j.error ? `<p class="error">${esc(j.error)}</p>` : ""}
 ${list
   .filter(
     (s) =>
       ["Running", "Retrying", "Failed", "Cancelled", "Partial"].includes(
         s.status,
       ) &&
       (!j.error || s.error !== j.error || s.units?.length),
   )
   .map((s) => {
     const current = s.units?.find((u) =>
       ["Running", "Retrying"].includes(u.status),
     );
     const latest = s.events?.at(-1);
     const error =
       s.error || s.units?.find((u) => u.status === "Failed")?.error;
     return `${current ? `<small>${esc(s.title)} · ${esc(current.title)}</small>` : ""}
       ${latest && !error ? `<small>${esc(s.title)}：${esc(latest)}</small>` : ""}
       ${error ? `<p class="error">${esc(s.title)}：${esc(error)}</p>` : ""}`;
   })
   .join("")}
 ${steps.news && !done(j.status) ? "<p>旧版研究恢复时将重新执行全部步骤。</p>" : ""}
 ${!j.mock && !running && j.status !== "Completed" ? "<p>恢复研究或重试任务可能产生新的费用。</p>" : ""}
 ${!j.mock && !steps.news ? activity(list, open) : ""}</div>
 <div class="row tabs"><h3>执行详情</h3><div><button data-view="list" class="${!flow ? "on" : ""}">任务列表</button><button data-view="graph" class="${flow ? "on" : ""}">工作流</button></div></div>
 ${
   flow
     ? graph(steps) + info(selected)
     : Object.entries(steps)
         .map(
           ([k, s], i) =>
             `<details id="${esc(k)}" ${open.includes(k) ? "open" : ""}><summary><span class="index">${String(i + 1).padStart(2, "0")}</span><span class="grow"><b>${esc(s.title)}</b>${progress(s)}</span><span class="role">${esc(s.role)}</span>${badge(s.status)}</summary>${info(k)}</details>`,
         )
         .join("")
 }</div>`;
    tick();
    $(".work").onclick = async (e) => {
      const btn = e.target.closest("button");
      if (!btn) return;
      const d = btn.dataset;
      if (d.view) {
        flow = d.view === "graph";
        render();
      } else if (d.node) {
        selected = d.node;
        render();
        $(".info").scrollIntoView({ block: "nearest" });
      } else if (d.action) {
        btn.disabled = true;
        try {
          await api(`jobs/${j.id}/${d.action}`, "POST");
          if (d.action === "cancel" || auto) route();
          else location.hash = "live/" + j.id;
        } finally {
          btn.disabled = false;
        }
      }
    };
  }
  let watchdog,
    stopped = false;
  function stop() {
    stopped = true;
    clearInterval(clock);
    clearTimeout(watchdog);
    source?.close();
  }
  function update(next) {
    if (stopped) return;
    job = next;
    if (!active(job.status)) stop();
    render();
  }
  async function poll() {
    try {
      update(await api(`jobs/${job.id}`));
    } catch {
      if (!stopped) notice("暂时无法获取进度，将自动重试");
    }
    if (!stopped) watchdog = setTimeout(poll, 10000);
  }
  function fallback() {
    if (stopped) return;
    clearTimeout(watchdog);
    source.close();
    notice("实时连接中断，改为定时获取进度");
    poll();
  }
  function heartbeat() {
    clearTimeout(watchdog);
    watchdog = setTimeout(fallback, 45000);
  }
  render();
  if (active(job.status)) {
    clock = setInterval(tick, 1000);
    source = new EventSource(`/api/jobs/${job.id}/events`);
    source.onmessage = (e) => {
      heartbeat();
      update(JSON.parse(e.data));
    };
    source.addEventListener("ping", heartbeat);
    source.onerror = fallback;
    heartbeat();
  }
  return stop;
}
function table(t, cited) {
  return `<h4>${esc(t.title)}</h4><div class="scroll"><table class="${t.narrative ? "narrative" : ""}">${t.rows.map((row, i) => `<tr>${row.map((x) => (i ? `<td>${cited(x)}</td>` : `<th>${esc(x)}</th>`)).join("")}</tr>`).join("")}</table></div>`;
}
function chart(c) {
  return `<figure><h4>${esc(c.title)}</h4>${c.values.map((v, i) => `<div class="row"><span>${esc(c.labels[i])}</span><div class="grow"><div class="bar" style="width:${(100 * Math.abs(v)) / (Math.max(...c.values.map(Math.abs)) || 1)}%"></div></div>${v.toLocaleString()}</div>`).join("")}</figure>`;
}
export function report(j, previous) {
  const r = previous?.result ?? j.steps.report.result;
  const refs =
    previous?.references ??
    Object.assign(
      {},
      ...Object.values(j.steps).flatMap((s) =>
        (s.rounds || []).map((t) => t.citations),
      ),
    );
  const links = Object.entries(j.steps.news?.result || {})
    .filter(([url]) => /^https?:\/\//.test(url))
    .map(
      ([url, title], i) =>
        `<a href="${esc(url)}" title="${esc(title)}" target="_blank" rel="noreferrer">[来源 ${i + 1}]</a>`,
    )
    .join(" ");
  const cited = (text) =>
    esc(text).replace(/\[(news|[a-z]+:\d+)\]/g, (label, id) =>
      id === "news"
        ? links || label
        : refs[id]
          ? citation(refs[id], label)
          : label,
    );
  main.innerHTML = `<div class="reader"><aside><h3>报告目录</h3>${r.sections.map((s, i) => `<button data-index="${i}">${String(i + 1).padStart(2, "0")}　${esc(s.title)}</button>`).join("")}</aside><article>
 <div class="row toolbar"><a href="#task/${j.id}">研究过程</a><a href="#history/${esc(j.symbol)}">历史版本</a><button id="again">重新研究</button><select aria-label="下载报告" id="export"><option value="">下载报告</option>${["PDF", "Word", "HTML", "Markdown"].map((x, i) => `<option value="${["pdf", "docx", "html", "md"][i]}">${x}</option>`).join("")}</select></div>
 <div class="eyebrow">${mode(j)} · ${j.mock ? "仅供演示，非真实研究" : "投资研究"} ${previous ? badge("Partial", "刷新前的报告") : badge(j.status)}</div><h1>${esc(r.title)}</h1><p class="subtitle">${esc(r.subtitle)}</p>
 ${r.sections.map((s) => `<section><h2>${esc(s.title)}</h2><p>${cited(s.text)}</p>${s.tables.map((t) => table(t, cited)).join("")}${s.chart ? chart(s.chart) : ""}</section>`).join("")}</article></div>`;
  $("#again").onclick = () => redo(j);
  $("#export").onchange = (e) => {
    if (e.target.value)
      location.href = `/api/jobs/${j.id}/export/${e.target.value}${previous ? "?previous=true" : ""}`;
    e.target.value = "";
  };
  $("aside").onclick = (e) => {
    if (e.target.dataset.index)
      document
        .querySelectorAll("section")
        [e.target.dataset.index].scrollIntoView({ behavior: "smooth" });
  };
}
