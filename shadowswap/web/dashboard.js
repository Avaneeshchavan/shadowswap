const byId = id => document.getElementById(id);
const actions = ["read", "update", "insert", "delete"];
const lines = new Set(["p50", "p95", "peak"]);
const plot = byId("plot");
const graph = byId("graph");
const timeFormat = new Intl.DateTimeFormat("en-GB", { timeStyle: "medium" });
const clock = seconds => timeFormat.format(new Date(seconds * 1000));
const number = value => value.toLocaleString("en-US");
const ms = value => value.toFixed(2) + " ms";
const label = word => word[0].toUpperCase() + word.slice(1);
let data, paused = false, errorsOnly = false, windowSize = 60;
let selected = null, scale, requestId = 0;
const isDemo = new URLSearchParams(location.search).has("demo");
if (isDemo) {
  byId("migration").hidden = false;
  windowSize = 30;
  for (const button of byId("windows").children) {
    button.setAttribute("aria-pressed", Number(button.dataset.time) === windowSize);
  }
}

function renderMigration(demo) {
  if (!demo) return;
  byId("migration").hidden = false;
  byId("phase").textContent = demo.phase;
  byId("progress").max = demo.rows;
  byId("progress").value = demo.key;
  const stopped = demo.checkpoint ? ` · ${number(demo.extra)} writes while stopped` : "";
  byId("position").textContent = demo.verified
    ? `${number(demo.verified)} writes verified · ${demo.recovered} errors recovered${stopped}`
    : `Seed checkpoint   ${number(demo.key)} / ${number(demo.rows)}`;
  const button = byId("action");
  button.hidden = !demo.button;
  button.dataset.action = demo.button;
  button.textContent = demo.button === "kill" ? "Kill copier" : "Resume migration";
  button.disabled = false;
}

byId("action").onclick = async event => {
  const button = event.currentTarget;
  button.disabled = true;
  try {
    const response = await fetch("/api/demo/" + button.dataset.action, {
      method: "POST", headers: {"X-ShadowSwap": "demo"}
    });
    if (!response.ok) throw Error();
  } catch {
    byId("phase").textContent = "Could not send command. Checking migration status…";
  }
};

function draw() {
  const {clientWidth: width, clientHeight: height} = plot;
  const points = data?.series || [];
  if (!points.length) {
    scale = null;
    byId("tooltip").hidden = true;
    graph.innerHTML = '<text x="50%" y="50%" text-anchor="middle">Waiting for completed requests</text>';
    return;
  }
  const last = data.end, first = last - windowSize + 1;
  const high = Math.max(.1, ...points.map(p => Math.max(...[...lines].map(key => p[key]))));
  const unit = 10 ** Math.floor(Math.log10(high / 4));
  const step = [1, 2, 2.5, 5, 10].find(n => 4*n*unit >= high) * unit;
  const left = width < 480 ? 54 : 68, right = width - 16, bottom = height - 29;
  const x = t => left + (right-left) * (t-first)/(last-first);
  const y = v => bottom - (bottom-10)*v/(4*step);
  scale = {left, right, first, x};
  let svg = '<defs><linearGradient id="tint" x1="0" y1="0" x2="0" y2="1"><stop stop-color="#009880" stop-opacity=".14"/><stop offset="1" stop-color="#009880" stop-opacity=".01"/></linearGradient></defs>';
  for (let i=0; i<=4; i++) {
    const top = y(i*step);
    svg += `<path d="M${left} ${top} H${right}" stroke="#e5ebec" stroke-dasharray="3 3"/>
            <text x="${left-10}" y="${top+4}" text-anchor="end">${Number((i*step).toPrecision(3))} ms</text>`;
  }
  const ticks = width < 480 ? 3 : 7;
  for (let i=0; i<ticks; i++) {
    const t = first + Math.round((windowSize-1)*i/(ticks-1));
    const anchor = i === ticks-1 ? "end" : i === 0 ? "start" : "middle";
    svg += `<text x="${x(t)}" y="${height-3}" text-anchor="${anchor}">${clock(t)}</text>`;
  }

  // Split lines at missing seconds. A gap must never look like a fast request.
  const segments = [];
  for (const point of points) {
    if (segments.at(-1)?.at(-1).second !== point.second-1) segments.push([]);
    segments.at(-1).push(point);
  }
  for (const key of ["peak", "p95", "p50"]) {
    if (!lines.has(key)) continue;
    for (const segment of segments) {
      const start = segment[0], end = segment.at(-1);
      const path = segment.map((p,i) => `${i ? "L" : "M"}${x(p.second)} ${y(p[key])}`).join(" ");
      if (key === "p95") {
        svg += `<path d="${path} V${bottom} H${x(start.second)} Z" fill="url(#tint)"/>`;
      }
      svg += `<path d="${path}" fill="none" stroke="var(--${key})" stroke-width="${key === 'peak' ? 1.6 : 2.2}" stroke-linejoin="round" ${key === 'peak' ? 'stroke-dasharray="4 4"' : ''}/>`;
      svg += `<circle cx="${x(end.second)}" cy="${y(end[key])}" r="3" fill="var(--${key})"/>`;
    }
  }
  graph.innerHTML = svg + `<path id="cursor" stroke="#839694" stroke-dasharray="3 4" d="M0 5 V${bottom}" visibility="hidden"/>`;
  inspect(selected);
}

function inspect(t) {
  const tip = byId("tooltip"), cursor = byId("cursor");
  if (!cursor) return;
  selected = t;
  tip.hidden = t === null || t < scale.first;
  cursor.setAttribute("visibility", tip.hidden ? "hidden" : "visible");
  if (tip.hidden) return;
  const p = data.series.find(point => point.second === t);
  const x = scale.x(t);
  cursor.setAttribute("transform", `translate(${x},0)`);
  tip.textContent = clock(t) + (p ? ` · ${p.count} requests\np50    ${ms(p.p50)}\np95    ${ms(p.p95)}\nPeak  ${ms(p.peak)}` : "\nNo completions");
  tip.style.left = (x + tip.offsetWidth + 16 < plot.clientWidth ? x+12 : Math.max(0, x-tip.offsetWidth-12)) + "px";
}
plot.onpointermove = e => {
  if (!scale) return;
  const fraction = (e.clientX-plot.getBoundingClientRect().left-scale.left)/(scale.right-scale.left);
  inspect(scale.first + Math.round(Math.max(0, Math.min(1, fraction))*(windowSize-1)));
};
plot.onpointerleave = plot.onblur = () => inspect(null);
plot.onkeydown = e => {
  if (!scale) return;
  if (e.key === "Escape") inspect(null);
  if (!["ArrowLeft","ArrowRight"].includes(e.key)) return;
  e.preventDefault();
  const last = scale.first+windowSize-1;
  inspect(Math.max(scale.first,Math.min(last,(selected ?? last)+(e.key === "ArrowLeft" ? -1 : 1))));
};
new ResizeObserver(draw).observe(plot);

function renderTable() {
  const rows = (errorsOnly ? data?.failures : data?.recent) || [];
  const table = byId("requests");
  table.replaceChildren();
  if (!rows.length) {
    const empty = table.insertRow().insertCell();
    empty.colSpan = 6;
    empty.className = "empty";
    empty.textContent = errorsOnly ? "No database errors in this window" : "Waiting for requests";
  }
  for (const event of rows) {
    const row = table.insertRow();
    const values = [clock(event.started_at),label(event.action),event.worker ?? 1,
      event.order_id ?? "—",ms(event.latency_ms),event.sqlstate || label(event.status)];
    values.forEach(v => row.insertCell().textContent = v);
    const dot = document.createElement("i");
    dot.style.background = `var(--${event.action})`;
    row.cells[1].prepend(dot);
    row.cells[5].className = event.status === "ok" ? "ok" : "failed";
    if (event.error) row.cells[5].title = event.error;
  }
}

function status(text, style="") {
  byId("status").textContent = text;
  byId("status").className = style;
}

function render() {
  renderMigration(data?.demo);
  if (paused) status("Paused", "warning");
  else if (!data) status("Waiting");
  else if (data.idle) status("Recorded");
  else if (data.stalled >= 3) status("No completions for " + data.stalled + "s","warning");
  else status("Live", "live");
  const runLabel = data?.run.startsWith("baseline_")
    ? "Baseline " + data.run.split("_").at(-1) : "Run " + data?.run.slice(0,8);
  byId("run").textContent = data
    ? `${runLabel}   ·   Last completion ${clock(data.last)}`
    : isDemo ? "Preparing the ID migration demo…" : "Start traffic with python3 -m shadowswap.load";
  byId("table").textContent = data ? data.schema + ".orders" : "Local PostgreSQL";
  byId("workers").textContent = data ? data.workers + (data.workers === 1 ? " worker" : " workers") : "";
  for (const key of ["total","confirmed","p95","peak","errors","missing"]) {
    const el = byId(key);
    el.textContent = data?.[key] != null ? number(data[key]) : "—";
    if (data?.[key] != null && ["p95","peak"].includes(key)) {
      el.innerHTML = data[key].toFixed(2) + " <small>ms</small>";
    }
    el.classList.toggle("bad", ["errors","missing"].includes(key) && data?.[key]>0);
  }
  byId("stack").replaceChildren();
  byId("breakdown").replaceChildren();
  for (const action of actions) {
    const count = data?.mix[action] || 0, pct = data?.total ? count/data.total*100 : 0;
    if (count) {
      const bar = document.createElement("div");
      bar.style.cssText = `flex:${count};background:var(--${action})`;
      byId("stack").append(bar);
    }
    const row = document.createElement("div");
    row.className = "mixrow";
    row.innerHTML = `<i style="--color:var(--${action})"></i>${label(action)}s<span>${number(count)}</span><small>${pct.toFixed(1)}%</small>`;
    byId("breakdown").append(row);
  }
  renderTable();
  draw();
}

async function refresh() {
  if (paused) return;
  const id = ++requestId;
  try {
    const response = await fetch("/api/metrics?window="+windowSize, {cache:"no-store"});
    if (!response.ok) throw Error();
    const next = await response.json();
    if (id !== requestId || paused) return;
    data = next;
    byId("notice").hidden = true;
    render();
  } catch {
    if (id !== requestId || paused) return;
    status("Offline","warning");
    byId("notice").hidden = false;
    byId("notice").textContent = "The monitor is disconnected. Retrying…";
  }
}
byId("pause").onclick = () => {
  paused = !paused;
  byId("action").disabled = paused;
  byId("pause").querySelector("span").textContent = paused ? "Resume" : "Pause view";
  byId("pause").querySelector("path").setAttribute("d",paused?"M4 2L13 8L4 14Z":"M5 3v10M11 3v10");
  byId("windows").querySelectorAll("button").forEach(b => b.disabled = paused);
  if (paused) status("Paused","warning");
  else refresh();
};
byId("windows").onclick = e => {
  if (!e.target.dataset.time) return;
  windowSize = Number(e.target.dataset.time);
  selected = null;
  for (const button of e.currentTarget.children) button.setAttribute("aria-pressed", button === e.target);
  refresh();
};
byId("legend").onclick = e => {
  const key = e.target.dataset.line;
  if (!key || (lines.has(key) && lines.size === 1)) return;
  if (lines.has(key)) lines.delete(key);
  else lines.add(key);
  e.target.setAttribute("aria-pressed",lines.has(key));
  draw();
};
byId("filter").onclick = () => {
  errorsOnly = !errorsOnly;
  byId("filter").setAttribute("aria-pressed",errorsOnly);
  renderTable();
};
async function poll() {
  await refresh();
  setTimeout(poll,1000);
}
poll();
