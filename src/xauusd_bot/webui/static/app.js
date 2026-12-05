/* XAUUSD backtest terminal - vanilla ES2020, no build step, no dependencies.
 *
 * All numbers come from the local API; nothing here computes a trading metric.
 * The only arithmetic is presentation: formatting, and the drawdown series
 * (running peak of equity minus equity) drawn next to the engine's equity curve.
 */
"use strict";

const API = "/api";

const state = {
  bootstrap: null,
  displayTimezone: "Asia/Tehran",
  overview: null,
  runs: [],
  pollTimer: null,
  manual: { signature: null, review: null, token: null, submitting: false, errors: {} },
  history: { filters: { status: "", dataset: "", experimental: "", from: "", to: "" }, selected: new Set() },
  tradeTable: null,
};

/* ---------------------------------------------------------------- utils */

function h(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = value;
    else if (key.startsWith("on") && typeof value === "function") {
      node.addEventListener(key.slice(2).toLowerCase(), value);
    } else if (value === true) node.setAttribute(key, "");
    else node.setAttribute(key, String(value));
  }
  for (const child of children.flat(4)) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

const nf2 = new Intl.NumberFormat("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const nf0 = new Intl.NumberFormat("en-US", { maximumFractionDigits: 0 });

function isNum(value) {
  return typeof value === "number" && Number.isFinite(value);
}
function money(value) {
  if (!isNum(value)) return "N/A";
  return nf2.format(value);
}
function signedMoney(value) {
  if (!isNum(value)) return "N/A";
  const sign = value > 0 ? "+" : "";
  return sign + nf2.format(value);
}
function num(value) {
  if (!isNum(value)) return "N/A";
  return nf0.format(value);
}
function dec(value, digits = 2) {
  if (!isNum(value)) return "N/A";
  return value.toFixed(digits);
}
function ratioPct(value) {
  if (!isNum(value)) return "N/A";
  return (value * 100).toFixed(2) + "%";
}
function pnlClass(value) {
  if (!isNum(value)) return "";
  if (value > 0) return "pos";
  if (value < 0) return "neg";
  return "";
}
function displayTime(iso) {
  if (!iso) return "N/A";
  const raw = String(iso).trim();
  const normalized = raw.includes("T") ? raw : raw.replace(" ", "T");
  const hasZone = /(?:Z|[+-]\d{2}:?\d{2})$/i.test(normalized);
  const date = new Date(hasZone ? normalized : `${normalized}Z`);
  if (Number.isNaN(date.getTime())) return raw;
  const parts = new Intl.DateTimeFormat("en-CA", {
    timeZone: state.displayTimezone || "Asia/Tehran",
    year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", second: "2-digit",
    hourCycle: "h23",
  }).formatToParts(date);
  const fields = Object.fromEntries(parts.map((part) => [part.type, part.value]));
  return `${fields.year}-${fields.month}-${fields.day} ${fields.hour}:${fields.minute}:${fields.second}`;
}
function shortTime(iso) {
  if (!iso) return "N/A";
  return `${displayTime(iso)} ${state.displayTimezone || "Asia/Tehran"}`;
}
function dayOf(iso) {
  return iso ? String(iso).slice(0, 10) : "";
}
function datasetLabel(value) {
  // History rows carry the file name, run details carry the scanned metadata.
  if (typeof value === "string") return value;
  if (value && typeof value === "object" && value.name) return String(value.name);
  return "N/A";
}

async function getJSON(path) {
  const response = await fetch(path, { headers: { Accept: "application/json" } });
  if (!response.ok) throw await asError(response);
  return response.json();
}

async function postJSON(path, body) {
  const response = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json", Accept: "application/json" },
    body: JSON.stringify(body),
  });
  if (!response.ok) throw await asError(response);
  return response.json();
}

async function asError(response) {
  let payload = null;
  try {
    payload = await response.json();
  } catch (error) {
    payload = null;
  }
  const info = (payload && payload.error) || {};
  const err = new Error(info.message || `request failed (${response.status})`);
  err.status = response.status;
  err.code = info.code || "error";
  err.fields = info.fields || null;
  err.payload = payload;
  return err;
}

function toast(message, isError = false) {
  const node = document.getElementById("toast");
  node.textContent = message;
  node.className = "toast" + (isError ? " error" : "");
  node.hidden = false;
  clearTimeout(toast._timer);
  toast._timer = setTimeout(() => {
    node.hidden = true;
  }, 5200);
}

function showBanner(message, kind = "error") {
  const node = document.getElementById("banner");
  if (!message) {
    node.hidden = true;
    return;
  }
  node.textContent = message;
  node.className = "banner" + (kind === "info" ? " info" : "");
  node.hidden = false;
}

function statusBadge(status) {
  const known = ["COMPLETED", "RUNNING", "QUEUED", "CREATED", "ABORTED", "FAILED", "ABANDONED", "INCOMPLETE", "CORRUPTED"];
  const label = known.includes(status) ? status : status || "UNKNOWN";
  return h("span", { class: "badge " + label, text: label });
}

/* The analysis artifact has its own outcome, separate from the trading run's
   status: a COMPLETED run can carry an INVALID or DEGRADED analysis. */
const ANALYSIS_STATUS_LABELS = {
  COMPLETED: { text: "analysis valid", tone: "COMPLETED" },
  DEGRADED: { text: "analysis degraded", tone: "ABORTED" },
  INVALID: { text: "analysis invalid data", tone: "FAILED" },
  UNAVAILABLE: { text: "analysis unavailable", tone: "ABANDONED" },
  FAILED: { text: "analysis failed", tone: "FAILED" },
};

function analysisStatusBadge(status) {
  if (!status) return null;
  const entry = ANALYSIS_STATUS_LABELS[status] || { text: `analysis ${String(status).toLowerCase()}`, tone: "INCOMPLETE" };
  return h("span", { class: "badge " + entry.tone, text: entry.text });
}

function analysisStatusSuffix(status) {
  if (!status || status === "COMPLETED") return "";
  if (status === "INVALID") return " (invalid data)";
  if (status === "DEGRADED") return " (degraded)";
  return ` (${String(status).toLowerCase()})`;
}

function loadingRow(label = "Loading…") {
  return h("div", { class: "loading" }, h("span", { class: "spinner" }), label);
}

function emptyState(title, message, actionLabel, actionHref) {
  return h(
    "div",
    { class: "empty" },
    h("strong", { text: title }),
    h("p", { text: message }),
    actionLabel ? h("a", { class: "btn btn-primary", href: actionHref, text: actionLabel }) : null
  );
}

function sectionCard(title, hint, ...content) {
  return h(
    "section",
    { class: "card" },
    h("div", { class: "card-head" }, h("h2", { text: title }), hint ? h("span", { class: "hint", text: hint }) : null),
    ...content
  );
}

function statCard(label, value, note, cls) {
  return h(
    "div",
    { class: "card stat" },
    h("span", { class: "stat-label", text: label }),
    h("span", { class: "stat-value " + (cls || ""), text: value }),
    note ? h("span", { class: "stat-note", text: note }) : null
  );
}

/* --------------------------------------------------------------- tables */

function sortRows(rows, key, direction, accessors) {
  const read = (row) => {
    const getter = accessors && accessors[key];
    if (getter) return getter(row);
    const value = row[key];
    return value === null || value === undefined ? "" : value;
  };
  const factor = direction === "asc" ? 1 : -1;
  return [...rows].sort((a, b) => {
    const left = read(a);
    const right = read(b);
    if (isNum(left) && isNum(right)) return (left - right) * factor;
    return String(left).localeCompare(String(right)) * factor;
  });
}

function dataTable(columns, rows, options = {}) {
  let sortKey = options.sortKey || null;
  let sortDir = options.sortDir || "desc";
  const body = h("tbody");

  const render = () => {
    body.replaceChildren();
    const ordered = sortKey ? sortRows(rows, sortKey, sortDir, options.accessors) : rows;
    if (!ordered.length) {
      body.append(h("tr", {}, h("td", { colspan: columns.length, class: "dim", text: options.emptyText || "No rows." })));
    }
    for (const row of ordered) {
      const tr = h("tr");
      for (const column of columns) {
        const value = column.render ? column.render(row) : row[column.key];
        if (value instanceof Node) {
          tr.append(h("td", { class: column.cls || "" }, value));
        } else {
          tr.append(h("td", { class: [column.cls || "", column.num ? "num" : ""].join(" ").trim(), text: value === null || value === undefined ? "N/A" : String(value) }));
        }
      }
      body.append(tr);
    }
    if (options.onRender) options.onRender(ordered);
  };

  const head = h("tr");
  for (const column of columns) {
    const sortable = column.sortable !== false && column.key;
    const arrow = sortKey === column.key ? h("span", { class: "arrow", text: sortDir === "asc" ? "▲" : "▼" }) : null;
    head.append(
      h(
        "th",
        {
          class: [column.num ? "num" : "", sortable ? "" : "no-sort"].join(" ").trim(),
          onclick: sortable
            ? () => {
                if (sortKey === column.key) sortDir = sortDir === "asc" ? "desc" : "asc";
                else {
                  sortKey = column.key;
                  sortDir = column.num ? "desc" : "asc";
                }
                render();
              }
            : null,
        },
        column.label,
        arrow
      )
    );
  }

  render();
  return h("div", { class: "table-wrap" }, h("table", {}, h("thead", {}, head), body));
}

/* --------------------------------------------------------------- charts */

const NS = "http://www.w3.org/2000/svg";
function svg(tag, attrs) {
  const node = document.createElementNS(NS, tag);
  for (const [key, value] of Object.entries(attrs || {})) node.setAttribute(key, String(value));
  return node;
}

function downsample(points, limit = 900) {
  if (points.length <= limit) return points;
  const step = points.length / limit;
  const out = [];
  for (let i = 0; i < limit; i += 1) out.push(points[Math.floor(i * step)]);
  out.push(points[points.length - 1]);
  return out;
}

function lineChart({ values, color = "line", area = "area", height = 190, width = 900, includeZero = false }) {
  const chart = svg("svg", { class: "chart", viewBox: `0 0 ${width} ${height}`, preserveAspectRatio: "none", role: "img" });
  if (!values.length) return chart;
  const points = downsample(values);
  let min = Math.min(...points);
  let max = Math.max(...points);
  if (includeZero) {
    min = Math.min(min, 0);
    max = Math.max(max, 0);
  }
  if (min === max) {
    min -= 1;
    max += 1;
  }
  const padL = 62;
  const padR = 8;
  const padT = 10;
  const padB = 20;
  const innerW = width - padL - padR;
  const innerH = height - padT - padB;
  const x = (index) => padL + (points.length === 1 ? innerW / 2 : (index / (points.length - 1)) * innerW);
  const y = (value) => padT + innerH - ((value - min) / (max - min)) * innerH;

  for (let i = 0; i <= 4; i += 1) {
    const value = min + ((max - min) * i) / 4;
    const yy = y(value);
    chart.append(svg("line", { class: "grid-line", x1: padL, x2: width - padR, y1: yy, y2: yy }));
    const label = svg("text", { x: padL - 8, y: yy + 3, "text-anchor": "end" });
    label.textContent = Math.abs(value) >= 1000 ? nf0.format(value) : value.toFixed(2);
    chart.append(label);
  }

  let path = "";
  points.forEach((value, index) => {
    path += `${index === 0 ? "M" : "L"}${x(index).toFixed(2)},${y(value).toFixed(2)}`;
  });
  if (area && points.length > 1) {
    chart.append(
      svg("path", {
        class: area,
        d: `${path}L${x(points.length - 1).toFixed(2)},${(padT + innerH).toFixed(2)}L${padL},${(padT + innerH).toFixed(2)}Z`,
      })
    );
  }
  if (points.length > 1) chart.append(svg("path", { class: color, d: path }));
  else chart.append(svg("circle", { cx: x(0), cy: y(points[0]), r: 2.5, fill: "currentColor" }));
  return chart;
}

function barChart(bars, { height = 190, width = 900, colored = true } = {}) {
  const chart = svg("svg", { class: "chart", viewBox: `0 0 ${width} ${height}`, preserveAspectRatio: "none", role: "img" });
  if (!bars.length) return chart;
  const values = bars.map((bar) => bar.value);
  let min = Math.min(0, ...values);
  let max = Math.max(0, ...values);
  if (min === max) max = min + 1;
  const padL = 62;
  const padR = 8;
  const padT = 10;
  const padB = 26;
  const innerW = width - padL - padR;
  const innerH = height - padT - padB;
  const zeroY = padT + innerH - ((0 - min) / (max - min)) * innerH;
  const slot = innerW / bars.length;
  const barWidth = Math.max(2, Math.min(48, slot * 0.62));

  for (let i = 0; i <= 4; i += 1) {
    const value = min + ((max - min) * i) / 4;
    const yy = padT + innerH - ((value - min) / (max - min)) * innerH;
    chart.append(svg("line", { class: "grid-line", x1: padL, x2: width - padR, y1: yy, y2: yy }));
    const label = svg("text", { x: padL - 8, y: yy + 3, "text-anchor": "end" });
    label.textContent = Math.abs(value) >= 1000 ? nf0.format(value) : value.toFixed(1);
    chart.append(label);
  }

  bars.forEach((bar, index) => {
    const cx = padL + slot * (index + 0.5);
    const top = padT + innerH - ((Math.max(bar.value, 0) - min) / (max - min)) * innerH;
    const bottom = padT + innerH - ((Math.min(bar.value, 0) - min) / (max - min)) * innerH;
    const cls = colored ? (bar.value >= 0 ? "bar-pos" : "bar-neg") : bar.cls || "bar-buy";
    chart.append(
      svg("rect", {
        class: cls,
        x: cx - barWidth / 2,
        y: top,
        width: barWidth,
        height: Math.max(1, bottom - top),
        rx: 1.5,
      })
    );
    if (bar.label && bars.length <= 24) {
      const label = svg("text", { x: cx, y: height - 8, "text-anchor": "middle" });
      label.textContent = bar.label;
      chart.append(label);
    }
  });
  chart.append(svg("line", { class: "axis-line", x1: padL, x2: width - padR, y1: zeroY, y2: zeroY }));
  return chart;
}

/* ---------------------------------------------------------------- router */

const ROUTES = {
  dashboard: { title: "Dashboard", subtitle: "Overview of stored backtest runs", render: renderDashboard },
  new: { title: "Manual Backtest", subtitle: "Configure and launch a run yourself", render: renderManual },
  history: { title: "History", subtitle: "Every run stored on this machine", render: renderHistory },
  compare: { title: "Compare", subtitle: "Side-by-side runs — nothing is ranked", render: renderCompare },
  broker: { title: "Broker Simulation", subtitle: "Editable hypothetical broker assumptions for backtests only", render: renderBroker },
  about: { title: "Settings & About", subtitle: "Read-only configuration and limitations", render: renderAbout },
};

function parseHash() {
  const raw = window.location.hash.replace(/^#\/?/, "");
  const [path, query] = raw.split("?");
  const parts = path.split("/").filter(Boolean);
  const params = new URLSearchParams(query || "");
  return { name: parts[0] || "dashboard", parts, params };
}

function stopPolling() {
  if (state.pollTimer) {
    clearInterval(state.pollTimer);
    state.pollTimer = null;
  }
}

async function route() {
  stopPolling();
  showBanner(null);
  const current = parseHash();
  const view = document.getElementById("view");
  const title = document.getElementById("page-title");
  const subtitle = document.getElementById("page-subtitle");

  document.querySelectorAll(".nav-item").forEach((item) => {
    item.classList.toggle("active", item.dataset.route === current.name || (current.name === "run" && item.dataset.route === "history"));
  });

  view.replaceChildren(loadingRow());
  try {
    if (current.name === "run" && current.parts[1]) {
      title.textContent = "Run result";
      subtitle.textContent = current.parts[1];
      await renderRunDetail(view, current.parts[1]);
      return;
    }
    const routeDef = ROUTES[current.name] || ROUTES.dashboard;
    title.textContent = routeDef.title;
    subtitle.textContent = routeDef.subtitle;
    await routeDef.render(view, current);
  } catch (error) {
    view.replaceChildren(
      emptyState("This view could not be loaded", error.message || "Unknown error", "Retry", window.location.hash || "#/dashboard")
    );
    if (error.message) toast(error.message, true);
  }
}

/* ------------------------------------------------------------- dashboard */

async function renderDashboard(view) {
  const [overview, bootstrap] = await Promise.all([getJSON(`${API}/overview`), ensureBootstrap()]);
  state.overview = overview;
  const totals = overview.totals || {};
  view.replaceChildren();

  const cards = h(
    "div",
    { class: "grid grid-4" },
    statCard("Total runs", num(totals.total)),
    statCard("Completed", num(totals.completed), "produced metrics"),
    statCard("Failed", num(totals.failed), "engine or data error"),
    statCard("Aborted", num(totals.aborted), "refresh cancel failure")
  );

  const tradeCards = h(
    "div",
    { class: "grid grid-4" },
    statCard("Closed BUY trades", num(totals.buy_trades), "from the trade log"),
    statCard("Closed SELL trades", num(totals.sell_trades), "from the trade log"),
    statCard("Net P/L (completed)", totals.net_profit === null ? "N/A" : signedMoney(totals.net_profit), "sum of completed runs", pnlClass(totals.net_profit)),
    statCard(
      "Latest run",
      overview.latest ? overview.latest.status : "—",
      overview.latest ? shortTime(overview.latest.created_at) : "no runs yet",
      overview.latest && overview.latest.status === "COMPLETED" ? "pos" : ""
    )
  );

  const latest = overview.latest;
  const latestCard = latest
    ? h(
        "div",
        { class: "card" },
        h("div", { class: "card-head" }, h("h2", { text: "Latest run" }), statusBadge(latest.status)),
        h(
          "dl",
          { class: "kv" },
          h("dt", { text: "Run id" }),
          h("dd", {}, h("a", { href: `#/run/${latest.run_id}`, text: latest.run_id })),
          h("dt", { text: "Dataset" }),
          h("dd", { text: latest.dataset || "N/A" }),
          h("dt", { text: "Range" }),
          h("dd", { text: latest.date_range ? `${latest.date_range.start} → ${latest.date_range.end}` : "N/A" }),
          h("dt", { text: "SL / TP ($)" }),
          h("dd", { text: `${money(latest.stop_loss)} / ${money(latest.take_profit)}` }),
          h("dt", { text: "Confluence" }),
          h("dd", {
            text: latest.confluence
              ? `${dec(latest.confluence.tolerance_pips, 1)} pips · auto entry`
              : "N/A",
          }),
          h("dt", { text: "Closed BUY / SELL" }),
          h("dd", { text: `${num(latest.buy_trades)} / ${num(latest.sell_trades)}` }),
          h("dt", { text: "Net P/L" }),
          h("dd", { class: pnlClass(latest.net_profit), text: latest.net_profit === null ? "N/A" : signedMoney(latest.net_profit) })
        )
      )
    : emptyState("No runs yet", "Launch your first manual backtest to populate the dashboard.", "Configure a backtest", "#/new");

  view.append(
    cards,
    h("div", { class: "stack mt-14" }, tradeCards),
    h(
      "div",
      { class: "grid grid-2-1 mt-14" },
      sectionCard(
        "Recent runs",
        overview.recent && overview.recent.length ? `${overview.recent.length} shown` : "",
        overview.recent && overview.recent.length
          ? dataTable(
              [
                { key: "run_id", label: "Run id", render: (row) => h("a", { href: `#/run/${row.run_id}`, class: "mono", text: row.run_id }) },
                { key: "created_at", label: "Created", render: (row) => shortTime(row.created_at) },
                { key: "status", label: "Status", sortable: false, render: (row) => statusBadge(row.status) },
                { key: "dataset", label: "Dataset" },
                { key: "range", label: "Range", sortable: false, accessors: { range: (row) => (row.date_range ? row.date_range.start : "") }, render: (row) => (row.date_range ? `${row.date_range.start} → ${row.date_range.end}` : "N/A") },
                { key: "stop_loss", label: "SL $", num: true, render: (row) => money(row.stop_loss) },
                { key: "take_profit", label: "TP $", num: true, render: (row) => money(row.take_profit) },
                { key: "buy_trades", label: "BUY", num: true, render: (row) => num(row.buy_trades) },
                { key: "sell_trades", label: "SELL", num: true, render: (row) => num(row.sell_trades) },
                { key: "net_profit", label: "Net P/L", num: true, render: (row) => h("span", { class: pnlClass(row.net_profit), text: row.net_profit === null ? "N/A" : signedMoney(row.net_profit) }) },
              ],
              overview.recent,
              { sortKey: "created_at", sortDir: "desc" }
            )
          : emptyState("Nothing stored yet", "Runs appear here as soon as you complete one.", "New backtest", "#/new")
      ),
      sectionCard(
        "How counts work",
        "",
        h("p", { class: "small muted", text: overview.trade_count_definition }),
        h(
          "ul",
          { class: "list mt-8" },
          h("li", { text: "BUY/SELL counts come from the engine's closed-trade list, grouped by trade side." }),
          h("li", { text: "Pending orders, candidates, evaluations and order events are never counted." }),
          h("li", { text: "Aborted runs report only the closed trades that exist before the stop." }),
          h("li", { text: `Unresolved confluence values stay unset until you supply them: ${bootstrap.confluence.confluence_tolerance_pips === null ? "tolerance unset" : ""}` })
        ),
        h("p", { class: "note mt-14", text: "Every run launched here is experimental. These are not official validated strategy results." })
      )
    )
  );
}

/* ---------------------------------------------------------------- manual */

async function ensureBootstrap() {
  if (!state.bootstrap) {
    state.bootstrap = await getJSON(`${API}/bootstrap`);
    state.displayTimezone = state.bootstrap.display_timezone || "Asia/Tehran";
  }
  return state.bootstrap;
}

function datasetRange(dataset) {
  // Date-only inputs are Tehran calendar dates. The API also returns UTC
  // timestamps, so use the display-zone dates rather than slicing UTC strings.
  const first = dataset.first_timestamp
    ? displayTime(dataset.first_timestamp).slice(0, 10)
    : (dataset.first_date || "");
  const last = dataset.last_timestamp
    ? displayTime(dataset.last_timestamp).slice(0, 10)
    : (dataset.last_date || "");
  return { first, last };
}

async function renderManual(view) {
  const bootstrap = await ensureBootstrap();
  view.replaceChildren();
  state.manual.errors = {};
  state.manual.review = null;
  state.manual.signature = null;

  if (bootstrap.busy) {
    view.append(
      h(
        "div",
        { class: "note danger" },
        "A backtest is currently running. Only one run may execute at a time — ",
        h("a", { href: `#/run/${bootstrap.busy.run_id}`, text: `open ${bootstrap.busy.run_id}` }),
        " to watch it."
      )
    );
  }

  const datasets = bootstrap.datasets || [];
  if (!datasets.length) {
    view.append(
      emptyState(
        "No supported dataset found",
        "The execution selector only offers Bid/Ask M15 feeds (12 columns) in the project root or data/ folder. Monthly and Weekly lines are read separately from the configured native 1M and 1W files; H4 is inactive."
      )
    );
    return;
  }
  const primary = datasets.find((item) => item.name === bootstrap.primary_dataset) || datasets[0];

  const slInput = h("input", {
    id: "sl",
    type: "number",
    step: "0.01",
    min: "0.01",
    value: bootstrap.stop_loss.dollars.toFixed(2),
    inputmode: "decimal",
  });
  const tpInput = h("input", {
    id: "tp",
    type: "number",
    step: "0.01",
    min: "0.01",
    value: bootstrap.take_profit.dollars.toFixed(2),
    inputmode: "decimal",
  });
  const tolerance = h("input", {
    id: "tolerance",
    type: "number",
    step: "0.1",
    min: "0.1",
    placeholder: "unresolved — you decide",
  });
  // Entry reference and credit ownership are now automatic (first-touch /
  // zone-wide). No manual controls are rendered.
  const reference = { value: "" };
  const ownership = { value: "" };
  const label = h("input", { id: "label", type: "text", maxlength: "120", placeholder: "optional note, e.g. wide-stop check" });
  const datasetSelect = h(
    "select",
    { id: "dataset" },
    ...datasets.map((item) =>
      h("option", {
        value: item.name,
        selected: item.name === primary.name ? true : null,
        text: `${item.name} — ${num(item.bars)} bars — ${item.first_date} → ${item.last_date}`,
      })
    )
  );
  const range = datasetRange(primary);
  const startInput = h("input", { id: "start", type: "date", value: range.first, min: range.first, max: range.last });
  const endInput = h("input", { id: "end", type: "date", value: range.last, min: range.first, max: range.last });

  const datasetSplitWarning = h("div", { class: "note", hidden: true });

  function refreshDatasetSplitWarning() {
    const chosen = datasets.find((item) => item.name === datasetSelect.value);
    const oosEnd = bootstrap.periods && bootstrap.periods.out_of_sample ? bootstrap.periods.out_of_sample[1] : null;
    if (!chosen || !chosen.last_date || !oosEnd) {
      datasetSplitWarning.hidden = true;
      datasetSplitWarning.textContent = "";
      return;
    }
    if (chosen.last_date > oosEnd) {
      datasetSplitWarning.hidden = false;
      datasetSplitWarning.textContent =
        `Dataset availability extends beyond the configured Out of Sample end date: ` +
        `configured OOS end is ${oosEnd}, latest available bar is ${chosen.last_date}. ` +
        `Bars after ${oosEnd} are outside the current defined OOS window; they may be selected ` +
        `manually for an individual run, but they are not part of the approved OOS split. ` +
        `Development and validation boundaries are unchanged.`;
    } else {
      datasetSplitWarning.hidden = true;
      datasetSplitWarning.textContent = "";
    }
  }

  const formHost = h("div");
  const reviewHost = h("div", { class: "stack" });
  clearManualErrors();

  function clearManualErrors() {
    document.querySelectorAll?.(".field-error").forEach((node) => node.remove());
    document.querySelectorAll?.("input.invalid, select.invalid").forEach((node) => node.classList.remove("invalid"));
  }

  function showManualErrors(fields) {
    clearManualErrors();
    const mapping = {
      dataset: datasetSelect,
      start: startInput,
      end: endInput,
      stop_loss: slInput,
      take_profit: tpInput,
      confluence_tolerance_pips: tolerance,
      label,
    };
    let first = null;
    for (const [field, message] of Object.entries(fields || {})) {
      const target = mapping[field];
      if (!target) {
        toast(message, true);
        continue;
      }
      target.classList.add("invalid");
      const errorNode = h("span", { class: "field-error", text: message });
      target.parentElement?.append(errorNode);
      if (!first) first = target;
    }
    if (first) first.focus();
  }

  function payload() {
    return {
      dataset: datasetSelect.value,
      start: startInput.value,
      end: endInput.value,
      stop_loss: slInput.value === "" ? null : Number(slInput.value),
      take_profit: tpInput.value === "" ? null : Number(tpInput.value),
      confluence_tolerance_pips: tolerance.value === "" ? null : Number(tolerance.value),

      label: label.value || "",
    };
  }

  function signatureOf(body) {
    return JSON.stringify(body);
  }

  const runButton = h("button", { class: "btn btn-primary", type: "button", disabled: true }, "Run Backtest");
  const reviewButton = h("button", { class: "btn", type: "button" }, "Review configuration");
  const runDisabledReason = h("span", { class: "field-help", text: "Review the configuration before running." });
  function setRunDisabled(reason) {
    runButton.disabled = true;
    runDisabledReason.textContent = reason || "";
  }
  function setRunEnabled() {
    runButton.disabled = false;
    runDisabledReason.textContent = "";
  }

  reviewButton.addEventListener("click", async () => {
    showManualErrors({});
    const body = payload();
    try {
      const result = await postJSON(`${API}/preview`, body);
      state.manual.review = result.review;
      state.manual.signature = signatureOf(body);
      state.manual.token = crypto.randomUUID ? crypto.randomUUID() : String(Date.now()) + Math.random().toString(16).slice(2);
      setRunEnabled();
      renderReview(reviewHost, result.review, runButton, reviewButton);
    } catch (error) {
      state.manual.review = null;
      state.manual.signature = null;
      setRunDisabled("Fix the highlighted fields, then review again.");
      reviewHost.replaceChildren();
      if (error.fields) showManualErrors(error.fields);
      else toast(error.message, true);
      showBanner(
        error.fields
          ? "Some values are missing or invalid: " + Object.values(error.fields).join(" ")
          : error.message
      );
    }
  });

  runButton.addEventListener("click", async () => {
    if (state.manual.submitting) return;
    const body = payload();
    if (!state.manual.review || signatureOf(body) !== state.manual.signature) {
      toast("Review the configuration again after changing a field.", true);
      setRunDisabled("Configuration changed; review again.");
      return;
    }
    state.manual.submitting = true;
    setRunDisabled("Submitting…");
    runButton.textContent = "Starting…";
    try {
      const result = await postJSON(`${API}/runs`, { ...body, client_token: state.manual.token });
      window.location.hash = `#/run/${result.run.run_id}`;
    } catch (error) {
      if (error.status === 409) {
        const activeId = error.payload?.error?.active_run_id;
        showBanner("A backtest is already running." + (activeId ? ` Open ${activeId} to follow it.` : ""));
      } else if (error.fields) {
        showManualErrors(error.fields);
        showBanner("The run was rejected: " + Object.values(error.fields).join(" "));
      } else {
        showBanner(error.message);
      }
      setRunEnabled();
      runButton.textContent = "Run Backtest";
      state.manual.submitting = false;
    }
  });

  function invalidate() {
    if (state.manual.signature && signatureOf(payload()) !== state.manual.signature) {
      setRunDisabled("Configuration changed; review again.");
      reviewHost.replaceChildren(
        h("p", { class: "note", text: "The configuration changed. Review it again before running." })
      );
    }
  }

  [datasetSelect, startInput, endInput, slInput, tpInput, tolerance, label].forEach((input) => {
    input.addEventListener("input", invalidate);
    input.addEventListener("change", invalidate);
  });

  datasetSelect.addEventListener("change", () => {
    const chosen = datasets.find((item) => item.name === datasetSelect.value);
    if (!chosen) return;
    const bounds = datasetRange(chosen);
    startInput.value = bounds.first;
    endInput.value = bounds.last;
    startInput.min = bounds.first;
    startInput.max = bounds.last;
    endInput.min = bounds.first;
    endInput.max = bounds.last;
    invalidate();
  });

  const datasetHint = h("span", { class: "field-help" });
  function refreshDatasetHint() {
    const chosen = datasets.find((item) => item.name === datasetSelect.value);
    datasetHint.textContent = chosen
      ? `Bars ${num(chosen.bars)} · ${displayTime(chosen.first_timestamp)} → ${displayTime(chosen.last_timestamp)} · ${chosen.timezone} · ${chosen.price_series} prices`
      : "";
  }
  datasetSelect.addEventListener("change", refreshDatasetHint);
  refreshDatasetHint();
  datasetSelect.addEventListener("change", refreshDatasetSplitWarning);
  refreshDatasetSplitWarning();

  const form = h(
    "div",
    { class: "card pad-lg" },
    h("div", { class: "card-head" }, h("h2", { text: "1 · Configuration" }), h("span", { class: "hint", text: "nothing runs until you press Run" })),
    h(
      "div",
      { class: "form-grid" },
      h("div", { class: "field full" }, h("label", { for: "dataset", text: "Dataset" }), datasetSelect, datasetHint),
      h("div", { class: "field" }, h("label", { for: "start", text: "Start date" }), startInput, h("span", { class: "field-help", text: `inclusive, ${bootstrap.display_timezone || "Asia/Tehran"} calendar date` })),
      h("div", { class: "field" }, h("label", { for: "end", text: "End date" }), endInput, h("span", { class: "field-help", text: `inclusive through local 23:59:59 (${bootstrap.display_timezone || "Asia/Tehran"})` })),
      h(
        "div",
        { class: "field" },
        h("label", { for: "sl", text: "Stop loss (USD)" }),
        slInput,
        h("span", { class: "field-help", text: `1 pip = $${bootstrap.pip_value.toFixed(2)} · ${money(bootstrap.stop_loss.dollars)} ≈ ${dec(bootstrap.stop_loss.pips, 0)} pips` })
      ),
      h(
        "div",
        { class: "field" },
        h("label", { for: "tp", text: "Take profit (USD)" }),
        tpInput,
        h("span", { class: "field-help", text: `1 pip = $${bootstrap.pip_value.toFixed(2)} · ${money(bootstrap.take_profit.dollars)} ≈ ${dec(bootstrap.take_profit.pips, 0)} pips` })
      ),
      h("div", { class: "field" }, h("label", { for: "label", text: "Label (optional)" }), label)
    ),
    h(
      "div",
      { class: "mt-14" },
      h("p", { class: "note", text: "These settings are experimental and have not been approved as official strategy parameters. Changing them does not modify the official strategy configuration." }),
      h("h3", { class: "section-title mt-14", text: "2 · Confluence decisions (required, currently unresolved)" }),
      h("p", { class: "small muted", text: "Only confluence tolerance remains unresolved. It applies to this run only; Entry Reference and Credit Ownership are automatic strategy rules." }),
      h(
        "div",
        { class: "form-grid mt-8" },
        h("div", { class: "field" }, h("label", { for: "tolerance", text: "Confluence tolerance (pips)" }), tolerance, h("span", { class: "field-help", text: "line-to-line distance, not a zone width" }))
      ),
      h("p", { class: "small muted mt-8" }, "Entry reference and credit ownership are now automatic: BUY selects the highest-priced eligible line, SELL selects the lowest-priced eligible line, and an actual fill consumes both lines' same-direction credits.")
    ),
    h("div", { class: "form-actions" }, reviewButton, runButton, h("span", { class: "small muted", text: "Reviewing does not execute anything." })),
    h("p", { class: "field-help mt-8", text: "" }, runDisabledReason),
    datasetSplitWarning
  );

  view.append(
    h(
      "div",
      { class: "grid grid-2-1" },
      form,
      h(
        "div",
        { class: "stack" },
        sectionCard("Read-only baseline", "from config/default.yaml", h(
          "dl",
          { class: "kv" },
          h("dt", { text: "Instrument" }),
          h("dd", { text: bootstrap.instrument }),
          h("dt", { text: "Account" }),
          h("dd", { text: money(bootstrap.account.initial_balance) }),
          h("dt", { text: "Lot size" }),
          h("dd", { text: dec(bootstrap.account.lot_size, 2) }),
          h("dt", { text: "Spread" }),
          h("dd", { text: bootstrap.costs.spread_price === null ? "not modelled" : money(bootstrap.costs.spread_price) }),
          h("dt", { text: "Commission" }),
          h("dd", { text: bootstrap.costs.commission_modelled ? "modelled" : "not modelled" }),
          h("dt", { text: "Slippage" }),
          h("dd", { text: bootstrap.costs.slippage_modelled ? "modelled" : "not modelled" }),
          h("dt", { text: "Swap" }),
          h("dd", { text: bootstrap.costs.swap_modelled ? "modelled" : "not modelled" })
        )),
        sectionCard("Review before execution", "step 3", reviewHost)
      )
    )
  );
  reviewHost.replaceChildren(h("p", { class: "small muted", text: "Press “Review configuration” to see the exact settings that would be used. No run starts until you press Run Backtest." }));
}

function renderReview(host, review, runButton, reviewButton) {
  host.replaceChildren();
  host.append(
    h("dl", { class: "review-list review-list-compact" }),
    h("div", { class: "pill-row mt-14" }, h("span", { class: "badge badge-exp", text: "experimental" }), h("span", { class: "badge badge-soft", text: "not an official result" })),
    h("p", { class: "small muted mt-8", text: "The requested range is this run's own selection. It is independent of the Development / Validation / Out of Sample research partitions shown in Settings." })
  );
  const list = host.firstChild;
  const rows = [
    ["Dataset", `${review.dataset.name} (${num(review.dataset.bars)} bars)`],
    ["Dataset range", `${review.dataset.first_date} → ${review.dataset.last_date}`],
    ["Requested range", `${review.start.slice(0, 10)} → ${review.end.slice(0, 10)}`],
    ["Instrument", "XAUUSD"],
    ["Stop loss", `${money(review.stop_loss_dollars)} (${dec(review.stop_loss_pips, 0)} pips)`],
    ["Take profit", `${money(review.take_profit_dollars)} (${dec(review.take_profit_pips, 0)} pips)`],
    ["Confluence tolerance", `${dec(review.confluence_tolerance_pips, 1)} pips`],
    ["Entry selection", "automatic: BUY = highest-priced line, SELL = lowest-priced line"],
    ["Credit consumption", "an actual fill consumes both lines' same-direction credits"],
    ["Lot size", dec(review.lot_size, 3)],
    ["Contract size", `${dec(review.contract_size_oz_per_lot, 2)} oz / 1.00 lot`],
    ["Leverage", review.leverage ? `1:${dec(review.leverage, 0)} (informational only)` : "not configured"],
    ["Margin / stop-out", review.margin_simulation || "NOT MODELLED"],
    ["Broker profile", `${review.broker_profile?.profile_name || "Hypothetical default"} — NOT BROKER VERIFIED`],
    ["Pending / open caps", `${review.max_pending_orders} / ${review.max_open_positions}`],
    ["Spread fallback", review.spread_price === null ? "not modelled" : `${money(review.spread_price)} (single-price data only)`],
    ["Commission", review.commission_per_lot === null ? "NOT MODELLED" : `${money(review.commission_per_lot)} / 1.00 lot round-turn`],
    ["Slippage", review.slippage_price === null ? "NOT MODELLED" : `${money(review.slippage_price)} adverse exit assumption`],
    ["Swap", review.swap_modelled ? "modelled using directional profile rates" : "NOT MODELLED"],
    ["Daily flat", review.session_close.enabled ? `${review.session_close.buffer_minutes} min before ${review.session_close.close_time} ${review.session_close.timezone} (${review.session_close.simulation_only ? "hypothetical" : "configured"})` : "DISABLED"],
    ["Initial balance", money(review.initial_balance)],
  ];
  for (const [key, value] of rows) {
    list.append(h("div", { class: "review-item" }, h("span", { text: key }), h("span", { text: String(value) })));
  }
  host.append(
    review.research_governance?.overlaps_official_oos
      ? h("p", { class: "note warning mt-14", text: `WARNING: this manual range overlaps official OOS (${review.research_governance.official_oos_start} → ${review.research_governance.official_oos_end}). ${review.research_governance.prior_exposure_count ?? "Unknown"} prior exposure(s) were recorded. Repeated inspection or tuning against OOS can invalidate its independence.` })
      : h("p", { class: "note info mt-14", text: "This date range does not overlap the configured OOS period." }),
    h("p", { class: "note mt-14", text: "Broker values are hypothetical simulation inputs until verified against your broker. These settings apply to this run only. config/default.yaml is never modified." }),
    h(
      "div",
      { class: "form-actions" },
      h("button", {
        class: "btn btn-ghost",
        type: "button",
        text: "Change configuration",
        onclick: () => {
          setRunDisabled("Configuration changed; review again.");
          host.replaceChildren(h("p", { class: "small muted", text: "Adjust a field, then review again." }));
        },
      })
    )
  );
}

/* --------------------------------------------------------------- history */

async function renderHistory(view) {
  const data = await getJSON(`${API}/runs`);
  state.runs = data.runs || [];
  view.replaceChildren();

  if (!state.runs.length) {
    view.append(emptyState("History is empty", "Runs are stored on disk under web_runs/ and survive restarts.", "New backtest", "#/new"));
    return;
  }

  const datasets = [...new Set(state.runs.map((row) => row.dataset).filter(Boolean))];
  const filters = state.history.filters;

  const statusSelect = h(
    "select",
    { id: "f-status" },
    h("option", { value: "", text: "All statuses" }),
    ...["COMPLETED", "RUNNING", "QUEUED", "ABORTED", "FAILED", "ABANDONED", "CREATED"].map((status) =>
      h("option", { value: status, text: status, selected: filters.status === status ? true : null })
    )
  );
  const datasetSelect = h(
    "select",
    { id: "f-dataset" },
    h("option", { value: "", text: "All datasets" }),
    ...datasets.map((name) => h("option", { value: name, text: name, selected: filters.dataset === name ? true : null }))
  );
  const experimentalSelect = h(
    "select",
    { id: "f-exp" },
    h("option", { value: "", text: "All run types" }),
    h("option", { value: "true", text: "Experimental only" }),
    h("option", { value: "false", text: "Non-experimental only" })
  );
  const fromInput = h("input", { id: "f-from", type: "date", value: filters.from });
  const toInput = h("input", { id: "f-to", type: "date", value: filters.to });

  const tableHost = h("div");
  const summary = h("span", { class: "hint" });
  const compareButton = h("button", { class: "btn btn-primary btn-sm", type: "button", disabled: true }, "Compare selected");

  function selectedIds() {
    return [...state.history.selected];
  }

  function updateCompareButton() {
    const count = selectedIds().length;
    compareButton.disabled = count < 1;
    compareButton.textContent = count ? `Compare ${count} selected` : "Compare selected";
  }

  compareButton.addEventListener("click", () => {
    const ids = selectedIds().slice(0, 8);
    if (!ids.length) return;
    window.location.hash = `#/compare?ids=${ids.join(",")}`;
  });

  function applyFilters() {
    filters.status = statusSelect.value;
    filters.dataset = datasetSelect.value;
    filters.experimental = experimentalSelect.value;
    filters.from = fromInput.value;
    filters.to = toInput.value;
    const rows = state.runs.filter((row) => {
      if (filters.status && row.status !== filters.status) return false;
      if (filters.dataset && row.dataset !== filters.dataset) return false;
      if (filters.experimental && String(Boolean(row.experimental)) !== filters.experimental) return false;
      const day = dayOf(row.created_at);
      if (filters.from && day < filters.from) return false;
      if (filters.to && day > filters.to) return false;
      return true;
    });
    summary.textContent = `${rows.length} of ${state.runs.length} runs`;
    tableHost.replaceChildren(
      dataTable(
        [
          {
            key: "select",
            label: "",
            sortable: false,
            render: (row) =>
              h("input", {
                type: "checkbox",
                checked: state.history.selected.has(row.run_id) ? true : null,
                onchange: (event) => {
                  if (event.target.checked) state.history.selected.add(row.run_id);
                  else state.history.selected.delete(row.run_id);
                  updateCompareButton();
                },
              }),
          },
          { key: "run_id", label: "Run id", render: (row) => h("a", { href: `#/run/${row.run_id}`, class: "mono", text: row.run_id }) },
          { key: "created_at", label: "Created", render: (row) => shortTime(row.created_at) },
          { key: "updated_at", label: "Updated", render: (row) => shortTime(row.updated_at) },
          { key: "status", label: "Status", render: (row) => statusBadge(row.status) },
          { key: "complete", label: "Complete", sortable: false, render: (row) => h("span", { class: row.complete ? "badge badge-soft" : "badge ABORTED", text: row.complete ? "complete" : "incomplete" }) },
          { key: "dataset", label: "Dataset" },
          {
            key: "range",
            label: "Range",
            sortable: false,
            accessors: { range: (row) => (row.date_range ? row.date_range.start : "") },
            render: (row) => (row.date_range ? `${row.date_range.start} → ${row.date_range.end}` : "N/A"),
          },
          { key: "stop_loss", label: "SL $", num: true, render: (row) => money(row.stop_loss) },
          { key: "take_profit", label: "TP $", num: true, render: (row) => money(row.take_profit) },
          { key: "tolerance", label: "Tol. pips", num: true, render: (row) => dec(row.confluence?.tolerance_pips, 1) },
          { key: "buy_trades", label: "BUY", num: true, render: (row) => num(row.buy_trades) },
          { key: "sell_trades", label: "SELL", num: true, render: (row) => num(row.sell_trades) },
          { key: "net_profit", label: "Net P/L", num: true, render: (row) => h("span", { class: pnlClass(row.net_profit), text: row.net_profit === null ? "N/A" : signedMoney(row.net_profit) }) },
        ],
        rows,
        { sortKey: "created_at", sortDir: "desc", emptyText: "No run matches these filters." }
      )
    );
  }

  [statusSelect, datasetSelect, experimentalSelect, fromInput, toInput].forEach((control) => {
    control.addEventListener("change", applyFilters);
  });

  view.append(
    sectionCard(
      "Stored runs",
      "",
      h(
        "div",
        { class: "row between" },
        h("div", { class: "row filters" }, statusSelect, datasetSelect, experimentalSelect, fromInput, toInput),
        h("div", { class: "row" }, summary, compareButton)
      ),
      h("div", { class: "mt-14" }, tableHost),
      h("p", { class: "small muted mt-14", text: data.trade_count_definition })
    )
  );
  applyFilters();
}

/* ------------------------------------------------------------ run detail */

function normalizeReport(doc, status) {
  if (doc && doc.status === "ABORTED") {
    const partial = doc.partial_result || {};
    return {
      aborted: true,
      trades: partial.trades || [],
      equity: partial.equity_curve || [],
      metrics: null,
      cycles: Array.isArray(partial.cycles) ? partial.cycles.length : null,
      evaluations: null,
      warnings: partial.warnings || [],
      refresh: doc.refresh_failure || null,
      error: doc.error || null,
      bars: doc.run_metadata?.bars_processed ?? null,
      status,
    };
  }
  return {
    aborted: false,
    trades: doc.trades || [],
    equity: doc.equity_curve || [],
    metrics: doc.metrics || {},
    cycles: Array.isArray(doc.cycles) ? doc.cycles.length : null,
    evaluations: Array.isArray(doc.evaluations) ? doc.evaluations.length : null,
    warnings: doc.warnings || [],
    refresh: null,
    error: null,
    bars: doc.bars ?? null,
    status,
  };
}

function countBySide(trades) {
  let buy = 0;
  let sell = 0;
  for (const trade of trades) {
    const side = String(trade.side || "").toUpperCase();
    if (side === "BUY") buy += 1;
    else if (side === "SELL") sell += 1;
  }
  return { buy, sell };
}

function renderAnalysisGroups(title, groups) {
  const rows = Object.entries(groups || {}).map(([category, stats]) => ({
    category,
    trades: stats.trades,
    wins: stats.wins,
    losses: stats.losses,
    win_rate: stats.win_rate,
    net_pnl: stats.net_pnl,
    profit_factor: stats.profit_factor,
  }));
  if (!rows.length) return null;
  return sectionCard(
    title,
    "read-only breakdown from closed trade records",
    dataTable(
      [
        { key: "category", label: "Group" },
        { key: "trades", label: "Trades", num: true, render: (row) => num(row.trades) },
        { key: "wins", label: "Wins", num: true, render: (row) => num(row.wins) },
        { key: "losses", label: "Losses", num: true, render: (row) => num(row.losses) },
        { key: "win_rate", label: "Win rate", num: true, render: (row) => ratioPct(row.win_rate) },
        { key: "net_pnl", label: "Net P/L", num: true, render: (row) => signedMoney(row.net_pnl) },
        { key: "profit_factor", label: "PF", num: true, render: (row) => dec(row.profit_factor, 2) },
      ],
      rows,
      { emptyText: "No closed trades." }
    )
  );
}

async function renderRunDetail(view, runId) {
  const run = await getJSON(`${API}/runs/${encodeURIComponent(runId)}`);
  const status = run.status;
  const isActive = status === "QUEUED" || status === "RUNNING";

  if (isActive) {
    view.replaceChildren(
      h(
        "div",
        { class: "stack" },
        h(
          "div",
          { class: "card" },
          h("div", { class: "card-head" }, h("h2", { text: "Run in progress" }), statusBadge(status)),
          h("div", { class: "progress-track" }, h("div", { class: "progress-fill", style: "width:45%" })),
          h(
            "p",
            { class: "small muted mt-8", id: "live-stage" },
            `Stage: ${run.live?.stage || status.toLowerCase()} · elapsed ${dec(run.live?.elapsed_seconds, 1)}s`
          ),
          h("p", { class: "note info mt-14", text: "The engine has no per-bar progress hook, so only the coarse stage is shown. The run continues if you close or refresh this tab." })
        ),
        h(
          "div",
          { class: "card" },
          h("h2", { class: "section-title", text: "Requested configuration" }),
          reviewTableFromRun(run)
        )
      )
    );
    state.pollTimer = setInterval(async () => {
      try {
        const latest = await getJSON(`${API}/runs/${encodeURIComponent(runId)}`);
        if (latest.status === "QUEUED" || latest.status === "RUNNING") {
          const node = document.getElementById("live-stage");
          if (node) {
            node.textContent = `Stage: ${latest.live?.stage || latest.status.toLowerCase()} · elapsed ${dec(latest.live?.elapsed_seconds, 1)}s`;
          }
          return;
        }
        stopPolling();
        route();
      } catch (error) {
        stopPolling();
      }
    }, 1200);
    return;
  }

  let report = null;
  if (run.has_report) {
    try {
      report = normalizeReport(await getJSON(`${API}/runs/${encodeURIComponent(runId)}/report`), status);
    } catch (error) {
      report = null;
    }
  }

  const sideCounts = report ? countBySide(report.trades) : { buy: null, sell: null };
  const metrics = (report && report.metrics) || {};
  const analysisStatus = run.summary?.advanced_trade_analysis_status || null;
  const analysisWarnings = run.summary?.advanced_trade_analysis_warnings || [];
  const header = h(
    "div",
    { class: "card" },
    h(
      "div",
      { class: "row between" },
      h(
        "div",
        { class: "row" },
        statusBadge(status),
        analysisStatusBadge(analysisStatus),
        h("span", { class: "badge badge-exp", text: "experimental" }),
        h("span", { class: "small muted", text: shortTime(run.created_at) }),
        h("span", { class: "small muted", text: datasetLabel(run.dataset) })
      ),
      h(
        "div",
        { class: "row" },
        run.has_report ? h("a", { class: "btn btn-sm", href: `${API}/runs/${runId}/export/report.json`, text: "Report JSON" }) : null,
        run.artifacts?.trades ? h("a", { class: "btn btn-sm", href: `${API}/runs/${runId}/export/trades.csv`, text: "Trades CSV" }) : null,
        run.artifacts?.equity ? h("a", { class: "btn btn-sm", href: `${API}/runs/${runId}/export/equity.csv`, text: "Equity CSV" }) : null,
        run.artifacts?.events ? h("a", { class: "btn btn-sm", href: `${API}/runs/${runId}/export/events.jsonl`, text: "Event Ledger JSONL" }) : null,
        run.artifacts?.trade_analysis
          ? h("a", {
              class: "btn btn-sm",
              href: `${API}/runs/${runId}/export/trade_analysis.json`,
              text: `Advanced Trade Analysis${analysisStatusSuffix(analysisStatus)}`,
            })
          : null
      )
    ),
    h("h2", { class: "section-title mt-14", text: "Configuration actually used" }),
    reviewTableFromRun(run)
  );

  const body = [];
  if (run.error) {
    body.push(h("div", { class: "note danger" }, h("strong", { text: status === "ABORTED" ? "Aborted: " : "Failure: " }), run.error));
  }

  if (analysisStatus && analysisStatus !== "COMPLETED") {
    const severe = analysisStatus === "INVALID" || analysisStatus === "FAILED";
    body.push(
      h(
        "div",
        { class: severe ? "note danger" : "note info" },
        h("strong", { text: `Advanced trade analysis ${String(analysisStatus).toLowerCase()}: ` }),
        analysisWarnings.length
          ? analysisWarnings.join(" \u00b7 ")
          : "the analysis artifact is not a complete, valid analysis"
      )
    );
  }

  if (report) {
    const cards = h(
      "div",
      { class: "grid grid-4" },
      statCard("Net P/L", report.aborted ? "N/A" : money(metrics.net_profit), report.aborted ? "no metrics computed" : "after modelled costs", pnlClass(metrics.net_profit)),
      statCard("Gross P/L", report.aborted ? "N/A" : money(metrics.gross_profit), "before costs", pnlClass(metrics.gross_profit)),
      statCard("Spread cost", report.aborted ? "N/A" : money(metrics.cost_breakdown?.spread), "engine cost breakdown"),
      statCard("Win rate", report.aborted ? "N/A" : ratioPct(metrics.win_rate), report.aborted ? "" : `${num(metrics.wins)} wins / ${num(metrics.losses)} losses`)
    );
    const cards2 = h(
      "div",
      { class: "grid grid-4" },
      statCard("Profit factor", report.aborted ? "N/A" : isNum(metrics.profit_factor) ? dec(metrics.profit_factor, 2) : "N/A", report.aborted ? "" : "gross win / gross loss"),
      statCard("Max drawdown", report.aborted ? "N/A" : metrics.max_drawdown ? `${money(metrics.max_drawdown.amount)} (${dec(metrics.max_drawdown.percent, 2)}%)` : "N/A", "balance-based"),
      statCard("Closed trades", num(report.trades.length), "from the trade log"),
      statCard("Closed BUY / SELL", `${num(sideCounts.buy)} / ${num(sideCounts.sell)}`, "grouped by trade side")
    );
    const cards3 = h(
      "div",
      { class: "grid grid-4" },
      statCard("Longest losing streak", report.aborted ? "N/A" : num(metrics.max_consecutive_losses), "consecutive losing trades"),
      statCard("Average win / loss", report.aborted ? "N/A" : `${money(metrics.average_win)} / ${money(metrics.average_loss)}`, ""),
      statCard("Average trade", report.aborted ? "N/A" : money(metrics.average_trade), "net per closed trade"),
      statCard("Orders placed", report.aborted ? "N/A" : num(metrics.orders?.placed), "engine order stats")
    );
    const cards4 = h(
      "div",
      { class: "grid grid-4" },
      statCard("Cycles", num(report.cycles), "trading cycles"),
      statCard("Evaluations", num(report.evaluations), "candidate evaluations"),
      statCard("Order events", num(metrics.orders ? Object.values(metrics.orders).reduce((a, b) => a + (isNum(b) ? b : 0), 0) : null), "placed + filled + cancelled"),
      statCard("Bars processed", num(report.bars), report.aborted ? "before the failed refresh" : "in the requested window")
    );
    body.push(cards, cards2, cards3, cards4);

    if (!report.aborted && report.tradeAnalysis) {
      const analysis = report.tradeAnalysis;
      body.push(
        sectionCard(
          "Independent trade analysis",
          `${num(analysis.trade_count)} closed trades · ${analysis.timezone || state.displayTimezone}`,
          h(
            "div",
            { class: "stack" },
            h("p", { class: "small muted", text: "This analysis reads completed trade and execution records only. It cannot change strategy decisions or settings." }),
            h("p", { class: "small", text: `Average / median holding time: ${dec(analysis.duration_seconds?.average, 1)}s / ${dec(analysis.duration_seconds?.median, 1)}s` }),
            h("p", { class: "small", text: `Execution flow: ${JSON.stringify(analysis.execution_flow || {})}` }),
            h("p", { class: "small", text: `Data-quality flags: ${JSON.stringify(analysis.quality_flags || {})}` })
          )
        )
      );
      [
        renderAnalysisGroups("Analysis by setup", analysis.by_setup_kind),
        renderAnalysisGroups("Analysis by exit reason", analysis.by_exit_reason),
        renderAnalysisGroups("Analysis by Monthly line", analysis.by_monthly_line),
        renderAnalysisGroups("Analysis by Weekly line", analysis.by_weekly_line),
      ].filter(Boolean).forEach((section) => body.push(section));
    }

    if (report.aborted) {
      body.push(
        sectionCard(
          "Refresh failure details",
          "from the engine's aborted audit",
          h(
            "dl",
            { class: "kv" },
            h("dt", { text: "Reason" }),
            h("dd", { text: report.refresh?.reason || "N/A" }),
            h("dt", { text: "Refresh time" }),
            h("dd", { text: shortTime(report.refresh?.time) }),
            h("dt", { text: "Cycle" }),
            h("dd", { text: `${report.refresh?.previous_cycle_id || "?"} → ${report.refresh?.cycle_id || "?"}` }),
            h("dt", { text: "Failed orders" }),
            h("dd", { text: (report.refresh?.order_ids || []).join(", ") || "N/A" }),
            h("dt", { text: "Bars processed" }),
            h("dd", { text: `${num(report.bars)} of ${num(run.summary?.bars_requested)} requested` }),
            h("dt", { text: "Last processed bar" }),
            h("dd", { text: run.summary?.last_processed_bar || "N/A" })
          ),
          h("p", { class: "note mt-14", text: "No metrics exist for this run. The trades and equity below are an incomplete fragment and must never be read as a performance result." })
        )
      );
    }

    if (report.equity.length > 1) {
      const equityValues = report.equity.map((point) => Number(point.equity));
      const peak = [];
      let running = -Infinity;
      for (const value of equityValues) {
        running = Math.max(running, value);
        peak.push(running);
      }
      const drawdown = equityValues.map((value, index) => peak[index] - value);
      body.push(
        sectionCard(
          "Equity curve",
          `${num(report.equity.length)} points`,
          lineChart({ values: equityValues }),
          h("div", { class: "chart-legend" }, h("span", { class: "legend-equity", text: "equity" }))
        ),
        sectionCard(
          "Drawdown",
          "running peak of equity minus equity",
          lineChart({ values: drawdown, color: "dd-line", area: "dd-area" }),
          h("div", { class: "chart-legend" }, h("span", { class: "legend-dd", text: "drawdown" }))
        )
      );
    } else if (report.equity.length === 1) {
      body.push(sectionCard("Equity curve", "", h("p", { class: "small muted", text: "Only the opening balance exists: no trade or open position was recorded, so there is no curve to draw." })));
    }

    if (report.trades.length) {
      const buy = report.trades.filter((trade) => String(trade.side).toUpperCase() === "BUY").length;
      const sell = report.trades.filter((trade) => String(trade.side).toUpperCase() === "SELL").length;
      body.push(
        sectionCard(
          "Closed trades by side",
          "counted from the trade log only",
          barChart([
            { label: "BUY", value: buy, cls: "bar-buy" },
            { label: "SELL", value: sell, cls: "bar-sell" },
          ], { colored: false, height: 170 }),
          h("div", { class: "chart-legend" }, h("span", { class: "legend-equity", text: `BUY ${buy}` }), h("span", { class: "legend-dd", text: `SELL ${sell}` }))
        )
      );
    }

    if (metrics.monthly && Object.keys(metrics.monthly).length) {
      const bars = Object.entries(metrics.monthly).map(([month, stats]) => ({ label: month, value: Number(stats.net_pnl) }));
      body.push(sectionCard("Monthly net P/L", "engine monthly breakdown", barChart(bars, { height: 200 })));
    }

    body.push(
      sectionCard(
        "Warnings reported by the engine",
        report.warnings.length ? `${report.warnings.length}` : "none",
        report.warnings.length
          ? h("ul", { class: "list" }, ...report.warnings.map((warning) => h("li", { text: warning })))
          : h("p", { class: "small muted", text: "No warnings were reported for this run." }),
        report.aborted
          ? h("p", { class: "note mt-14", text: "This run is incomplete: it was aborted before the refresh bar was processed." })
          : null
      )
    );

    if (report.trades.length) {
      body.push(renderTradeSection(report.trades));
    } else {
      body.push(
        sectionCard(
          "Trade history",
          "",
          h("p", { class: "small muted", text: report.aborted ? "No trade had closed before the abort." : "No trade was closed in this window." })
        )
      );
    }
  } else if (status === "FAILED") {
    body.push(
      sectionCard("No result was stored", "", h("p", { class: "small muted", text: "The run failed before the engine produced a result. The failure message is above; the requested configuration is preserved." }))
    );
  } else {
    body.push(sectionCard("No result stored", "", h("p", { class: "small muted", text: "This run has no report.json (it was interrupted or abandoned)." })));
  }

  view.replaceChildren(header, ...body);
}

function reviewTableFromRun(run) {
  const request = run.request || {};
  const dataset = run.dataset || {};
  const rows = [
    ["Dataset", dataset.name || request.dataset || "N/A"],
    ["Requested range", run.date_range ? `${run.date_range.start} → ${run.date_range.end}` : "N/A"],
    ["Stop loss", `${money(request.stop_loss)} (${dec(request.stop_loss_pips, 0)} pips)`],
    ["Take profit", `${money(request.take_profit)} (${dec(request.take_profit_pips, 0)} pips)`],
    ["Confluence tolerance", `${dec(request.confluence_tolerance_pips, 1)} pips`],
    ["Entry selection", "automatic (first-touch)"],
    ["Credit consumption", "zone-wide, same direction"],
    ["Label", request.label || "—"],
    ["Created", shortTime(run.created_at)],
    ["Updated", shortTime(run.updated_at)],
  ];
  return h("dl", { class: "review-list" }, ...rows.map(([key, value]) => h("div", { class: "review-item" }, h("span", { text: key }), h("span", { text: String(value) }))));
}

function renderTradeSection(trades) {
  const container = h("div");
  let sortKey = "entry_time";
  let sortDir = "desc";
  let sideFilter = "";
  let reasonFilter = "";
  let search = "";
  let page = 0;
  const pageSize = 50;

  const reasons = [...new Set(trades.map((trade) => trade.exit_reason).filter(Boolean))];
  const sideSelect = h(
    "select",
    { onchange: (event) => { sideFilter = event.target.value; page = 0; draw(); } },
    h("option", { value: "", text: "All sides" }),
    h("option", { value: "BUY", text: "BUY" }),
    h("option", { value: "SELL", text: "SELL" })
  );
  const reasonSelect = h(
    "select",
    { onchange: (event) => { reasonFilter = event.target.value; page = 0; draw(); } },
    h("option", { value: "", text: "All exit reasons" }),
    ...reasons.map((reason) => h("option", { value: reason, text: reason }))
  );
  const searchInput = h("input", {
    type: "search",
    placeholder: "search order / candidate / cycle",
    oninput: (event) => { search = event.target.value.toLowerCase(); page = 0; draw(); },
  });
  const tableHost = h("div");
  const pager = h("div", { class: "pager" });

  const columns = [
    { key: "trade_number", label: "#", num: true, sortable: false, render: (row) => row.__index },
    { key: "side", label: "Side", render: (row) => h("span", { class: row.side === "BUY" ? "pos" : "neg", text: row.side }) },
    { key: "entry_time", label: `Entry time (${state.displayTimezone})`, render: (row) => displayTime(row.entry_time) },
    { key: "exit_time", label: `Exit time (${state.displayTimezone})`, render: (row) => displayTime(row.exit_time) },
    { key: "entry_price", label: "Entry", num: true, render: (row) => dec(row.entry_price, 2) },
    { key: "exit_price", label: "Exit", num: true, render: (row) => dec(row.exit_price, 2) },
    { key: "stop_loss", label: "SL", num: true, render: (row) => dec(row.stop_loss, 2) },
    { key: "take_profit", label: "TP", num: true, render: (row) => dec(row.take_profit, 2) },
    { key: "gross_pnl", label: "Gross", num: true, render: (row) => h("span", { class: pnlClass(row.gross_pnl), text: signedMoney(row.gross_pnl) }) },
    { key: "spread_cost", label: "Spread", num: true, render: (row) => money(row.spread_cost) },
    { key: "net_pnl", label: "Net", num: true, render: (row) => h("span", { class: pnlClass(row.net_pnl), text: signedMoney(row.net_pnl) }) },
    { key: "exit_reason", label: "Exit reason" },
    { key: "ambiguous", label: "Ambig.", sortable: false, render: (row) => (row.ambiguous ? "yes" : "no") },
  ];

  function filtered() {
    return trades.filter((trade) => {
      if (sideFilter && String(trade.side).toUpperCase() !== sideFilter) return false;
      if (reasonFilter && trade.exit_reason !== reasonFilter) return false;
      if (search) {
        const haystack = `${trade.order_id || ""} ${trade.candidate_key || ""} ${trade.cycle_id || ""}`.toLowerCase();
        if (!haystack.includes(search)) return false;
      }
      return true;
    });
  }

  function draw() {
    const rows = sortRows(filtered(), sortKey, sortDir);
    const total = rows.length;
    const pages = Math.max(1, Math.ceil(total / pageSize));
    if (page >= pages) page = pages - 1;
    const slice = rows.slice(page * pageSize, page * pageSize + pageSize).map((row, index) => ({ ...row, __index: page * pageSize + index + 1 }));
    tableHost.replaceChildren(dataTable(columns, slice, { sortKey: null, emptyText: "No trade matches these filters." }));
    pager.replaceChildren(
      h("span", { text: `${total} closed trade${total === 1 ? "" : "s"} · page ${page + 1} / ${pages}` }),
      h("button", { class: "btn btn-sm", type: "button", disabled: page === 0 ? true : null, text: "Prev", onclick: () => { page -= 1; draw(); } }),
      h("button", { class: "btn btn-sm", type: "button", disabled: page >= pages - 1 ? true : null, text: "Next", onclick: () => { page += 1; draw(); } })
    );
  }

  // Sorting is handled by the header buttons of dataTable; wire the same keys here.
  const sortBar = h(
    "div",
    { class: "row" },
    sideSelect,
    reasonSelect,
    searchInput,
    ...["entry_time", "net_pnl", "gross_pnl", "exit_time"].map((key) =>
      h("button", {
        class: "btn btn-ghost btn-sm",
        type: "button",
        text: `sort: ${key}`,
        onclick: () => {
          if (sortKey === key) sortDir = sortDir === "asc" ? "desc" : "asc";
          else {
            sortKey = key;
            sortDir = "desc";
          }
          draw();
        },
      })
    )
  );

  container.append(sectionCard("Trade history", "all closed trades, paginated", h("div", { class: "row between" }, sortBar), tableHost, pager));
  draw();
  return container;
}

/* --------------------------------------------------------------- compare */

async function renderCompare(view, current) {
  const ids = (current.params.get("ids") || "").split(",").map((value) => value.trim()).filter(Boolean);
  if (ids.length < 1) {
    const data = await getJSON(`${API}/runs`);
    view.replaceChildren(
      emptyState(
        "Select runs to compare",
        "Open History and tick one or more runs, then press “Compare selected”. Nothing is ranked here.",
        "Go to History",
        "#/history"
      ),
        data.runs.length ? h("p", { class: "small muted", text: `${data.runs.length} stored run(s) available.` }) : null
    );
    return;
  }

  const comparison = await getJSON(`${API}/compare?ids=${encodeURIComponent(ids.join(","))}`);
  const runs = comparison.runs || [];
  const differing = new Set((comparison.differences || []).map((item) => item.key));

  const attributes = [
    ["status", "Status", (row) => statusBadge(row.status)],
    ["created_at", "Created", (row) => shortTime(row.created_at)],
    ["dataset", "Dataset", (row) => row.dataset || "N/A"],
    ["range", "Date range", (row) => (row.date_range ? `${row.date_range.start} → ${row.date_range.end}` : "N/A")],
    ["stop_loss", "Stop loss ($)", (row) => money(row.stop_loss)],
    ["take_profit", "Take profit ($)", (row) => money(row.take_profit)],
    ["confluence.tolerance_pips", "Confluence tolerance (pips)", (row) => dec(row.confluence?.tolerance_pips, 1)],

    ["trades", "Closed trades", (row) => num(row.trades)],
    ["buy_trades", "Closed BUY trades", (row) => num(row.buy_trades)],
    ["sell_trades", "Closed SELL trades", (row) => num(row.sell_trades)],
    ["net_profit", "Net P/L", (row) => h("span", { class: pnlClass(row.net_profit), text: row.net_profit === null ? "N/A" : signedMoney(row.net_profit) })],
    ["gross_profit", "Gross P/L", (row) => h("span", { class: pnlClass(row.gross_profit), text: row.gross_profit === null ? "N/A" : signedMoney(row.gross_profit) })],
    ["win_rate", "Win rate", (row) => ratioPct(row.win_rate)],
    ["profit_factor", "Profit factor", (row) => (isNum(row.profit_factor) ? dec(row.profit_factor, 2) : "N/A")],
    ["max_drawdown", "Max drawdown", (row) => (row.max_drawdown ? `${money(row.max_drawdown.amount)} (${dec(row.max_drawdown.percent, 2)}%)` : "N/A")],
    ["complete", "Completeness", (row) => (row.complete ? "complete" : "incomplete")],
    ["warnings", "Warnings", (row) => String((row.warnings || []).length)],
    ["error", "Note", (row) => row.error || "—"],
  ];

  const head = h("tr", {}, h("th", { class: "no-sort", text: "Attribute" }), ...runs.map((row) => h("th", { class: "no-sort" }, h("a", { href: `#/run/${row.run_id}`, text: row.run_id }))));
  const body = h("tbody");
  for (const [key, label, render] of attributes) {
    const differs = differing.has(key);
    body.append(
      h(
        "tr",
        {},
        h("td", { class: differs ? "muted" : "" }, label, differs ? h("span", { class: "badge badge-exp", style: "margin-left:8px", text: "differs" }) : null),
        ...runs.map((row) => {
          const value = render(row);
          return h("td", { class: differs ? "mono" : "" }, value instanceof Node ? value : String(value));
        })
      )
    );
  }

  view.replaceChildren(
    sectionCard(
      "Comparison",
      `${runs.length} run(s)`,
      h("p", { class: "small", text: comparison.note }),
      differing.size
        ? h("p", { class: "note mt-8", text: `These runs differ in ${differing.size} configuration attribute(s). They are not directly comparable as equivalent experiments.` })
        : h("p", { class: "note info mt-8", text: "These runs share identical configuration attributes; differences come from the data window only if the date range differs." }),
      h("div", { class: "table-wrap mt-14" }, h("table", {}, h("thead", {}, head), body)),
      h(
        "div",
        { class: "row mt-14" },
        h("a", { class: "btn btn-sm", href: `${API}/compare?ids=${encodeURIComponent(runs.map((row) => row.run_id).join(","))}&format=csv`, text: "Comparison CSV" }),
        h("a", { class: "btn btn-ghost btn-sm", href: "#/history", text: "Change selection" })
      )
    )
  );
}

/* -------------------------------------------------------- broker simulation */

function profileInput(label, id, value, help, type = "text", step = null) {
  return h("label", { class: "field" },
    h("span", { class: "field-label", text: label }),
    h("input", { id, type, value: value === null || value === undefined ? "" : String(value), step: step || undefined }),
    help ? h("span", { class: "field-help", text: help }) : null
  );
}

function readOptionalNumber(id) {
  const raw = document.getElementById(id).value.trim();
  return raw === "" ? null : Number(raw);
}

async function renderBroker(view) {
  const bootstrap = await ensureBootstrap();
  const profile = bootstrap.broker_profile;
  const account = profile.account;
  const session = profile.session;
  const costs = profile.costs;
  view.replaceChildren();

  const warning = h("div", { class: "note warning" },
    h("strong", { text: "SIMULATION ONLY — NOT BROKER VERIFIED" }),
    h("p", { class: "mt-8", text: "These are editable hypothetical assumptions. They are not retrieved from a broker and must be replaced with verified account/symbol specifications before demo or live deployment. Saving this profile does not enable live trading." })
  );

  const accountCard = sectionCard("Account assumptions", "Simulation profile",
    h("div", { class: "grid grid-2" },
      profileInput("Profile name", "bp-name", profile.profile_name, "A label for this hypothetical scenario."),
      profileInput("Account currency", "bp-currency", account.currency, "Current P/L engine supports USD only."),
      profileInput("Initial balance", "bp-balance", account.initial_balance, "USD", "number", "0.01"),
      profileInput("Contract size (oz per 1.00 lot)", "bp-contract", account.contract_size_oz_per_lot, "100 oz is an unverified assumption.", "number", "0.01"),
      profileInput("Leverage (1:N)", "bp-leverage", account.leverage, "Informational only; margin calls / stop-out are not simulated.", "number", "1")
    )
  );

  const sessionCard = sectionCard("Trading session and overnight flat", "DST-aware IANA timezone",
    h("div", { class: "grid grid-2" },
      h("label", { class: "field" }, h("span", { class: "field-label", text: "Enable daily flat before close" }),
        h("input", { id: "bp-session-enabled", type: "checkbox", checked: true, disabled: true }),
        h("span", { class: "field-help", text: "Mandatory V1 rule: open positions are closed and pending entries are cancelled before the simulated session close. You can change the schedule, but cannot disable the overnight-flat rule." })
      ),
      profileInput("Session timezone", "bp-session-tz", session.timezone, "IANA name, e.g. America/New_York."),
      profileInput("Session close (HH:MM)", "bp-close-time", session.close_time, "Local time in the selected timezone."),
      profileInput("Flat buffer (minutes)", "bp-flat-buffer", session.flat_buffer_minutes, "Close this many minutes before the session close.", "number", "1"),
      profileInput("Session open / reopen (HH:MM)", "bp-open-time", session.open_time || "18:00", "Local time; bars between the close and this reopen cannot create orders."),
      profileInput("Max EOD quote age (seconds)", "bp-max-age", session.max_quote_age_seconds ?? 0, "0 demands an exact deadline quote. Any larger tolerance is an explicit experimental assumption recorded with every run.", "number", "1"),
      h("label", { class: "field" }, h("span", { class: "field-label", text: "Stale quote at the flatten deadline" }),
        h("select", { id: "bp-stale-policy" },
          h("option", { value: "abort", text: "Abort the backtest (fail-safe)", selected: (session.stale_quote_policy || "abort") === "abort" }),
          h("option", { value: "close_at_last_quote", text: "Close at the last available quote (manual backtest)", selected: session.stale_quote_policy === "close_at_last_quote" })
        ),
        h("span", { class: "field-help", text: "Abort stops the replay and keeps the open position in the audit. The manual policy finishes the run by closing at the newest earlier Bid/Ask quote and flags those exits as degraded; the position is never carried into the next session either way." })
      ),
      h("label", { class: "field" }, h("span", { class: "field-label", text: "Rule-based US market holidays" }),
        h("input", { id: "bp-us-rules", type: "checkbox", checked: Boolean(session.calendar && session.calendar.use_us_market_rules) }),
        h("span", { class: "field-help", text: "Generates holiday/early-close dates from US market rules. SIMULATED / NOT VERIFIED; explicit entries below override it." })
      ),
      h("label", { class: "field" }, h("span", { class: "field-label", text: "Required flat days" }),
        h("input", { id: "bp-close-days", type: "text", value: "0,1,2,3,4", disabled: true }),
        h("span", { class: "field-help", text: "V1 requires a pre-close flat event every weekday (Monday-Friday); this rule cannot be weakened." })
      ),
      h("label", { class: "field" }, h("span", { class: "field-label", text: "Cancel pending orders before close" }),
        h("input", { id: "bp-cancel-pending", type: "checkbox", checked: true, disabled: true }),
        h("span", { class: "field-help", text: "Mandatory to prevent a pending order opening a position after the daily flat event." })
      )
    )
  );

  const calendar = session.calendar || {};
  const holidayText = (calendar.holidays || []).map((row) => [row.date, row.description].filter(Boolean).join(", ")).join("\n");
  const earlyText = (calendar.early_closes || []).map((row) => [row.date, row.close_time, row.description].filter(Boolean).join(", ")).join("\n");
  const calendarCard = sectionCard("Session calendar overrides", "Explicit dates, never inferred from missing candles",
    h("div", { class: "grid grid-2" },
      h("label", { class: "field" }, h("span", { class: "field-label", text: "Full-day closures (one per line: YYYY-MM-DD, description)" }),
        h("textarea", { id: "bp-holidays", rows: "6", value: holidayText }),
        h("span", { class: "field-help", text: "No session and no EOD deadline on these dates. Entries stay unconfirmed until you replace them with a broker schedule." })
      ),
      h("label", { class: "field" }, h("span", { class: "field-label", text: "Early closes (one per line: YYYY-MM-DD, HH:MM, description)" }),
        h("textarea", { id: "bp-early", rows: "6", value: earlyText }),
        h("span", { class: "field-help", text: "Flatten deadline = early close minus the flat buffer; it must land on :00/:15/:30/:45 and be validated before saving." })
      )
    )
  );

  const previewStart = h("input", { id: "bp-preview-start", type: "date", value: new Date(Date.now() - 14 * 86400000).toISOString().slice(0, 10) });
  const previewEnd = h("input", { id: "bp-preview-end", type: "date", value: new Date(Date.now() + 14 * 86400000).toISOString().slice(0, 10) });
  const previewOut = h("div", { class: "mt-14" });
  const csvInput = h("textarea", { id: "bp-csv-import", rows: "4", placeholder: "date,status,close_time,buffer_minutes,description,source,confirmed" });
  const previewButton = h("button", { class: "btn", type: "button", onClick: async () => {
    try {
      const data = await getJSON(`${API}/broker-profile/calendar?start=${encodeURIComponent(previewStart.value)}&end=${encodeURIComponent(previewEnd.value)}`);
      const rows = (data.deadlines || []).slice(0, 60).map((row) => h("tr", {},
        h("td", { text: row.session_date }),
        h("td", { text: row.status }),
        h("td", { text: row.deadline_local.slice(0, 16).replace("T", " ") }),
        h("td", { text: row.deadline_utc.slice(0, 16).replace("T", " ") }),
        h("td", { text: String(row.buffer_minutes) })
      ));
      previewOut.replaceChildren(
        h("p", { class: "small muted", text: `${data.deadline_count} deadline(s) in ${data.start} .. ${data.end}; ${data.regular_count} regular, ${data.early_close_count} early close(s), ${data.closed_date_count} closed date(s). Calendar fingerprint ${String(data.fingerprint).slice(0, 12)}.` }),
        h("p", { class: "small muted", text: "Times are the mandatory flat deadline (close minus buffer). All dates are SIMULATED / NOT VERIFIED AGAINST A REAL BROKER." }),
        rows.length ? h("table", { class: "table" },
          h("thead", {}, h("tr", {},
            h("th", { text: "Session date" }), h("th", { text: "Status" }),
            h("th", { text: "Deadline (local)" }), h("th", { text: "Deadline (UTC)" }),
            h("th", { text: "Buffer (min)" })
          )),
          h("tbody", {}, ...rows)
        ) : h("p", { class: "note", text: "No scheduled deadline in this range." })
      );
    } catch (error) {
      toast(error.message || "Could not preview the calendar", true);
    }
  }, text: "Preview deadlines" });
  const importButton = h("button", { class: "btn", type: "button", onClick: async () => {
    try {
      const parsed = await postJSON(`${API}/broker-profile/calendar`, { csv: csvInput.value });
      const holidays = (parsed.holidays || []).map((row) => [row.date, row.description].filter(Boolean).join(", "));
      const early = (parsed.early_closes || []).map((row) => [row.date, row.close_time, row.description].filter(Boolean).join(", "));
      const holidayBox = document.getElementById("bp-holidays");
      const earlyBox = document.getElementById("bp-early");
      holidayBox.value = [holidayBox.value, ...holidays].filter(Boolean).join("\n");
      earlyBox.value = [earlyBox.value, ...early].filter(Boolean).join("\n");
      toast(`${parsed.count} calendar row(s) imported into the editors; review and save the profile.` + ((parsed.errors || []).length ? ` ${parsed.errors.length} row(s) were not understood.` : ""));
    } catch (error) {
      toast(error.message || "Could not import the CSV", true);
    }
  }, text: "Import CSV into editors" });

  const calendarToolsCard = sectionCard("Calendar preview and CSV exchange", "Deadline, DST and closure preview",
    h("div", { class: "grid grid-2" },
      h("label", { class: "field" }, h("span", { class: "field-label", text: "Preview start" }), previewStart),
      h("label", { class: "field" }, h("span", { class: "field-label", text: "Preview end" }), previewEnd),
      h("label", { class: "field" }, h("span", { class: "field-label", text: "Import calendar CSV" }), csvInput,
        h("span", { class: "field-help", text: "Header: date,status,close_time,buffer_minutes,description,source,confirmed. Imported rows are added to the editors above and only take effect when the profile is saved." })
      )
    ),
    h("div", { class: "row mt-14" }, previewButton, importButton,
      h("a", { class: "btn", href: `${API}/broker-profile/calendar.csv`, download: "session-calendar.csv", text: "Export CSV" })
    ),
    previewOut
  );

  const costsCard = sectionCard("Trading costs and rollover", "Blank values remain explicitly unmodelled",
    h("div", { class: "grid grid-2" },
      profileInput("Fallback spread (price units)", "bp-spread", costs.spread_fallback_price, "Used only for single-price data. Real Bid/Ask OHLC already includes spread.", "number", "0.01"),
      h("label", { class: "field" }, h("span", { class: "field-label", text: "Commission basis" }),
        h("select", { id: "bp-commission-basis" },
          h("option", { value: "per_lot_round_turn", text: "Per 1.00 lot, round turn", selected: (costs.commission_basis || "per_lot_round_turn") === "per_lot_round_turn" }),
          h("option", { value: "per_lot_per_side", text: "Per 1.00 lot, per side (charged twice)", selected: costs.commission_basis === "per_lot_per_side" }),
          h("option", { value: "not_modelled", text: "Not modelled", selected: costs.commission_basis === "not_modelled" })
        ),
        h("span", { class: "field-help", text: "Exactly one basis is charged. Per-order and percentage commission are not implemented and are refused rather than guessed." })
      ),
      profileInput("Commission value (USD, in the selected basis)", "bp-commission", costs.commission_value ?? costs.commission_round_turn_per_lot, "Leave blank until the broker commission schedule is verified.", "number", "0.01"),
      profileInput("Minimum commission per order (USD)", "bp-commission-min", costs.commission_minimum_per_order, "Optional floor applied to one closed trade's round-turn commission.", "number", "0.01"),
      profileInput("Slippage per market/stop exit (price units)", "bp-slippage", costs.slippage_price_per_market_exit, "Adverse exit-only assumption; leave blank if unknown.", "number", "0.01"),
      profileInput("Swap BUY per lot per night (USD)", "bp-swap-long", costs.swap_long_per_lot_per_night, "Signed: positive is a cost, negative is a credit.", "number", "0.01"),
      profileInput("Swap SELL per lot per night (USD)", "bp-swap-short", costs.swap_short_per_lot_per_night, "Signed: positive is a cost, negative is a credit.", "number", "0.01"),
      profileInput("Rollover time (HH:MM)", "bp-rollover-time", costs.rollover_time, "Local to rollover timezone."),
      profileInput("Rollover timezone", "bp-rollover-tz", costs.rollover_timezone, "IANA timezone; DST is applied."),
      profileInput("Swap rollover days (0=Mon … 6=Sun)", "bp-rollover-days", (costs.rollover_days || [0,1,2,3,4]).join(","), "Days on which the configured overnight swap is charged."),
      profileInput("Triple-swap weekday (0=Mon … 6=Sun)", "bp-triple-day", costs.triple_swap_weekday, "Typical templates often use Wednesday, but broker-specific rules vary.", "number", "1"),
      profileInput("Triple-swap multiplier", "bp-triple-multiplier", costs.triple_swap_multiplier, "Editable hypothetical multiplier.", "number", "0.1")
    )
  );

  const save = h("button", { class: "btn btn-primary", type: "button", onClick: async () => {
    const number = (id) => Number(document.getElementById(id).value);
    const text = (id) => document.getElementById(id).value.trim();
    const parseHolidays = () => text("bp-holidays").split("\n").map((line) => line.trim()).filter(Boolean).map((line) => {
      const [date, ...rest] = line.split(",");
      return { date: date.trim(), description: rest.join(",").trim(), source: "manual_ui", confirmed: false };
    });
    const parseEarly = () => text("bp-early").split("\n").map((line) => line.trim()).filter(Boolean).map((line) => {
      const [date, clock, ...rest] = line.split(",");
      return { date: date.trim(), close_time: (clock || "").trim(), buffer_minutes: number("bp-flat-buffer"), description: rest.join(",").trim(), source: "manual_ui", confirmed: false };
    });
    const payload = {
      schema_version: 2,
      profile_name: text("bp-name"),
      account: {
        currency: text("bp-currency"),
        initial_balance: number("bp-balance"),
        contract_size_oz_per_lot: number("bp-contract"),
        leverage: number("bp-leverage")
      },
      session: {
        enabled: true,
        timezone: text("bp-session-tz"),
        open_time: text("bp-open-time"),
        close_time: text("bp-close-time"),
        flat_buffer_minutes: number("bp-flat-buffer"),
        close_days: [0, 1, 2, 3, 4],
        cancel_pending_before_close: true,
        daily_breaks: session.daily_breaks || [],
        max_quote_age_seconds: number("bp-max-age"),
        stale_quote_policy: document.getElementById("bp-stale-policy").value,
        calendar: {
          use_us_market_rules: document.getElementById("bp-us-rules").checked,
          rule_start_year: (session.calendar && session.calendar.rule_start_year) || 2000,
          rule_end_year: (session.calendar && session.calendar.rule_end_year) || 2100,
          holidays: parseHolidays(),
          early_closes: parseEarly()
        }
      },
      costs: {
        spread_fallback_price: number("bp-spread"),
        commission_basis: document.getElementById("bp-commission-basis").value,
        commission_value: readOptionalNumber("bp-commission"),
        commission_minimum_per_order: readOptionalNumber("bp-commission-min"),
        slippage_basis: readOptionalNumber("bp-slippage") === null ? "not_modelled" : "per_exit_price",
        slippage_price_per_market_exit: readOptionalNumber("bp-slippage"),
        swap_long_per_lot_per_night: readOptionalNumber("bp-swap-long"),
        swap_short_per_lot_per_night: readOptionalNumber("bp-swap-short"),
        rollover_time: text("bp-rollover-time"),
        rollover_timezone: text("bp-rollover-tz"),
        rollover_days: text("bp-rollover-days").split(",").map((v) => Number(v.trim())).filter(Number.isFinite),
        triple_swap_weekday: number("bp-triple-day"),
        triple_swap_multiplier: number("bp-triple-multiplier")
      }
    };
    try {
      const saved = await postJSON(`${API}/broker-profile`, payload);
      state.bootstrap = null;
      toast("Hypothetical broker simulation profile saved. New runs will snapshot these settings.");
      await renderBroker(view);
    } catch (error) {
      toast(error.message || "Could not save broker profile", true);
    }
  }, text: "Save simulation profile" });

  view.append(warning, accountCard, sessionCard, calendarCard, calendarToolsCard, costsCard,
    h("div", { class: "row mt-14" }, save),
    h("p", { class: "small muted mt-14", text: "The profile is stored separately in state/broker_simulation_profile.json. It does not change config/default.yaml or activate MT5/live trading. Leverage is informational; margin call and stop-out simulation are not implemented." })
  );
}

/* ----------------------------------------------------------------- about */

async function renderAbout(view) {
  const [bootstrap, health] = await Promise.all([ensureBootstrap(), getJSON(`${API}/health`)]);
  view.replaceChildren(
    h(
      "div",
      { class: "grid grid-2" },
      sectionCard(
        "Local configuration (read-only)",
        "config/default.yaml",
        h(
          "dl",
          { class: "kv" },
          h("dt", { text: "Instrument" }),
          h("dd", { text: bootstrap.instrument }),
          h("dt", { text: "Dataset" }),
          h("dd", { text: bootstrap.primary_dataset || "N/A" }),
          h("dt", { text: "Stop loss default" }),
          h("dd", { text: `${money(bootstrap.stop_loss.dollars)} (${dec(bootstrap.stop_loss.pips, 0)} pips)` }),
          h("dt", { text: "Take profit default" }),
          h("dd", { text: `${money(bootstrap.take_profit.dollars)} (${dec(bootstrap.take_profit.pips, 0)} pips)` }),
          h("dt", { text: "Confluence tolerance" }),
          h("dd", { text: bootstrap.confluence.confluence_tolerance_pips === null ? "unresolved" : String(bootstrap.confluence.confluence_tolerance_pips) }),
          h("dt", { text: "Entry selection" }),
          h("dd", { text: "automatic (first-touch)" }),
          h("dt", { text: "Credit consumption" }),
          h("dd", { text: "zone-wide, same direction" }),
          h("dt", { text: "Development" }),
          h("dd", { text: (bootstrap.periods.development || []).join(" → ") }),
          h("dt", { text: "Validation" }),
          h("dd", { text: (bootstrap.periods.validation || []).join(" → ") }),
          h("dt", { text: "Out of sample" }),
          h("dd", { text: (bootstrap.periods.out_of_sample || []).join(" → ") })
        ),
        h("p", { class: "note mt-14", text: "The UI never edits these values. Per-run changes exist only inside that run's stored request." })
      ),
      sectionCard(
        "Storage & runtime",
        "",
        h(
          "dl",
          { class: "kv" },
          h("dt", { text: "Run storage" }),
          h("dd", { text: "web_runs/<run_id>/" }),
          h("dt", { text: "Files per run" }),
          h("dd", { text: "meta.json · report.json · trades.csv · equity.csv · events.jsonl" }),
          h("dt", { text: "Binding" }),
          h("dd", { text: "127.0.0.1 only" }),
          h("dt", { text: "Active run" }),
          h("dd", { text: health.active_run ? health.active_run.run_id : "none" })
        ),
        h("h3", { class: "section-title mt-14", text: "Limitations" }),
        h(
          "ul",
          { class: "list" },
          h("li", { text: "One backtest at a time; a second submission is refused." }),
          h("li", { text: "No per-bar progress: the engine exposes no progress hook." }),
          h("li", { text: "No cancellation: the engine has no cooperative stop." }),
          h("li", { text: "Historical input is read sequentially from CSV; only bounded current-period aggregation state is retained by the replay engine." }),
          h("li", { text: "Blank commission, slippage and swap profile fields remain unmodelled; configured assumptions are applied per run." }),
          h("li", { text: "Leverage is informational only; used margin, margin call and stop-out are not simulated." }),
          h("li", { text: "Bid/Ask OHLC cannot reveal the true tick sequence inside an M15 candle; entry-candle exits use the documented conservative policy." }),
          h("li", { text: "Each run stores dataset, source and effective-settings fingerprints where available." }),
          h("li", { text: "Every run is experimental; nothing here is an approved strategy result." }),
          h("li", { text: "If the server restarts mid-run the run is marked ABANDONED, never completed." })
        )
      )
    ),
    sectionCard(
      "How to launch and restart",
      "",
      h(
        "pre",
        { class: "mono small", style: "white-space:pre-wrap;margin:0" },
        "cd \"E:\\AI Work\\Trading Bot V1\"\n.venv\\Scripts\\python.exe -m xauusd_bot.webui\n\n# open http://127.0.0.1:8765\n# Ctrl+C stops the server; runs already stored stay on disk"
      ),
      h("p", { class: "small muted mt-8", text: "Closing the browser tab does not stop a running backtest; reopen History to reconnect to it." })
    )
  );
}

/* ------------------------------------------------------------------ boot */

async function refreshLivePill() {
  try {
    const health = await getJSON(`${API}/health`);
    const pill = document.getElementById("live-pill");
    const text = document.getElementById("live-text");
    if (health.active_run) {
      text.textContent = `${health.active_run.stage || "running"} · ${dec(health.active_run.elapsed_seconds, 0)}s`;
      pill.hidden = false;
    } else {
      pill.hidden = true;
    }
  } catch (error) {
    /* a transient failure must not break the UI */
  }
}

function boot() {
  document.getElementById("footer-build").textContent = "local build · loopback API";
  document.getElementById("refresh-button").addEventListener("click", () => {
    state.bootstrap = null;
    route();
  });
  window.addEventListener("hashchange", route);
  if (!window.location.hash) window.location.hash = "#/dashboard";
  route();
  refreshLivePill();
  setInterval(refreshLivePill, 4000);
}

document.addEventListener("DOMContentLoaded", boot);
