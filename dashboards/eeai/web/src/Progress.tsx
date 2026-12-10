import { Legend, PointTooltip, useHoverTooltip } from "@fri/dashboard-ui";
import { ChartCard } from "@fri/dashboard-ui/shell";
import type { ReactNode } from "react";
import { HUMAN_DATES, HUMAN_PANELS, type Model, SCEN, updated } from "./model.ts";

/** One probability: its size, its text, and the respondents behind a human figure. */
interface Share {
  value: number;
  text: string;
  n?: string;
}

/**
 * The AI progress answers: the probability of each scenario, from the model
 * ensemble, each model, and the human panels.
 */
export function Progress({ model }: { model: Model }) {
  const { blob } = model;
  const probabilities = blob.part1?.scenario_probabilities;
  const models = blob.latest?.models ?? [];
  const panels = HUMAN_PANELS.filter((panel) => blob.human?.some((row) => row.question === "scenario_probabilities" && row.cohort === panel.id));
  const runDate = blob.latest ? updated(blob.latest.date) : undefined;
  // A model probability is shown as stored, to two decimals at most: the ensemble's three then sum to 100 (eeai/build.py).
  const modelShare = (values: Record<string, number | null> | null | undefined, scenario: string): Share | undefined => {
    const value = values?.[scenario];
    return value == null ? undefined : { value, text: +value.toFixed(2) + "%" };
  };
  const humanShare = (cohort: string, scenario: string): Share | undefined => {
    const row = model.human("scenario_probabilities", "2030", "unconditional", cohort, "probability", scenario);
    return row && { value: Number(row.value), text: row.value + "%", n: row.respondents };
  };
  const hover = useHoverTooltip<string>();
  const tips = new Map<string, ReactNode>();
  /** Props for an element that shows a title and a line of text on hover and focus. */
  function hint(key: string, title: string, text: ReactNode) {
    tips.set(
      key,
      <>
        <b>{title}</b>
        {text}
      </>,
    );
    return hover.target(key);
  }

  /** One source's three probabilities as a bar, or nothing unless it has all three. */
  function bar(label: string, date: string | undefined, share: (scenario: string) => Share | undefined) {
    const shares = SCEN.flatMap((sc) => {
      const found = share(sc.id);
      return found ? [{ sc, ...found, says: `${sc.label} ${found.text}` }] : [];
    });
    if (shares.length < SCEN.length) return null;
    const respondents = [...new Set(shares.flatMap((item) => item.n ?? []))].map((n) => "n=" + n);
    return (
      <figure key={label}>
        <figcaption>
          <b>{label}</b>
          <small className="forecast-date">{[date, ...respondents].filter(Boolean).join(" · ")}</small>
        </figcaption>
        <div className="scenario-bar" role="group" aria-label={`${label}. ${shares.map((item) => item.says).join(", ")}`}>
          {shares.map((item) => (
            <button
              key={item.sc.id}
              type="button"
              aria-label={item.says}
              style={{ flex: `${item.value} 0 0`, background: item.sc.color }}
              {...hint(`${label}|${item.sc.id}`, `${item.sc.label} · ${item.text}`, label + (item.n ? ` · n=${item.n}` : ""))}
            >
              <span>{item.text}</span>
            </button>
          ))}
        </div>
      </figure>
    );
  }
  const cell = (key: string, share: Share | undefined) => (
    <td key={key} className="n">
      {share?.text ?? "–"}
      {share?.n && <small className="sample-size">n={share.n}</small>}
    </td>
  );
  const group = (title: string, columns: number, date: string | undefined) => (
    <th colSpan={columns} className="n source-group">
      {title}
      <small className="forecast-date">{date}</small>
    </th>
  );
  const bars = [
    bar("Ensemble forecast", runDate, (scenario) => modelShare(probabilities?.ensemble, scenario)),
    ...HUMAN_PANELS.map((panel) => bar(panel.label, HUMAN_DATES, (scenario) => humanShare(panel.id, scenario))),
  ].filter(Boolean);
  if (!bars.length) return null;

  return (
    <ChartCard
      id="ai-progress"
      big
      title="AI progress"
      when="End of 2030"
      definition="Probability that each scenario is an expert panel's most common pick"
      legend={<Legend items={SCEN.map((sc) => ({ label: sc.label, color: sc.color }))} />}
      table={
        <table className="table">
          <thead>
            <tr>
              <th rowSpan={2}>Probability</th>
              {group("Model forecasts", 1 + models.length, runDate)}
              {panels.length > 0 && group("Human forecasts", panels.length, HUMAN_DATES)}
            </tr>
            <tr>
              {["Ensemble forecast", ...models, ...panels.map((panel) => panel.label)].map((label) => (
                <th key={label} className="n">
                  {label}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {SCEN.map((sc) => (
              <tr key={sc.id}>
                <th scope="row">
                  <button type="button" className="scenario-label" {...hint(sc.id, sc.label, blob.scenarios.find((item) => item.id === sc.id)?.summary)}>
                    {sc.label}
                  </button>
                </th>
                {cell("ensemble", modelShare(probabilities?.ensemble, sc.id))}
                {models.map((label) => cell(label, modelShare(probabilities?.models[label], sc.id)))}
                {panels.map((panel) => cell(panel.id, humanShare(panel.id, sc.id)))}
              </tr>
            ))}
          </tbody>
        </table>
      }
      after={
        hover.active && (
          <PointTooltip anchor={hover.active.anchor} id={hover.id} placement="top" maxWidth={330}>
            <div className="scenario-tip">{tips.get(hover.active.key)}</div>
          </PointTooltip>
        )
      }
    >
      <div className="scenario-bars">{bars}</div>
    </ChartCard>
  );
}
