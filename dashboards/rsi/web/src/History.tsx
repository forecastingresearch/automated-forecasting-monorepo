import { AxisX, ChartFrame, Dot, GridY, HitTarget, Legend, Line, linear, time, useAnchoredTooltip } from "@fri/dashboard-ui";
import { Fragment } from "react";
import { Comparison } from "./Comparison.tsx";
import { format, type Model, type Run } from "./model.ts";

const QUESTION = "Q3.2";
const INK = "#102b23";
const FAINT = "#9aa5a1";

/** How the headline probability has moved, run by run, with each condition's ensemble behind it. */
export function History({ model }: { model: Model }) {
  const tooltip = useAnchoredTooltip<number>("forecast-tooltip");
  const value = (answers: Run["answers"]) => answers[QUESTION]?.probability;
  const runs = model.runs.filter((run) => value(run.answers) != null);
  if (!runs.length) return <p>Forecast history will appear after the first run.</p>;

  const times = runs.map((run) => time(run.date || "2000-01-01"));
  const x = linear([times[0]!, times.at(-1)!], [56, 710], 380);
  const y = linear([0, 100], [194, 18]);
  const dateOf = (run: Run) => run.date || "Example";

  // Runs on the same day share an x: one hover target shows them together.
  const clusters = new Map<number, Run[]>();
  runs.forEach((run, index) => {
    const cx = x(times[index]!);
    if (!clusters.has(cx)) clusters.set(cx, []);
    clusters.get(cx)!.push(run);
  });
  const grouped = Array.from(clusters, ([cx, cluster]) => ({ cx, cluster }));
  const ends = [...new Set([0, runs.length - 1])].filter((index) => !index || times[index] !== times[0]);
  const shown = tooltip.active != null ? grouped[tooltip.active] : undefined;
  const hasPairedRuns = runs.some((run) => run.arms.length > 1);

  return (
    <>
      <ChartFrame width={760} height={230} className="history-chart" label={`${QUESTION} probability by run date, condition medians and overall median`}>
        <GridY values={[0, 25, 50, 75, 100]} y={y} x1={48} x2={724} format={(p) => p + "%"} stroke="#d6ded9" fill="#4a5e57" />
        <AxisX y={222} labels={ends.map((index) => ({ x: x(times[index]!), text: dateOf(runs[index]!) }))} />
        <Line points={runs.map((run, index) => [x(times[index]!), y(value(run.answers)!)] as const)} stroke={INK} />
        {grouped.map(({ cx, cluster }, index) => {
          const marks = cluster.map((run) => ({
            run,
            arms: run.arms.map((arm) => value(arm.answers)).filter((p) => p != null),
            overall: value(run.answers)!,
          }));
          const values = marks.flatMap((mark) => [...mark.arms, mark.overall]);
          const top = y(Math.max(...values)) - 14;
          const bottom = y(Math.min(...values)) + 14;
          return (
            <Fragment key={cx}>
              {marks.map((mark) => (
                <Fragment key={mark.run.id}>
                  {mark.arms.map((p, n) => (
                    <Dot key={n} x={cx} y={y(p)} r={5} fill={FAINT} />
                  ))}
                  <Dot x={cx} y={y(mark.overall)} fill={INK} />
                </Fragment>
              ))}
              <HitTarget label={`${dateOf(cluster[0]!)} · Compare forecasts`} x={cx - 15} y={top} width={30} height={bottom - top} rx={8} {...tooltip.target(index)} />
            </Fragment>
          );
        })}
      </ChartFrame>
      <div className="forecast-tooltip" {...tooltip.tooltip}>
        {shown && (
          <>
            <div className="label">{dateOf(shown.cluster[0]!)}</div>
            {shown.cluster.map((run) => (
              <Fragment key={run.id}>
                {shown.cluster.length > 1 && <div className="label">{run.id}</div>}
                <strong>
                  {(run.method ? "Historical ensemble · " : run.arms.length > 1 ? "Median across ensembles · " : "Ensemble · ") +
                    format(model, value(run.answers), QUESTION)}
                </strong>
                <Comparison model={model} run={run} id={QUESTION} />
                {run.method && <small>{run.method}</small>}
              </Fragment>
            ))}
          </>
        )}
      </div>
      <Legend
        items={
          hasPairedRuns
            ? [{ label: "Ensemble forecast" }, { label: "Condition ensembles (paired runs)" }]
            : [{ label: "Ensemble forecast" }]
        }
      />
    </>
  );
}
