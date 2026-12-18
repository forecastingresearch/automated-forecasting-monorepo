/**
 * Shared admin /stats HTML page rendered by the dashboard Worker.
 *
 * Fetches /stats/data.json on the same origin (protected by the same
 * Cloudflare Access JWT + admin allowlist gate). Zero external dependencies.
 */

function escapeHtml(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

const TITLES = {
  airo: { acronym: "AIRO", name: "Automated AI Risk Outlook" },
  eeai: { acronym: "EEAI", name: "Economic Effects of AI" },
  rsi: { acronym: "RSI", name: "Recursive Self-Improvement" },
};

const DASHBOARD_LINKS = [
  { id: "airo", acronym: "AIRO", href: "https://airo.forecastingresearch.org/stats" },
  { id: "eeai", acronym: "EEAI", href: "https://eeai.forecastingresearch.org/stats" },
  { id: "rsi", acronym: "RSI", href: "https://rsi.forecastingresearch.org/stats" },
];

export function renderStatsHtml(dashboard, userEmail) {
  const meta = TITLES[dashboard] || { acronym: String(dashboard).toUpperCase(), name: String(dashboard) };
  const safeAcronym = escapeHtml(meta.acronym);
  const safeName = escapeHtml(meta.name);
  const safeEmail = escapeHtml(userEmail || "");
  const navLinks = DASHBOARD_LINKS.map((d) => {
    const active = d.id === dashboard ? ' class="active" aria-current="page"' : "";
    return `<a href="${d.href}"${active}>${escapeHtml(d.acronym)}</a>`;
  }).join("");

  return `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title>${safeAcronym} Stats · FRI Dashboards</title>
<style>
  :root {
    --bg: #f8f7f4;
    --surface: #ffffff;
    --border: #e4e1d8;
    --text: #1c1b18;
    --muted: #66635a;
    --accent: #1d4ed8;
    --ok: #15803d;
    --ok-bg: #ecfdf3;
    --warn: #b45309;
    --warn-bg: #fffbeb;
    --bad: #b91c1c;
    --bad-bg: #fef2f2;
    --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: var(--sans);
    background: var(--bg);
    color: var(--text);
    line-height: 1.45;
    font-size: 14px;
  }
  a { color: var(--accent); text-decoration: none; }
  a:hover { text-decoration: underline; }
  .topbar {
    background: var(--surface);
    border-bottom: 1px solid var(--border);
    padding: 12px 20px;
  }
  .topbar-in, .wrap {
    max-width: 1120px;
    margin: 0 auto;
  }
  .topbar-in {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 12px 18px;
    justify-content: space-between;
  }
  .brand {
    display: flex;
    align-items: center;
    gap: 10px;
    font-weight: 600;
  }
  .pill-nav {
    display: flex;
    gap: 6px;
    align-items: center;
  }
  .pill-nav a {
    padding: 4px 10px;
    border-radius: 6px;
    font-size: 13px;
    color: var(--muted);
    border: 1px solid transparent;
  }
  .pill-nav a.active {
    color: var(--text);
    background: var(--bg);
    border-color: var(--border);
    font-weight: 600;
  }
  .meta-right {
    display: flex;
    align-items: center;
    gap: 14px;
    font-size: 12.5px;
    color: var(--muted);
  }
  .wrap { padding: 22px 20px 56px; }
  header.hero {
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: baseline;
    gap: 8px 16px;
    margin-bottom: 18px;
  }
  header.hero h1 {
    margin: 0;
    font-size: 22px;
    font-weight: 650;
    letter-spacing: -0.01em;
  }
  header.hero .sub {
    color: var(--muted);
    font-size: 13px;
  }
  .kpis {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(165px, 1fr));
    gap: 12px;
    margin-bottom: 22px;
  }
  .kpi {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 13px 15px;
  }
  .kpi .label {
    font-size: 11.5px;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    color: var(--muted);
    margin-bottom: 5px;
  }
  .kpi .val {
    font-family: var(--mono);
    font-size: 21px;
    font-weight: 650;
    font-variant-numeric: tabular-nums;
  }
  .kpi .note {
    margin-top: 3px;
    font-size: 12px;
    color: var(--muted);
  }
  section.card {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 16px 18px;
    margin-bottom: 18px;
  }
  section.card h2 {
    margin: 0 0 12px;
    font-size: 15px;
    font-weight: 650;
    display: flex;
    justify-content: space-between;
    align-items: center;
  }
  section.card h2 small {
    font-weight: 400;
    color: var(--muted);
    font-size: 12px;
  }
  .grid-2 {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(300px, 1fr));
    gap: 18px;
  }
  .table-wrap { overflow-x: auto; }
  table {
    width: 100%;
    border-collapse: collapse;
    font-size: 13px;
  }
  th, td {
    text-align: left;
    padding: 8px 10px;
    border-bottom: 1px solid var(--border);
    vertical-align: top;
  }
  th {
    font-size: 11.5px;
    text-transform: uppercase;
    letter-spacing: 0.03em;
    color: var(--muted);
    font-weight: 600;
    white-space: nowrap;
  }
  td.num, th.num {
    text-align: right;
    font-family: var(--mono);
    font-variant-numeric: tabular-nums;
    white-space: nowrap;
  }
  tr.expandable { cursor: pointer; }
  tr.expandable:hover { background: #faf9f6; }
  tr.detail-row { display: none; background: #fbfaf7; }
  tr.detail-row.open { display: table-row; }
  .detail-box { padding: 8px 6px 10px 18px; }
  .detail-box table { font-size: 12.2px; background: var(--surface); border: 1px solid var(--border); }
  .badge {
    display: inline-block;
    padding: 1px 7px;
    border-radius: 999px;
    font-size: 11.5px;
    font-weight: 600;
    text-transform: lowercase;
  }
  .badge.ok { background: var(--ok-bg); color: var(--ok); }
  .badge.warn { background: var(--warn-bg); color: var(--warn); }
  .badge.bad { background: var(--bad-bg); color: var(--bad); }
  .badge.muted { background: #f1efe9; color: var(--muted); }
  .bar-cell { width: 140px; }
  .bar {
    height: 8px;
    background: #ece9e0;
    border-radius: 4px;
    overflow: hidden;
  }
  .bar > span {
    display: block;
    height: 100%;
    background: var(--accent);
  }
  .kv {
    display: grid;
    grid-template-columns: 145px 1fr;
    gap: 6px 12px;
    font-size: 13px;
  }
  .kv dt { color: var(--muted); }
  .kv dd { margin: 0; font-family: var(--mono); word-break: break-word; }
  .empty { color: var(--muted); padding: 14px 0; }
  .error-banner {
    background: var(--bad-bg);
    color: var(--bad);
    border: 1px solid #fecaca;
    border-radius: 8px;
    padding: 12px 14px;
    margin-bottom: 16px;
  }
  code { font-family: var(--mono); font-size: 12px; }
</style>
</head>
<body>
<div class="topbar">
  <div class="topbar-in">
    <div class="brand">
      <span>FRI Dashboard Stats</span>
      <nav class="pill-nav" aria-label="Dashboards">${navLinks}</nav>
    </div>
    <div class="meta-right">
      <a href="/">← ${safeAcronym} Dashboard</a>
      <a href="/stats/data.json">Raw JSON</a>
      <span>Signed in: <code>${safeEmail}</code></span>
    </div>
  </div>
</div>
<main class="wrap">
  <header class="hero">
    <h1>${safeAcronym} — ${safeName}</h1>
    <div class="sub" id="updated">Loading stats…</div>
  </header>
  <div id="app"></div>
</main>
<script>
(function () {
  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const usd = (v) => (v == null || !Number.isFinite(Number(v))) ? "—" : "$" + Number(v).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const intFmt = (v) => (v == null || !Number.isFinite(Number(v))) ? "—" : Math.round(Number(v)).toLocaleString("en-US");
  const tokFmt = (v) => {
    const n = Number(v || 0);
    if (!Number.isFinite(n) || n === 0) return "0";
    if (n >= 1e6) return (n / 1e6).toFixed(2) + "M";
    if (n >= 1e3) return (n / 1e3).toFixed(1) + "k";
    return String(Math.round(n));
  };
  const durFmt = (sec) => {
    if (sec == null || !Number.isFinite(Number(sec))) return "—";
    const s = Math.round(Number(sec));
    if (s < 60) return s + "s";
    const m = Math.floor(s / 60), rem = s % 60;
    if (m < 60) return m + "m " + rem + "s";
    return Math.floor(m / 60) + "h " + (m % 60) + "m";
  };
  const badge = (status) => {
    const s = String(status || "unknown").toLowerCase();
    const cls = s === "succeeded" || s === "ok" || s === "enabled" ? "ok"
      : (s === "failed" || s === "missed" || s === "interrupted" || s === "expired" || s === "unhealthy") ? "bad"
      : (s === "running" || s === "skipped") ? "warn" : "muted";
    return '<span class="badge ' + cls + '">' + esc(s) + '</span>';
  };
  const shortSha = (sha) => (typeof sha === "string" && sha.length >= 10) ? sha.slice(0, 12) : (sha || "—");
  const shortIso = (iso) => (typeof iso === "string" && iso.length >= 16) ? iso.slice(0, 16).replace("T", " ") + " UTC" : (iso || "—");

  function render(data) {
    const s = data.summary || {};
    document.getElementById("updated").textContent =
      "Updated " + shortIso(data.generated_utc) + (s.latest_run_date ? " · Latest forecast " + s.latest_run_date : "");

    const kpis = [
      { label: "Month-to-Date", val: usd(s.mtd_cost_usd), note: "Current UTC month" },
      { label: "Last 30 Days", val: usd(s.last_30d_cost_usd), note: "Rolling 30d forecast spend" },
      { label: "All-Time Spend", val: usd(s.total_cost_usd), note: "LLM " + usd(s.total_llm_cost_usd) + " · Search " + usd(s.total_search_cost_usd) },
      { label: "Latest Run", val: usd(s.last_run_cost_usd), note: "Avg " + usd(s.avg_run_cost_usd) + " across " + intFmt(s.total_forecast_runs) + " runs" },
      { label: "Projected Monthly", val: usd(s.projected_monthly_usd), note: "Recent avg × schedule cadence" },
      { label: "Failures (30d)", val: intFmt(s.recent_failures_30d), note: "Failed / missed / interrupted jobs" },
    ];

    let html = '<div class="kpis">' + kpis.map((k) =>
      '<div class="kpi"><div class="label">' + esc(k.label) + '</div><div class="val">' + esc(k.val) + '</div><div class="note">' + esc(k.note) + '</div></div>'
    ).join("") + '</div>';

    // Monthly Spend
    const monthly = Array.isArray(data.monthly_spend) ? data.monthly_spend : [];
    const maxMonth = Math.max(0.01, ...monthly.map((m) => Number(m.total_cost_usd || 0)));
    html += '<section class="card"><h2>Monthly Spend <small>UTC calendar month</small></h2>';
    if (!monthly.length) {
      html += '<div class="empty">No priced forecast runs recorded yet.</div>';
    } else {
      html += '<div class="table-wrap"><table><thead><tr>' +
        '<th>Month</th><th class="num">Runs</th><th class="num">LLM</th><th class="num">Search</th><th class="num">Total</th><th class="bar-cell">Share</th><th class="num">Tokens (in/out/cache)</th>' +
        '</tr></thead><tbody>' +
        monthly.map((m) => {
          const pct = Math.min(100, Math.round((Number(m.total_cost_usd || 0) / maxMonth) * 100));
          return '<tr><td><code>' + esc(m.month) + '</code></td>' +
            '<td class="num">' + intFmt(m.forecast_runs) + '</td>' +
            '<td class="num">' + usd(m.llm_cost_usd) + '</td>' +
            '<td class="num">' + usd(m.search_cost_usd) + '</td>' +
            '<td class="num"><strong>' + usd(m.total_cost_usd) + '</strong></td>' +
            '<td class="bar-cell"><div class="bar"><span style="width:' + pct + '%"></span></div></td>' +
            '<td class="num">' + tokFmt(m.input_tokens) + ' / ' + tokFmt(m.output_tokens) + ' / ' + tokFmt(m.cached_tokens) + '</td></tr>';
        }).join("") + '</tbody></table></div>';
    }
    html += '</section>';

    // Forecast Runs (expandable per-model breakdown)
    const runs = Array.isArray(data.forecast_runs) ? data.forecast_runs : [];
    html += '<section class="card"><h2>Forecast Runs <small>Click any row for per-model breakdown</small></h2>';
    if (!runs.length) {
      html += '<div class="empty">No completed forecast runs found.</div>';
    } else {
      html += '<div class="table-wrap"><table><thead><tr>' +
        '<th>Date</th><th>Run ID</th><th>Status</th><th class="num">Duration</th><th class="num">Models</th><th class="num">Questions</th><th class="num">Tokens (in/out/cache)</th><th class="num">LLM</th><th class="num">Search</th><th class="num">Total</th>' +
        '</tr></thead><tbody>' +
        runs.map((r, idx) => {
          const warn = r.unpriced_turns ? ' <span class="badge warn" title="Some turns had unpriced tokens">+' + intFmt(r.unpriced_turns) + ' unpriced</span>' : "";
          const models = Array.isArray(r.models) ? r.models : [];
          const modelRows = models.map((m) =>
            '<tr><td>' + esc(m.label) + ' <span style="color:var(--muted)">(' + esc(m.model) + ')</span></td>' +
            '<td class="num">' + intFmt(m.calls) + '</td>' +
            '<td class="num">' + intFmt(m.turns) + '</td>' +
            '<td class="num">' + durFmt(m.seconds) + '</td>' +
            '<td class="num">' + tokFmt(m.input_tokens) + ' / ' + tokFmt(m.output_tokens) + ' / ' + tokFmt(m.cached_tokens) + '</td>' +
            '<td class="num">' + intFmt(m.research_calls) + (m.research_errors ? ' (' + intFmt(m.research_errors) + ' err)' : '') + '</td>' +
            '<td class="num">' + usd(m.llm_cost_usd) + '</td>' +
            '<td class="num">' + usd(m.search_cost_usd) + '</td>' +
            '<td class="num"><strong>' + usd(m.total_cost_usd) + '</strong></td>' +
            '<td>' + esc((m.errors || []).join("; ") || (m.refusals ? m.refusals + " refusal(s)" : "—")) + '</td></tr>'
          ).join("");
          return '<tr class="expandable" data-idx="' + idx + '">' +
            '<td><code>' + esc(r.date || "—") + '</code></td>' +
            '<td><code>' + esc(r.run_id) + '</code>' + (r.instrument ? ' <span class="badge muted">' + esc(r.instrument) + '</span>' : '') + '</td>' +
            '<td>' + badge(r.status) + warn + '</td>' +
            '<td class="num">' + durFmt(r.duration_seconds) + '</td>' +
            '<td class="num">' + intFmt(models.length) + '</td>' +
            '<td class="num">' + intFmt(r.questions) + '</td>' +
            '<td class="num">' + tokFmt(r.input_tokens) + ' / ' + tokFmt(r.output_tokens) + ' / ' + tokFmt(r.cached_tokens) + '</td>' +
            '<td class="num">' + usd(r.llm_cost_usd) + '</td>' +
            '<td class="num">' + usd(r.search_cost_usd) + '</td>' +
            '<td class="num"><strong>' + usd(r.total_cost_usd) + '</strong></td></tr>' +
            '<tr class="detail-row" id="detail-' + idx + '"><td colspan="10"><div class="detail-box"><table><thead><tr>' +
            '<th>Model</th><th class="num">Calls</th><th class="num">Turns</th><th class="num">Time</th><th class="num">Tokens (in/out/cache)</th><th class="num">Search</th><th class="num">LLM $</th><th class="num">Search $</th><th class="num">Total $</th><th>Notes / Errors</th>' +
            '</tr></thead><tbody>' + modelRows + '</tbody></table></div></td></tr>';
        }).join("") + '</tbody></table></div>';
    }
    html += '</section>';

    // Schedule + Release & Health
    const sched = data.schedule || {};
    const rel = data.release || {};
    const st = data.storage || {};
    const integ = data.integrity;
    html += '<div class="grid-2">';
    html += '<section class="card"><h2>Schedule ' + badge(sched.jobs_enabled ? "enabled" : "disabled") + '</h2>';
    const jobs = Array.isArray(sched.jobs) ? sched.jobs : [];
    if (!jobs.length) {
      html += '<div class="empty">No scheduled jobs configured.</div>';
    } else {
      html += '<table><thead><tr><th>Job</th><th>Kind</th><th>Cadence (UTC)</th><th>Next Run</th></tr></thead><tbody>' +
        jobs.map((j) => '<tr><td><code>' + esc(j.id) + '</code></td><td>' + esc(j.kind) + '</td><td><code>' + esc(j.cadence) + '</code></td><td>' + esc(shortIso(j.next_run_utc)) + '</td></tr>').join("") +
        '</tbody></table>';
    }
    html += '</section>';

    html += '<section class="card"><h2>Release &amp; Health</h2><dl class="kv">' +
      '<dt>Release</dt><dd>' + esc(rel.release || "—") + '</dd>' +
      '<dt>Code Commit</dt><dd>' + esc(shortSha(rel.commit)) + '</dd>' +
      '<dt>Frontend Commit</dt><dd>' + esc(shortSha(rel.frontend_commit)) + '</dd>' +
      '<dt>Active Panel</dt><dd>' + esc((s.active_panel || []).join(", ") || "—") + '</dd>' +
      '<dt>Disk</dt><dd>' + (st.free_gib != null ? esc(st.free_gib + " GiB free (" + st.used_percent + "% used) ") + badge(st.healthy ? "ok" : "unhealthy") : "—") + '</dd>' +
      (integ ? '<dt>Integrity Check</dt><dd>' + badge(integ.passed ? "ok" : "failed") + ' ' + esc(integ.date || "") + ' (' + intFmt(integ.errors) + ' err, ' + intFmt(integ.coherence_warnings) + ' coh warn)</dd>' : '') +
      '</dl></section></div>';

    // Recent Job Receipts (including failed/missed runs)
    const receipts = Array.isArray(data.job_runs) ? data.job_runs : [];
    html += '<section class="card"><h2>Recent Job Receipts <small>Includes refreshes, polls, and failed/missed runs</small></h2>';
    if (!receipts.length) {
      html += '<div class="empty">No job receipts recorded.</div>';
    } else {
      html += '<div class="table-wrap"><table><thead><tr>' +
        '<th>Started (UTC)</th><th>Job</th><th>Key</th><th>Status</th><th class="num">Duration</th><th>Detail</th>' +
        '</tr></thead><tbody>' +
        receipts.slice(0, 40).map((r) => {
          const detail = [r.stage, r.error, r.reason].filter(Boolean).join(" · ") || "—";
          return '<tr><td><code>' + esc(shortIso(r.started || r.finished)) + '</code></td>' +
            '<td><code>' + esc(r.job || "—") + '</code></td>' +
            '<td><code>' + esc(r.key) + '</code></td>' +
            '<td>' + badge(r.status) + '</td>' +
            '<td class="num">' + durFmt(r.duration_seconds) + '</td>' +
            '<td>' + esc(detail) + '</td></tr>';
        }).join("") + '</tbody></table></div>';
    }
    html += '</section>';

    const app = document.getElementById("app");
    app.innerHTML = html;
    app.querySelectorAll("tr.expandable").forEach((tr) => {
      tr.addEventListener("click", () => {
        const d = document.getElementById("detail-" + tr.getAttribute("data-idx"));
        if (d) d.classList.toggle("open");
      });
    });
  }

  fetch("/stats/data.json", { cache: "no-store" })
    .then(async (resp) => {
      if (!resp.ok) {
        const text = await resp.text();
        throw new Error("HTTP " + resp.status + ": " + text.slice(0, 200));
      }
      return resp.json();
    })
    .then(render)
    .catch((err) => {
      document.getElementById("updated").textContent = "Failed to load stats";
      document.getElementById("app").innerHTML =
        '<div class="error-banner">Could not load <code>/stats/data.json</code>: ' + esc(err.message || err) + '</div>';
    });
})();
</script>
</body>
</html>
`;
}
