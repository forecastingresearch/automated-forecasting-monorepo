import { type DialogContent, type DialogView, Legend, Rationales } from "@fri/dashboard-ui";
import { Chart } from "./Chart.tsx";
import { legendItems } from "./Forecasts.tsx";
import {
  type Cell,
  fmt,
  type Forecasts,
  horizonOf,
  HUMAN_DATES,
  HUMAN_PANELS,
  missText,
  type Model,
  type Outcome,
  outcomeOf,
  type Question,
  rangeText,
  runFor,
  SCEN,
  scoreable,
  sectionOf,
  type Settings,
  UNCOND,
  updated,
  val,
  whenOf,
} from "./model.ts";

const COLUMNS = [UNCOND, ...SCEN];
const heading = (label: string) => label.replace(" progress", "");

/** Every question in page order, for Previous and Next. */
const questionIds = (model: Model) => [...model.headline, ...model.other].map((q) => q.id);

/**
 * "2.4% (2.1 to 2.8)": a forecast and its 80% range where it has one. A narrow
 * column puts the range on its own line. A human figure's respondents go under it.
 */
function figure(q: Question, cell: Cell | undefined, respondents?: string) {
  if (cell?.p50 == null) return "–";
  const range = rangeText(q, cell.p10, cell.p90);
  return (
    <>
      {fmt(q, cell.p50)}
      {range && <> <span className="part">{range}</span></>}
      {respondents && <small className="sample-size">n={respondents}</small>}
    </>
  );
}

/** One target year: the ensemble forecast, each model's, and the human panels', by scenario. Null without any. */
function yearTable(model: Model, q: Question, hz: string) {
  const run = runFor(q, hz);
  const ensemble = COLUMNS.some((sc) => val(q, hz, sc.id) != null);
  const models = Object.entries((run?.models ?? {}) as Record<string, Forecasts>).filter(([, forecasts]) => COLUMNS.some((sc) => forecasts[hz]?.[sc.id]?.p50 != null));
  const panels = HUMAN_PANELS.filter((panel) => COLUMNS.some((sc) => model.human(q.id, hz, sc.id, panel.id)));
  if (!ensemble && !models.length && !panels.length) return null;
  const group = (title: string, date: string | undefined) => (
    <tr className="source-group">
      <th colSpan={5} scope="rowgroup">
        {title}
        <small className="forecast-date">{date}</small>
      </th>
    </tr>
  );
  const cells = (cell: (scenario: string) => Cell | undefined) =>
    COLUMNS.map((sc) => (
      <td key={sc.id} className="n">
        {figure(q, cell(sc.id))}
      </td>
    ));
  return (
    <div className="table-wrap" key={hz}>
      <table className="table year-table">
        <thead>
          <tr>
            <th>{hz}</th>
            {COLUMNS.map((sc) => (
              <th key={sc.id} className="n">
                {heading(sc.label)}
              </th>
            ))}
          </tr>
        </thead>
        {(ensemble || models.length > 0) && (
          <tbody>
            {group("Model forecasts", run && updated(run.date))}
            {ensemble && (
              <tr>
                <td>
                  <b>Ensemble forecast</b>
                </td>
                {cells((scenario) => (q.ensemble as Forecasts)[hz]?.[scenario])}
              </tr>
            )}
            {models.map(([label, forecasts]) => (
              <tr key={label}>
                <td>{label}</td>
                {cells((scenario) => forecasts[hz]?.[scenario])}
              </tr>
            ))}
          </tbody>
        )}
        {panels.length > 0 && (
          <tbody>
            {group("Human forecasts", HUMAN_DATES)}
            {panels.map((panel) => (
              <tr key={panel.id}>
                <th scope="row">{panel.label}</th>
                {COLUMNS.map((sc) => {
                  const at = (stat: string) => model.human(q.id, hz, sc.id, panel.id, stat);
                  const number = (stat: string) => at(stat) && Number(at(stat)!.value);
                  return (
                    <td key={sc.id} className="n">
                      {figure(q, { p10: number("p10"), p50: number("p50"), p90: number("p90") }, at("p50")?.respondents)}
                    </td>
                  );
                })}
              </tr>
            ))}
          </tbody>
        )}
      </table>
    </div>
  );
}

/** Each date whose outcome is in: the outcome, and every forecast with its miss. */
function Outcomes({ model, q }: { model: Model; q: Question }) {
  const { blob } = model;
  const revised = blob.latest_realized_scenario != null && blob.latest_realized_scenario !== blob.realized_scenario;
  const rows = q.horizons.flatMap((z) => {
    const actual = outcomeOf(z);
    if (!actual) return [];
    const releases = actual.revisions ?? [actual];
    const shown: [string, Outcome][] = [["First published", releases[0]!]];
    if (releases.length > 1 || revised) shown.push(["Latest revised", releases.at(-1)!]);
    return shown.map(([label, outcome], index) => ({ z, label, outcome, latest: index === 1 }));
  });
  return (
    <div className="table-wrap">
      <table className="table">
        <thead>
          <tr>
            <th>Target</th>
            <th>Release</th>
            <th className="n">Outcome</th>
            {COLUMNS.map((sc) => (
              <th key={sc.id} className="n">
                {heading(sc.label)}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map(({ z, label, outcome, latest }) => (
            <tr key={z.id + label}>
              <td>{z.id}</td>
              <td>{outcome.vintage ? `${label} · ${outcome.vintage}` : "First observed"}</td>
              <td className="n">{fmt(q, outcome.value)}</td>
              {COLUMNS.map((sc) => {
                const v = val(q, z.id, sc.id);
                return (
                  <td key={sc.id} className="n">
                    {v == null ? "–" : scoreable(blob, sc.id, latest) ? `${fmt(q, v)} (${missText(q, v - outcome.value)})` : fmt(q, v)}
                  </td>
                );
              })}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

/** What the dialog shows for one question: its forecast, its chart, and the tabs under them. */
export function questionDialog(model: Model, settings: Settings, id: string, go: (id: string) => void): DialogContent | null {
  const { blob } = model;
  const q = blob.questions.find((question) => question.id === id);
  if (!q) return null;
  const hz = horizonOf(model, q, settings);
  const scenario = settings.split ? SCEN[1]! : UNCOND;
  const value = hz ? val(q, hz, scenario.id) : undefined;
  const run = hz ? runFor(q, hz) : undefined;
  const ids = questionIds(model);
  const index = ids.indexOf(id);
  const step = (other: string | undefined) => other && { label: blob.questions.find((question) => question.id === other)!.short, go: () => go(other) };

  const views: DialogView[] = [
    {
      name: "Forecasts",
      render() {
        const tables = q.horizons.map((z) => yearTable(model, q, z.id)).filter(Boolean);
        return tables.length ? tables : <p>No forecasts recorded yet.</p>;
      },
    },
    {
      name: "Definition",
      render: () => (
        <>
          <h3>Question</h3>
          {q.preamble && <p className="survey-text">{q.preamble}</p>}
          <p className="survey-text">{q.stem + (q.horizons[0]?.text ? "\n" + q.horizons.map((z) => "• " + z.text).join("\n") : "")}</p>
          <p className="survey-text">{q.details}</p>
          {q.resolution_text && (
            <>
              <h3>Resolution</h3>
              <p className="survey-text">{q.resolution_text}</p>
            </>
          )}
        </>
      ),
    },
    {
      name: "Rationales",
      render: () =>
        q.models.length ? (
          <Rationales
            models={q.models.map((m) => ({ id: m.label, label: m.label }))}
            columns={(label) => [{ heading: "Rationale", text: q.models.find((m) => m.label === label)?.rationale || "No rationale given." }]}
          />
        ) : (
          <p>No model rationales recorded yet.</p>
        ),
    },
    {
      name: "Scenarios",
      render: () =>
        SCEN.map((sc) => (
          <div key={sc.id}>
            <h3>{sc.label}</h3>
            <p>{blob.scenarios.find((item) => item.id === sc.id)?.summary}</p>
          </div>
        )),
    },
  ];
  if (q.horizons.some((z) => z.actual)) views.push({ name: "Outcomes", render: () => <Outcomes model={model} q={q} /> });

  return {
    label: q.category,
    title: q.short,
    when: hz && whenOf(q, hz),
    value: value == null ? undefined : fmt(q, value),
    meta: ["Ensemble forecast", scenario.label.toLowerCase(), run && updated(run.date)].filter(Boolean).join(" · "),
    chart: (
      <>
        <Chart model={model} q={q} settings={settings} size="hero" />
        <Legend items={legendItems(model, settings, [q], settings.history.has(sectionOf(q)), q.uncertainty && "80% range")} />
      </>
    ),
    views,
    steps: { previous: step(ids[index - 1]) || undefined, next: step(ids[index + 1]) || undefined, position: `${index + 1} of ${ids.length}` },
  };
}
