// Detailed forecasts: a question the page builds up from parts instead of
// asking for it directly. Real GDP growth (gdp_growth) is the first: each model
// forecasts every industry's real output and prices, and the composed instrument
// (eeai/instruments/composed) computes GDP growth from them. The question's
// `detailed` field (its forecasts.py) holds the result. It is null until a
// composed run is published; the card then says it has no forecast yet.
//
// The card's chart and number show the detailed forecast (shown). Its dialog
// (detailedDialog) has five views: how the forecast is built (each industry's
// forecast, with the models' reasoning, and a diagram of the computation), the
// forecasts, the direct forecast beside it, the human survey beside it, and
// the AI progress scenarios in full.

// The question as the card draws it. When a simulated composed run exists
// (`q.basis === "detailed"` and `q.detailed` is non-null), the card shows the
// detailed forecast; otherwise it falls back to the direct forecast.
const isDetailed = q => q.basis === "detailed" && Boolean(q.detailed);
function shown(q) {
  const d = q.detailed;
  if (!isDetailed(q)) return q;
  return { ...q, ensemble: d.ensemble,
    series: [{ run_id: d.run_id, date: d.date, at: d.date + "T00:00:00Z", ensemble: d.ensemble, models: d.by_model }] };
}
// A date's name: growth in a single year to 2030, then the five years it averages.
const periodName = hz => +hz <= 2030 ? hz : `${+hz - 4}–${hz}`;
const horizonLabel = (q, hz) => q.period !== "year" ? `Beginning of ${hz}` : +hz <= 2030 ? `Growth in ${hz}` : `Average, ${periodName(hz)}`;
function detailedTag(q) {
  const n = q.detailed?.industries.length || 22;
  return h("span", { class: "tag", title: `Built up from forecasts for ${n} industries` }, "Detailed forecast");
}
const CONDITIONS = [UNCOND, ...SCEN];
const conditionOf = id => CONDITIONS.find(c => c.id === id);
const cellText = (q, c) => c?.p50 == null ? "–" : withRange(q, c.p50, c.p10, c.p90);
const noModelRun = () => h("p", { class: "empty" }, "No detailed forecast yet.");

function detailedDialog(q, opener) {
  const d = q.detailed;
  // What "How it's built" shows. The date (and, by clicking its line, the scenario) is picked on the chart above.
  const ds = { scen: d?.sectors.ensemble.unconditional ? "unconditional" : "moderate", year: "2030",
               measure: "contribution", industry: null };
  // Outcomes score the forecast the card shows: the detailed one.
  const observed = outcomes(shown(q));
  forecastDialog.show(opener, q.category, q.short, [
    ["How it's built", body => d ? builtView(q, d, body, ds) : body.append(noModelRun())],
    ["Forecasts", body => d ? forecastTables(q, d, body) : body.append(noModelRun())],
    ["Direct forecast", body => directView(q, d, body)],
    ["Human forecasts", body => humanView(q, d, body)],
    ["Scenarios", body => scenarioText(d, body)],
    observed && ["Outcomes", body => body.append(observed)],
  ].filter(Boolean));
  document.getElementById("question-id").append(" ", detailedTag(q));
  if (!d) { dialogChart(shown(q)); return; }
  // The chart shows every date (not only the card's near or long term), the current forecast,
  // and the picked date shaded. A click picks the nearest date, and the scenario of a line clicked.
  const redrawChart = dialogChart(shown(q), () => ({ view: "now", term: "long", years: d.years, picked: ds.year, endValues: false,
    onPick: (year, series) => {
      ds.year = year;
      if (series && d.sectors.ensemble[series]) ds.scen = series;
      redrawChart();
      const content = document.getElementById("question-content");
      if (content.querySelector(".bar-chart")) { content.replaceChildren(); builtView(q, d, content, ds); }
    } }));
}

// A row of buttons choosing one of `options` ([value, text]) for `key` of `ds`; picking one calls redraw.
function choose(ds, key, label, options, redraw) {
  return h("div", { class: "seg", role: "group", "aria-label": label }, h("span", { class: "lab" }, label),
    options.map(([value, text]) => h("button", { type: "button", "aria-pressed": String(ds[key] === value),
      onclick: ev => { ds[key] = value; for (const b of ev.currentTarget.parentNode.querySelectorAll("button")) b.setAttribute("aria-pressed", String(b === ev.currentTarget)); redraw(); } }, text)));
}

// ── How it's built ──────────────────────────────────────────────────────────
const MEASURES = {
  growth: { label: "Industry growth", unit: "% per year", decimals: 1,
    about: "Each industry's growth in real value added, in % per year." },
  contribution: { label: "Contribution to GDP growth", unit: "pp", suffix: " pp", signed: true, decimals: 2,
    about: "How many percentage points (pp) of GDP growth each industry accounts for." },
};
// A measure's value as text: signed ("+0.43", "−0.12") and with its unit where fmt adds none
// ("+0.43 pp"). bare: without the unit.
function measureText(m, v, bare) {
  if (v == null) return "–";
  const sign = v < 0 ? "−" : v > 0 && m.signed ? "+" : "";
  return sign + fmt(m, Math.abs(v), bare) + (!bare && m.suffix ? m.suffix : "");
}

// ds: the dialog's choices (detailedDialog), shared with its chart.
function builtView(q, d, body, ds) {
  const chart = h("div", { class: "bar-chart" }), flow = h("div");
  const redraw = () => { sectorBars(q, d, ds, chart); diagram(q, d, ds, flow); };
  body.append(
    h("p", { class: "lede" }, `Each model forecasts the real output and prices of ${d.industries.length} industries. GDP growth is computed from them in ${d.worlds.toLocaleString("en-US")} simulated economies per model and scenario.`),
    h("div", { class: "dialog-controls" },
      choose(ds, "scen", "Scenario", CONDITIONS.filter(c => d.sectors.ensemble[c.id]).map(c => [c.id, c.label.replace(" progress", "")]), redraw),
      choose(ds, "measure", "Show", Object.entries(MEASURES).map(([k, m]) => [k, m.label]), redraw),
      h("p", { class: "picked-period" }, "Period: ", h("b", {}, periodName(ds.year)),
        h("span", {}, " · click a date on the chart above to choose another"))),
    h("h3", {}, "Forecasts by industry"), chart,
    h("h3", {}, "From the industries to GDP growth"), flow);
  redraw();
}

// The industries as horizontal bars from zero, largest first: the ensemble's median, with its
// 80% range as a whisker. Clicking an industry opens each model's reasoning for it right below
// its row; clicking it again closes it.
function sectorBars(q, d, ds, box) {
  const m = MEASURES[ds.measure], sc = conditionOf(ds.scen), yi = d.years.indexOf(ds.year);
  const cells = d.sectors.ensemble[ds.scen][ds.measure];
  const rows = d.industries.map((ind, k) => ({ ind, k, c: cells[k][yi] })).filter(r => r.c)
    .sort((a, b) => b.c.p50 - a.c.p50);
  const values = rows.flatMap(r => [r.c.p10, r.c.p90, r.c.p50]).filter(v => v != null);
  const lo = Math.min(0, ...values), hi = Math.max(0, ...values), span = hi - lo || 1;
  const at = v => ((v - lo) / span * 100).toFixed(2) + "%";
  const tip = h("div", { class: "tip", hidden: "" });
  box.replaceChildren(
    h("p", { class: "note" }, `${m.about} Bars are the panel's median; whiskers its 80% prediction interval. Click an industry to see each model's reasoning.`),
    h("div", { class: "bars", role: "group", "aria-label": `${m.label} by industry` },
      rows.map(({ ind, c }) => {
        const open = ind.id === ds.industry;
        const range = `${measureText(m, c.p10, true)} to ${measureText(m, c.p90)}`;
        const label = `${ind.name}: ${measureText(m, c.p50)} (80% range ${range})`;
        const show = ev => {
          tip.replaceChildren(h("b", {}, ind.name), tipRow("Median", measureText(m, c.p50)), tipRow("80% range", range));
          tip.hidden = false;
          const area = box.getBoundingClientRect(), row = ev.currentTarget.getBoundingClientRect();
          tip.style.left = Math.max(0, Math.min(area.width - tip.offsetWidth, row.left - area.left + row.width * 0.45)) + "px";
          tip.style.top = (row.bottom - area.top + 4) + "px";
        };
        return [h("button", { type: "button", class: "bar-row", "aria-expanded": String(open), "aria-label": label,
          onpointerenter: show, onfocus: show, onpointerleave: () => { tip.hidden = true; }, onblur: () => { tip.hidden = true; },
          onclick: ev => {
            ds.industry = open ? null : ind.id;
            const top = ev.currentTarget.getBoundingClientRect().top;
            sectorBars(q, d, ds, box);
            // Keep the clicked row where it was, and focused, though a panel above it may have closed.
            const again = [...box.querySelectorAll(".bar-row")].find(b => b.dataset.industry === ind.id);
            again?.closest("#question-dialog")?.scrollBy(0, again.getBoundingClientRect().top - top);
            again?.focus({ preventScroll: true });
          }, "data-industry": ind.id },
          h("span", { class: "bar-name" }, ind.name),
          h("span", { class: "bar-track" },
            h("i", { class: "bar-zero", style: `left: ${at(0)}` }),
            h("i", { class: "bar-fill" + (c.p50 < 0 ? " neg" : ""), style: `left: ${at(Math.min(0, c.p50))}; width: ${(Math.abs(c.p50) / span * 100).toFixed(2)}%; background: ${sc.color}` }),
            c.p10 != null && c.p90 != null && h("i", { class: "bar-range", style: `left: ${at(c.p10)}; width: calc(${at(c.p90)} - ${at(c.p10)})` })),
          h("span", { class: "bar-value mono" }, measureText(m, c.p50))),
          open && rationale(q, d, ds)];
      })),
    tip);
}

// Each model's reasoning for the chosen industry's output (asked once per scenario, for every year together).
function rationale(q, d, ds) {
  const k = d.industries.findIndex(i => i.id === ds.industry), m = MEASURES[ds.measure], yi = d.years.indexOf(ds.year);
  const scenarios = ds.scen === "unconditional" ? SCEN : [conditionOf(ds.scen)];
  const items = d.models.flatMap(label => scenarios.map(sc => {
    const text = d.rationales[label]?.[sc.id]?.[ds.industry];
    const median = d.sectors.models[label]?.[sc.id]?.[ds.measure]?.[k]?.[yi];
    return text && h("details", { class: "model-rationale" },
      h("summary", {}, label, scenarios.length > 1 && ` · ${sc.label}`,
        median != null && h("span", { class: "mono rationale-value" }, ` ${measureText(m, median)} in ${periodName(ds.year)}`)),
      h("p", {}, text));
  })).filter(Boolean);
  if (items[0]) items[0].open = true;
  return h("div", { class: "why", role: "region", "aria-label": `Why: ${d.industries[k].name}` },
    h("p", { class: "note" }, "Each model's reasoning for this industry's output, prices and productivity, written once per scenario for every year."
      + (scenarios.length > 1 ? " The unconditional forecast mixes the three scenarios by each model's probabilities." : "")),
    ...(items.length ? items : [h("p", {}, "No reasoning recorded for this industry.")]));
}

// Each computed box's equation, keyed by the box's id in the diagram: a label, the equation as
// MathML (every current browser draws it natively, so no library is needed), and the boxes it
// uses, which the diagram highlights while the equation is shown.
// A few helpers keep it readable. v("Q", "i,t") is Q with the subscript i,t.
const EQUATIONS = (() => {
const mathTokens = s => s.split(/([,−])/).filter(Boolean).map(t =>
  /^[,−]$/.test(t) ? `<mo>${t}</mo>` : /^\d+$/.test(t) ? `<mn>${t}</mn>` : `<mi>${t}</mi>`).join("");
const v = (name, sub) => sub ? `<msub><mi>${name}</mi><mrow>${mathTokens(sub)}</mrow></msub>` : `<mi>${name}</mi>`;
const mo = x => `<mo>${x}</mo>`;
const frac = (top, bottom) => `<mfrac><mrow>${top}</mrow><mrow>${bottom}</mrow></mfrac>`;
const sum = (index, body) => `<munder><mo>∑</mo><mi>${index}</mi></munder><mrow>${body}</mrow>`;
const ratio = (top, bottom) => `<mrow>${top}<mo>/</mo>${bottom}</mrow>`;    // inside a fraction, where a stacked one is tiny
const industryValue = `${v("N", "i,2025")}${mo("·")}${v("Q", "i,t")}${mo("·")}${v("P", "i,t")}`;
return {
  w: { uses: ["Q", "P", "N0"],
    label: "Each industry's share of nominal GDP: its nominal value added, its 2025 value moved by its real output and its price, over the sum across industries.",
    math: `${v("w", "i,t")}${mo("=")}${frac(v("N", "i,t"), sum("j", v("N", "j,t")))}<mo>,</mo><mspace width="1.5em"></mspace>`
      + `${v("N", "i,t")}${mo("=")}${industryValue}` },
  gi: { uses: ["Q"],
    label: "Each industry's growth: the average annual growth of its real value added since the previous date. Δ is the years since then: 1 to 2030, then 5.",
    math: `${v("g", "i,t")}${mo("=")}<msup><mrow>${mo("(")}${frac(v("Q", "i,t"), v("Q", "i,t−Δ"))}${mo(")")}</mrow>`
      + `${ratio("<mn>1</mn>", "<mi>Δ</mi>")}</msup>${mo("−")}<mn>1</mn>` },
  c: { uses: ["gi", "w"],
    label: "Each industry's contribution to GDP growth: its growth times its share of nominal GDP, averaged over the start and the end of the period. The contributions add up to about real GDP growth (not exactly, since real GDP is chained).",
    math: `${v("c", "i,t")}${mo("=")}${v("g", "i,t")}${mo("·")}${frac(`${v("w", "i,t−Δ")}${mo("+")}${v("w", "i,t")}`, "<mn>2</mn>")}` },
  N: { uses: ["Q", "P", "N0"],
    label: "Nominal GDP: the sum of the industries' nominal value added.",
    math: `${v("N", "t")}${mo("=")}${sum("i", industryValue)}` },
  G: { uses: ["w", "Q"],
    label: "Real GDP, chained from date to date (a Fisher index): each industry's real output growth, weighted by its share at the start of the step and at its end.",
    math: `${frac(v("G", "t"), v("G", "t−Δ"))}${mo("=")}<msqrt>${frac(
      sum("i", v("w", "i,t−Δ") + mo("·") + ratio(v("Q", "i,t"), v("Q", "i,t−Δ"))),
      sum("i", v("w", "i,t") + mo("·") + ratio(v("Q", "i,t−Δ"), v("Q", "i,t"))))}</msqrt>` },
  g: { uses: ["G"],
    label: "Real GDP growth, the average annual rate since the previous date. Δ is the years since then: 1 to 2030, then 5.",
    math: `${v("g", "t")}${mo("=")}<msup><mrow>${mo("(")}${frac(v("G", "t"), v("G", "t−Δ"))}${mo(")")}</mrow>`
      + `${ratio("<mn>1</mn>", "<mi>Δ</mi>")}</msup>${mo("−")}<mn>1</mn>` },
};
})();

// The computation, left to right: the forecasts, the totals computed from them, GDP growth.
function diagram(q, d, ds, box) {
  const yi = d.years.indexOf(ds.year), med = d.diagram[ds.scen] || {};
  const hint = () => h("p", { class: "eq-hint" }, "Select a variable to see its equation.");
  const eq = h("div", { class: "eq", "aria-live": "polite" }, hint());
  // Show a box's equation below the diagram and mark the boxes it uses; null puts the hint back.
  const explain = id => {
    const e = EQUATIONS[id];
    for (const el of box.querySelectorAll(".node")) {
      el.classList.toggle("active", el.dataset.node === id);
      el.classList.toggle("uses", !!e?.uses.includes(el.dataset.node));
    }
    if (!e) { eq.replaceChildren(hint()); return; }
    const shown = document.createElement("div");
    shown.innerHTML = `<math display="block">${e.math}</math>`;
    eq.replaceChildren(h("p", {}, e.label), shown.firstElementChild);
  };
  // A box with an equation shows it while the pointer is over it or it has focus. A tap shows
  // it too, and it stays until another box is tapped (a touch "leaves" as soon as it lifts).
  const node = (id, kind, sym, name, value, unit) => h("div", { class: `node ${kind}`, "data-node": id,
    ...(EQUATIONS[id] && { tabindex: 0, role: "button", "aria-label": `${name}: show its equation`,
      onpointerenter: () => explain(id), onfocus: () => explain(id), onclick: () => explain(id),
      onpointerleave: ev => { if (ev.pointerType !== "touch") explain(null); }, onblur: () => explain(null) }) },
    h("div", { class: "node-name" }, sym && h("span", { class: "sym" }, sym), name),
    h("div", { class: "node-value mono" }, value), unit && h("div", { class: "node-unit" }, unit));
  const n = `${d.industries.length} industries`;
  box.replaceChildren(
    h("p", { class: "note" }, `Real GDP grows as the industries' real output grows, each weighted by its share of the economy's value; the shares move with each industry's prices. Panel medians, ${conditionOf(ds.scen).label.toLowerCase()}, ${periodName(ds.year)}. Each box is a median, so the boxes need not combine exactly; the equations hold in each simulated economy.`),
    h("div", { class: "flow", role: "group", "aria-label": "How real GDP growth is computed" },
      h("div", { class: "flow-col" }, h("div", { class: "flow-head" }, "Forecast by each model"),
        node("Q", "input", "Q", "Real value added", n, "index, 2025 = 1"),
        node("P", "input", "P", "Price of value added", n, "index, 2025 = 1"),
        node("N0", "input", "N₂₀₂₅", "Value added in 2025", n, "US$ billions")),
      h("div", { class: "flow-col" }, h("div", { class: "flow-head" }, "Computed"),
        // (the two measures the bar chart above shows, then the totals real GDP growth comes from)
        node("gi", "computed", "gᵢ", "Industry growth", n, "% per year"),
        node("w", "computed", "w", "Share of nominal GDP", n),
        node("c", "computed", "c", "Contribution to GDP growth", n, "percentage points"),
        node("N", "computed", "N", "Nominal GDP", fmt({ unit: "US$", decimals: 1 }, med.nominal_gdp?.[yi + 1]), "US$ trillions"),
        node("G", "computed", "G", "Real GDP", fmt({ unit: "", decimals: 3 }, med.gdp_index?.[yi + 1]), "index, 2025 = 1")),
      h("div", { class: "flow-col" }, h("div", { class: "flow-head" }, "Outcome"),
        node("g", "outcome", "g", "Real GDP growth", fmt(q, d.ensemble[ds.year]?.[ds.scen]?.p50), horizonLabel(q, ds.year)))),
    eq);
}

// ── Forecasts ───────────────────────────────────────────────────────────────
function forecastTables(q, d, body) {
  const head = h("thead", {}, h("tr", {}, h("th", {}, "Date"), CONDITIONS.map(c => h("th", {}, c.label.replace(" progress", "")))));
  const group = (title, by, bold) => h("tbody", {},
    h("tr", { class: "source-group" }, h("th", { colspan: 5, scope: "rowgroup" }, title)),
    d.years.map(y => h("tr", {}, h("td", {}, bold ? h("b", {}, periodName(y)) : periodName(y)),
      CONDITIONS.map(c => h("td", { class: "mono" }, cellText(q, by[y]?.[c.id]))))));
  body.append(h("p", { class: "note" }, `Real GDP growth, % per year: the median and, in brackets, the 80% range. Run of ${formatRunDate(d.date)}.`),
    h("div", { class: "scroll" }, h("table", { class: "tv" }, head, group("Model panel", d.ensemble, true),
      d.models.map(label => group(label, d.by_model[label] || {})))));
}

// ── Direct forecast ─────────────────────────────────────────────────────────
function directView(q, d, body) {
  const ds = { scen: "unconditional" };
  const out = h("div");
  const draw = () => {
    const rows = q.horizons.map(z => ({ z, built: d?.ensemble[z.id]?.[ds.scen], direct: q.ensemble[z.id]?.[ds.scen] }));
    out.replaceChildren(compareChart(q, rows, conditionOf(ds.scen)),
      h("div", { class: "scroll" }, h("table", { class: "tv" },
        h("thead", {}, h("tr", {}, h("th", {}, "Date"), h("th", {}, "Detailed"), h("th", {}, "Direct"), h("th", {}, "Detailed − direct"))),
        h("tbody", {}, rows.map(({ z, built, direct }) => h("tr", {}, h("td", {}, periodName(z.id)),
          h("td", { class: "mono" }, cellText(q, built)), h("td", { class: "mono" }, cellText(q, direct)),
          h("td", { class: "mono" }, built?.p50 != null && direct?.p50 != null ? missText(q, built.p50 - direct.p50) : "–")))))));
  };
  // (append prints a false; h() is what skips one)
  body.append(...[
    h("p", { class: "lede" }, "The panel is also asked for GDP growth directly, in the survey's own call, which asks about no industries. Where the two disagree, a model's view of the whole economy and its views of the parts do not fit together."),
    h("details", { class: "wording" }, h("summary", {}, "The question asked"),
      h("p", {}, q.stem + "\n" + q.horizons.map(z => "• " + z.text).join("\n")), h("p", {}, q.details)),
    h("div", { class: "dialog-controls" }, choose(ds, "scen", "Scenario", CONDITIONS.map(c => [c.id, c.label.replace(" progress", "")]), draw)),
    out, !d && noModelRun(),
    h("h3", {}, "Each model's reasoning for its direct forecast"), ...rationales(q)].filter(Boolean));
  draw();
}

// The two forecasts at each date: the detailed one filled, the direct one a ring, each with its 80% range.
function compareChart(q, rows, sc) {
  const box = h("div", { class: "chart compare" });
  const marks = rows.flatMap(r => [r.built, r.direct]).filter(c => c?.p50 != null);
  if (!marks.length) return box;
  const ys = marks.flatMap(c => [c.p10, c.p50, c.p90]).filter(v => v != null);
  requestAnimationFrame(() => {
    const f = frame(box, q, "compare", -0.5, rows.length - 0.5, ys), { svg, X, Y } = f;
    svg.setAttribute("aria-label", `Real GDP growth, detailed and direct forecasts, ${sc.label}. The table below has the values.`);
    rows.forEach((r, i) => {
      f.tick(i, periodName(r.z.id));
      for (const [c, dx, ring] of [[r.built, -6, false], [r.direct, 6, true]]) {
        if (c?.p50 == null) continue;
        if (c.p10 != null && c.p90 != null) svg.append(s("line", { x1: X(i) + dx, x2: X(i) + dx, y1: Y(c.p10), y2: Y(c.p90), stroke: sc.color, "stroke-width": 2, opacity: .5, "stroke-linecap": "round" }));
        svg.append(s("circle", { cx: X(i) + dx, cy: Y(c.p50), r: 5, fill: ring ? "var(--panel)" : sc.color, stroke: ring ? sc.color : "var(--panel)", "stroke-width": 2 }));
      }
    });
    if (Y(0) > f.m.t && Y(0) < f.H - f.m.b) svg.append(s("line", { x1: f.m.l, x2: f.W - f.m.r, y1: Y(0), y2: Y(0), stroke: "var(--line)" }));
    box.replaceChildren(svg, h("div", { class: "legend" },
      h("span", {}, h("i", { class: "dot-key", style: `background: ${sc.color}` }), "Detailed (built from industries)"),
      h("span", {}, h("i", { class: "dot-key ring", style: `border-color: ${sc.color}` }), "Direct (asked as one number)"),
      h("span", {}, "Lines: 80% ranges")));
  });
  return box;
}

// ── Human forecasts ─────────────────────────────────────────────────────────
function humanView(q, d, body) {
  const sq = (D.survey_questions || []).find(x => x.id === q.survey_question);
  const windows = { "2030": "2025–2029", "2050": "2045–2049" };
  const cols = CONDITIONS;
  const humanRow = (panel, hz) => h("tr", {}, h("th", { scope: "row" }, panel.label), cols.map(c => {
    const at = stat => humanCell(q.survey_question, hz, c.id, panel.id, stat);
    const median = at("p50");
    if (!median) return h("td", {}, "–");
    const lo = at("p10"), hi = at("p90");
    return h("td", { class: "mono" }, withRange(q, Number(median.value), lo && Number(lo.value), hi && Number(hi.value)) + " (n=" + median.respondents + ")");
  }));
  const tables = Object.keys(windows).map(hz => h("div", { class: "scroll" }, h("table", { class: "tv" },
    h("thead", {}, h("tr", {}, h("th", {}, `${hz}: growth over ${windows[hz]}`), cols.map(c => h("th", {}, c.label.replace(" progress", ""))))),
    h("tbody", {},
      h("tr", { class: "source-group" }, h("th", { colspan: 5, scope: "rowgroup" }, "Model forecasts", forecastDate(d && formatRunDate(d.date)))),
      h("tr", {}, h("td", {}, h("b", {}, "Detailed, restated")), cols.map(c => h("td", { class: "mono" }, cellText(q, d?.human[hz]?.[c.id])))),
      h("tr", { class: "source-group" }, h("th", { colspan: 5, scope: "rowgroup" }, "Human forecasts", forecastDate(humanSurveyDate))),
      HUMAN_PANELS.map(panel => humanRow(panel, hz))))));
  body.append(...[
    h("p", { class: "lede" }, "The human experts answered the survey's own GDP question, which asks for average growth over five years. The detailed forecast is restated for the same windows."),
    sq && h("details", { class: "wording" }, h("summary", {}, "The question the experts answered"),
      h("p", {}, sq.stem + "\n" + sq.horizons.map(z => "• " + z.text).join("\n")), h("p", {}, sq.details)),
    ...tables,
    h("p", { class: "note" }, "The survey's question resolves on the annual growth rates of the five years before its date: 2025 to 2029 for 2030, so growth from 2024 to 2029. "
      + (d?.human.growth_2025 != null ? `For 2030 the detailed forecast is exact: 2025's published growth (${fmt(q, d.human.growth_2025)}) and the forecast growth from 2025 to 2029. `
        : "For 2030 the restatement needs 2025's published growth, which the page's record does not have yet. ")
      + "For 2050 it is approximate: the detailed forecast's nearest window, 2046 to 2050, is one year later than the survey's."),
    !d && noModelRun()].filter(Boolean));
}

// ── Scenarios ───────────────────────────────────────────────────────────────
function scenarioText(d, body) {
  const t = D.scenario_text || {};
  body.append(...[t.preamble && h("p", {}, t.preamble),
    ...(t.items || []).map(sc => h("section", { class: "scenario" }, h("h3", {}, sc.label),
      h("dl", {}, sc.indicators.map(i => [h("dt", {}, i.name), h("dd", {}, i.text)])))),
    t.footnote && h("p", { class: "note" }, t.footnote)].filter(Boolean));
  const probs = d?.probabilities || {};
  const rows = [["Model panel", probs.ensemble], ...d?.models.map(label => [label, probs[label]]) || []].filter(([, p]) => p);
  if (rows.length) body.append(h("h3", {}, "How likely each model finds them"),
    h("p", { class: "note" }, "From the detailed forecast's run. The unconditional detailed forecast mixes each model's scenarios by these probabilities."),
    h("div", { class: "scroll" }, h("table", { class: "tv" },
      h("thead", {}, h("tr", {}, h("th", {}, "Probability"), SCEN.map(sc => h("th", {}, sc.label)))),
      h("tbody", {}, rows.map(([label, p]) => h("tr", {}, h("td", {}, label), SCEN.map(sc => h("td", { class: "mono" }, p[sc.id] == null ? "–" : Math.round(p[sc.id]) + "%"))))))));
}
