import { Legend, type LegendItem } from "@fri/dashboard-ui";
import { Empty, Featured, ForecastCard, type ForecastRow, formatDate, navigate, Segmented, setParam, withParam } from "@fri/dashboard-ui/shell";
import { Chart } from "./Chart.tsx";
import { fmt, GDP, HEADLINE, horizonOf, HUMAN_PANELS, type Model, type Question, SCEN, type Section, type Settings, UNCOND, val, whenOf } from "./model.ts";
import { Progress } from "./Progress.tsx";

export type OpenQuestion = (id: string, opener: HTMLElement) => void;

interface Props {
  model: Model;
  settings: Settings;
  open: OpenQuestion;
}

/** "per year" for "% per year": what follows a figure that already shows its % sign. */
const unitWord = (q: Question) => (q.unit.startsWith("%") ? q.unit.slice(1).trim() : q.unit);

/** "80% range: 1.3% to 4.7%", where the forecast has both ends. */
function range(q: Question, hz: string, scenario: string): string | undefined {
  const p10 = val(q, hz, scenario, "p10");
  const p90 = val(q, hz, scenario, "p90");
  return p10 != null && p90 != null ? `80% range: ${fmt(q, p10)} to ${fmt(q, p90)}` : undefined;
}

/**
 * What a chart's marks mean. `history` is the run-by-run view; `interval` is
 * the 80% range's entry, or false for a question the survey asks no range on.
 * A forecast line's entry has the class "series": the dialog leaves those out
 * when its chart names each line at its end.
 */
export function legendItems(model: Model, s: Settings, questions: Question[], history: boolean, interval: string | false): LegendItem[] {
  const shown = (q: Question) => q.horizons.filter((z) => (history ? z.id === horizonOf(model, q, s) : model.terms[s.term].includes(z.id)));
  const items: LegendItem[] = history ? [] : [{ label: "Published series", color: "var(--ink)", marker: "line" }];
  // (only with a run: before the first, no line is drawn to name)
  const line = (label: string) => (model.blob.latest ? <span className="series">{label}</span> : label);
  if (s.split) {
    for (const sc of SCEN) items.push({ label: line(sc.label), color: sc.color, marker: "line" });
    // On hover only, so the legend says so.
    if (interval) items.push({ label: "80% range on hover, where available", marker: "none" });
  } else {
    items.push({ label: line("Ensemble forecast, unconditional"), color: UNCOND.color, marker: "dash" });
    if (interval) items.push({ label: interval, color: "var(--range)", marker: "band" });
  }
  if (history) {
    if (questions.some((q) => shown(q).some((z) => z.actual))) items.push({ label: "Outcome", color: "var(--ink)", marker: "line" });
  } else if (questions.some((q) => shown(q).some((z) => z.actual && z.asked))) {
    items.push({ label: "Forecast for a date whose outcome is in", color: "var(--ink-soft)", marker: "ring" });
  }
  const series = s.split ? SCEN : [UNCOND];
  for (const panel of HUMAN_PANELS) {
    const available = questions.some((q) => shown(q).some((z) => series.some((sc) => model.human(q.id, z.id, sc.id, panel.id))));
    if (available)
      items.push({
        label: (
          <>
            <i className={"survey-dot " + panel.id} />
            {panel.label}
          </>
        ),
        marker: "none",
      });
  }
  return items;
}

/** Before the first run. */
const NoRun = () => (
  <section className="chart-card">
    <Empty>The first run will fill this page.</Empty>
  </section>
);

export function Forecasts({ model, settings: s, open }: Props) {
  const { blob } = model;
  // Before the first run the human panel's forecasts are still drawn.
  if (!blob.latest && !blob.human?.length) return <NoRun />;
  return (
    <>
      <div className="page-controls">
        <Segmented
          label="Forecast shown"
          options={[
            { id: "uncond", label: "Unconditional" },
            { id: "cond", label: "Conditional on AI progress" },
          ]}
          value={s.split ? "cond" : "uncond"}
          onChange={(id) => setParam("shown", id === "uncond" ? id : null)}
        />
        <Segmented
          label="Horizon"
          options={[
            { id: "near", label: "Near-term" },
            { id: "long", label: "Long-term" },
          ]}
          value={s.term}
          // A new term starts at its last year.
          onChange={(id) => navigate(withParam("year", null, withParam("horizon", id === "near" ? id : null)), { replace: true })}
        />
      </div>
      {!blob.latest && <NoRun />}
      <FeaturedGdp model={model} settings={s} open={open} />
      <Indicators model={model} settings={s} open={open} section="headline" title="Headline indicators" questions={model.headline} />
      <Indicators model={model} settings={s} open={open} section="other" title="Other indicators" questions={model.other} />
      <Progress model={model} />
    </>
  );
}

/** One section of cards, with its own Current or History view. */
function Indicators({ model, settings: s, open, section, title, questions }: Props & { section: Section; title: string; questions: Question[] }) {
  const history = s.history.has(section);
  const years = model.terms[s.term];
  function show(view: "now" | "history") {
    const sections = (["headline", "other"] as const).filter((other) => (other === section ? view === "history" : s.history.has(other)));
    setParam("history", sections.join(",") || null);
  }
  if (!questions.length) return null;
  return (
    <section>
      <div className="section-head">
        <div>
          <h2>{title}</h2>
          {history && <p className="sub">{"Ensemble forecast by run" + (model.rule.change ? ` · Methodology update: ${formatDate(model.rule.change)}` : "")}</p>}
        </div>
        <div className="actions">
          {history && years.length > 1 && (
            <label className="year-choice">
              Forecast for
              <select value={s.year} onChange={(event) => setParam("year", event.target.value === years.at(-1) ? null : event.target.value)}>
                {years.map((year) => (
                  <option key={year}>{year}</option>
                ))}
              </select>
            </label>
          )}
          <Segmented
            label="View"
            showLabel={false}
            joined
            options={[
              { id: "now", label: "Current" },
              { id: "history", label: "History" },
            ]}
            value={history ? "history" : "now"}
            onChange={show}
          />
        </div>
      </div>
      <div className="section-legend">
        <Legend items={legendItems(model, s, questions, history, "80% range, where available")} />
      </div>
      <div className="grid3">
        {questions.map((q) => (
          <IndicatorCard key={q.id} model={model} settings={s} open={open} q={q} />
        ))}
      </div>
    </section>
  );
}

/** One question: its forecast for the chosen year, by scenario or unconditional, and its chart. */
function IndicatorCard({ model, settings: s, open, q }: Props & { q: Question }) {
  const headline = HEADLINE[q.id];
  const hz = horizonOf(model, q, s);
  const rows: ForecastRow[] = !hz
    ? []
    : s.split
      ? SCEN.map((sc) => ({
          label: (
            <>
              <i className="key" style={{ background: sc.color }} />
              {sc.label.replace(" progress", "")}
            </>
          ),
          value: val(q, hz, sc.id),
          text: fmt(q, val(q, hz, sc.id)),
        }))
      : [{ label: "Ensemble forecast", value: val(q, hz, UNCOND.id), text: fmt(q, val(q, hz, UNCOND.id)), note: range(q, hz, UNCOND.id) }];
  return (
    <ForecastCard
      id={q.id}
      title={headline?.[0] ?? q.short}
      when={hz && whenOf(q, hz)}
      meta={headline?.[1] ?? (s.split ? "Ensemble forecast by scenario" : "Unconditional")}
      rows={rows}
      chart={<Chart model={model} q={q} settings={s} size={headline ? "headline" : "mini"} />}
      // A plain "%" says no more than the values do.
      foot={q.unit === "%" ? undefined : q.unit}
      onOpen={(opener) => open(q.id, opener)}
    />
  );
}

/** Real GDP growth for the chosen year, above the rest, with its timeline. */
function FeaturedGdp({ model, settings: s, open }: Props) {
  const q = model.blob.questions.find((question) => question.id === GDP);
  const hz = q && horizonOf(model, q, s);
  const value = q && hz ? val(q, hz, s.split ? "moderate" : UNCOND.id) : undefined;
  if (!q || !hz || value == null) return null;
  const slow = val(q, hz, "slow");
  const rapid = val(q, hz, "rapid");
  const interval = range(q, hz, UNCOND.id);
  const say = s.split ? slow != null && rapid != null && `Slow ${fmt(q, slow)} · Rapid ${fmt(q, rapid)}` : interval;
  return (
    <Featured
      id="featured"
      title={HEADLINE[GDP]![0]}
      when={whenOf(q, hz)}
      value={fmt(q, value)}
      meta={["Ensemble forecast", s.split ? "moderate progress" : "unconditional", unitWord(q)].filter(Boolean).join(" · ")}
      say={say}
      // Always the timeline: the featured card has no History view.
      chart={<Chart model={model} q={q} settings={{ ...s, history: new Set() }} size="headline" />}
      onOpen={(opener) => open(GDP, opener)}
    />
  );
}
