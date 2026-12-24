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
  const height = Math.max(
    0,
    ...Object.values(positions).map(({ y }) => y + 50),
  );
  return `<div class="scroll"><div class="graph"><svg width="${width}" height="${height}" fill="none" stroke="currentColor" stroke-width="1.5">${paths.join("")}</svg>${nodes.join("")}</div></div>`;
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
  const colors = ["#f9c9b9", "#fce4d8", "#edf2f6", "#d0eee6", "#99daca"];
  const numbers = t.heatmap
    ? t.rows.map((row, i) =>
        row.map((cell, j) => {
          const text = String(cell)
            .replaceAll(",", "")
            .trim()
            .replace(/%$/, "")
            .trim();
          return i && j && text ? Number(text) : NaN;
        }),
      )
    : [];
  const values = numbers.flat().filter(Number.isFinite);
  const low = Math.min(...values),
    high = Math.max(...values);
  const rows = t.rows.map((row, i) => {
    const cells = row.map((x, j) => {
      if (!i) return `<th>${cited(x)}</th>`;
      const v = numbers[i]?.[j];
      if (!Number.isFinite(v)) return `<td>${cited(x)}</td>`;
      const color =
        colors[high > low ? Math.round(4 * ((v - low) / (high - low))) : 2];
      return `<td style="background:${color};color:#122d31">${cited(x)}</td>`;
    });
    return `<tr>${cells.join("")}</tr>`;
  });
  return `${t.title ? `<h4>${esc(t.title)}</h4>` : ""}<div class="scroll"><table class="${t.narrative ? "narrative" : ""}">${rows.join("")}</table></div>
    ${t.note ? `<p class="note">${cited(t.note)}</p>` : ""}
    ${t.after ? `<p>${cited(t.after)}</p>` : ""}`;
}
function chart(c) {
  const series = [c, ...(c.series ?? [])];
  const candles = c.kind === "candles",
    waterfall = c.kind === "waterfall";
  const n = c.labels.length;
  if (
    !n ||
    (candles && series.length !== 4) ||
    (waterfall && (series.length !== 1 || n < 2)) ||
    series.some(
      (s) => s.values.length !== n || !s.values.every(Number.isFinite),
    )
  )
    return "";
  const colors = [
    "#3361a9",
    "#c25221",
    "#2f8f73",
    "#895094",
    "#937000",
    "#397786",
  ];
  const totals = [0];
  if (waterfall) {
    for (const v of c.values.slice(0, -1)) totals.push(totals.at(-1) + v);
  }
  const values = waterfall
    ? [...totals, c.values.at(-1)]
    : series.flatMap((s) => s.values);
  const scale = Math.max(...values.map(Math.abs)) || 1;
  let low = Math.min(...values) / scale,
    high = Math.max(...values) / scale;
  if (low === high) {
    low = Math.min(0, low);
    high = Math.max(1, high);
  }
  const x = (i) =>
    candles || waterfall
      ? 110 + (550 * (i + 0.5)) / n
      : n === 1
        ? 385
        : 110 + (550 * i) / (n - 1);
  const y = (v) => 220 - (200 * (v - low)) / (high - low);
  const plot = [];
  for (let i = 0; i <= 4; i++) {
    const tick = low + ((high - low) * i) / 4;
    const label = (tick * scale).toLocaleString("en-US", {
      maximumSignificantDigits: 5,
    });
    plot.push(
      `<path d="M110 ${y(tick)}H660" stroke="#cedce3"/><text x="100" y="${y(tick) + 5}" text-anchor="end">${esc(label)}</text>`,
    );
  }
  if (low <= 0 && high >= 0)
    plot.push(`<path d="M110 ${y(0)}H660" stroke="#8397a8" stroke-width="2"/>`);
  const spacing = candles ? 52 : waterfall ? 76 : 110;
  const stride = n > 1 ? Math.ceil(spacing / (x(1) - x(0))) : 1;
  for (let i = n - 1; i >= 0; i -= stride) {
    const label = c.labels[i]
      .replace(/^(\d{4}-\d\d)-\d\d$/, "$1")
      .replace(/(.{6}).{2,}/u, "$1…");
    plot.push(
      `<text x="${x(i)}" y="250" text-anchor="middle">${esc(label)}</text>`,
    );
  }
  const names = series.map(
    (s, j) =>
      s.name ?? (candles ? ["收盘", "开盘", "最高", "最低"][j] : "数值"),
  );
  let legend = series.length > 1 ? names : [];
  if (candles || waterfall) {
    legend = candles
      ? ["收高于开", "收低于开", "平盘"]
      : ["增加", "减少", "总额"];
    const half = Math.min(42, (550 * 0.31) / n);
    c.values.forEach((v, i) => {
      const center = x(i);
      let start, end, color;
      if (candles) {
        start = series[1].values[i];
        end = v;
        color = start === end ? colors[2] : end > start ? colors[0] : colors[1];
        plot.push(
          `<path d="M${center} ${y(series[2].values[i] / scale)}V${y(series[3].values[i] / scale)}" stroke="${color}" stroke-width="2"/>`,
        );
      } else {
        const final = i === n - 1;
        start = final ? 0 : totals[i];
        end = final ? v : totals[i + 1];
        color = !i || final ? colors[2] : v < 0 ? colors[1] : colors[0];
        if (!final)
          plot.push(
            `<path d="M${center + half} ${y(end / scale)}H${x(i + 1) - half}" stroke="#8397a8"/>`,
          );
      }
      const tip = series
        .map((s, j) => `${names[j]}: ${s.values[i]}`)
        .join(" · ");
      const a = y(start / scale),
        b = y(end / scale);
      plot.push(
        `<rect x="${center - half}" y="${Math.min(a, b)}" width="${2 * half}" height="${Math.max(1.5, Math.abs(a - b))}" fill="${color}"><title>${esc(c.labels[i])} · ${esc(tip)}</title></rect>`,
      );
    });
  } else
    series.forEach((s, j) => {
      const color = colors[j % colors.length];
      const points = s.values.map((v, i) => `${x(i)},${y(v / scale)}`);
      plot.push(
        `<polyline points="${points.join(" ")}" stroke="${color}" fill="none" stroke-width="3" stroke-linejoin="round"/>`,
      );
      if (n <= 30)
        s.values.forEach((v, i) =>
          plot.push(
            `<circle cx="${x(i)}" cy="${y(v / scale)}" r="5" fill="${color}" stroke="white"><title>${esc(c.labels[i])} · ${esc(names[j])}: ${v}</title></circle>`,
          ),
        );
    });
  const key = legend
    .map(
      (name, j) =>
        `<span style="color:${colors[j % colors.length]}">━ ${esc(name)}</span>`,
    )
    .join("　");
  const rows = [
    ["项目", ...names],
    ...c.labels.map((label, i) => [label, ...series.map((s) => s.values[i])]),
  ];
  return `<figure><h4>${esc(c.title)}</h4>${key}<div class="scroll"><svg viewBox="0 0 720 266" role="img" aria-label="${esc(c.title)}">${plot.join("")}</svg></div><details><summary>查看图表数据</summary>${table({ rows, title: "" }, esc)}</details></figure>`;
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
    esc(text).replace(/\[(news|[a-z]+:\d+|\d+)\]/g, (label, id) => {
      if (id === "news") return links || label;
      const ref = refs[r.citations?.[id] ?? id];
      return `<sup>${ref ? citation(ref, label) : label}</sup>`;
    });
  const section = (s) => {
    const sources = s.title === "数据来源" || s.kicker?.includes("数据来源");
    const text =
      sources && r.headline
        ? s.text
            .split("\n")
            .map((line) => {
              const match = line.match(/^(.*) · (https?:\/\/[^\s<>"\\]+)$/i);
              if (!match || !URL.canParse?.(match[2])) return esc(line);
              const [, title, url] = match;
              return `${esc(title)} · ${citation({ title, url }, new URL(url).hostname)}`;
            })
            .join("\n")
        : cited(s.text);
    const subs = (s.subsections ?? [])
      .map(
        (sub) =>
          `<h3>${cited(sub.title)}</h3>${sub.text
            .split("\n")
            .filter((line) => line.trim())
            .map((line) => `<p>${cited(line)}</p>`)
            .join("")}`,
      )
      .join("");
    const tables = (s.tables ?? [])
      .map(
        (t) =>
          table(t, cited) +
          [t.chart, ...(t.charts ?? [])].filter(Boolean).map(chart).join(""),
      )
      .join("");
    return `<section class="${s.kicker ? "topic" : ""}${sources ? " sources" : ""}">
      ${s.kicker ? `<p class="kicker">${esc(s.kicker)}</p>` : ""}<h2>${esc(s.title)}</h2><p>${text}</p>${subs}
      ${tables}
      ${[s.chart, ...(s.charts ?? [])].filter(Boolean).map(chart).join("")}</section>`;
  };
  main.innerHTML = `<div class="reader"><aside><h3>报告目录</h3>${r.sections.map((s, i) => `<button data-index="${i}">${s.kicker ? esc(s.kicker) : `${String(i + 1).padStart(2, "0")}　${esc(s.title)}`}</button>`).join("")}</aside><article class="${r.headline ? "brief" : ""}">
 <div class="row toolbar"><a href="#task/${j.id}">研究过程</a><a href="#history/${esc(j.symbol)}">历史版本</a><button id="again">重新研究</button><select aria-label="下载报告" id="export"><option value="">下载报告</option>${["PDF", "Word", "HTML", "Markdown"].map((x, i) => `<option value="${["pdf", "docx", "html", "md"][i]}">${x}</option>`).join("")}</select></div>
 <div class="eyebrow">${mode(j)} · ${j.mock ? "仅供演示，非真实研究" : "投资研究"} ${previous ? badge("Partial", "刷新前的报告") : badge(j.status)}</div><h1>${esc(r.title)}</h1>
 ${r.headline ? `<p class="headline">${cited(r.headline)}</p>` : ""}<p class="subtitle">${esc(r.subtitle)}</p>
 ${r.sections.map(section).join("")}</article></div>`;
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
