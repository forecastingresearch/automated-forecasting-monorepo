import { AxisX, ChartFrame, GridY, HitTarget, linear, ticks, time, useAnchoredTooltip } from "@fri/dashboard-ui";
import { formatDate, type LegendItem } from "@fri/dashboard-ui/shell";
import { Fragment } from "react";
import { Comparison } from "./Comparison.tsx";
import { format, METHODOLOGY_CHANGE_DATE, methodologyChangeTime, type Model, point, type Run, unit } from "./model.ts";

const INK = "#102b23";
const FAINT = "#9aa5a1";
const GRID = "#d6ded9";
const METHODOLOGY_CHANGE_COLOR = "#cf222e";
const METHODOLOGY_CHANGE_LABEL = "Methodology change";
const METHODOLOGY_CHANGE_TOOLTIP = "Ensemble sees prior forecast.";
const X_MIN = 56;
const X_MAX = 710;
const Y_TOP = 18;
const GRID_X2 = 724;
const LABEL_WIDTH = 122;
const TOP_LABEL_Y = 35;
const DOT_RADIUS = 4.5;
const ACTIVE_RING_RADIUS = 8.5;

function bandCollides(points: readonly (readonly [number, number])[], xMin: number, xMax: number, yMin: number, yMax: number): boolean {
  return points.some(([px, py]) => px >= xMin && px <= xMax && py >= yMin && py <= yMax);
}

/**
 * Gridlines for the values: 0 to 100 for a probability; from 0 for another
 * percentage (a share); otherwise rounded steps around the values (an index).
 */
function gridOf(values: number[], scale: "probability" | "percent" | "other"): number[] {
  if (scale === "probability") return [0, 25, 50, 75, 100];
  const low = scale === "percent" ? 0 : Math.min(...values);
  const high = Math.max(...values);
  const step = ticks(Math.max(high - low, Math.abs(high) / 10, 1), 4)[1]!;
  const start = Math.floor(low / step) * step;
  const count = Math.max(1, Math.ceil((high - start) / step));
  return Array.from({ length: count + 1 }, (_, index) => Number((start + index * step).toPrecision(12)));
}

const value = (answers: Run["answers"], id: string) => point(answers[id]);

/** The runs that answered a question. */
export const runsWith = (model: Model, id: string) => model.runs.filter((run) => value(run.answers, id) != null);

/** What the history chart's marks mean. */
export function historyLegend(model: Model, id: string): LegendItem[] {
  const runs = runsWith(model, id);
  return [
    { label: "Ensemble forecast" },
    ...(runs.some((run) => run.arms.length > 1) ? [{ label: "Condition ensembles (paired runs)" }] : []),
    ...(changeOf(model, runs) != null ? [{ label: `Methodology change (${formatDate(METHODOLOGY_CHANGE_DATE)})`, color: METHODOLOGY_CHANGE_COLOR }] : []),
  ];
}

/** Where the methodology-change line sits, or null when the chart has none: no dated runs, or all runs after the change. */
export function changeOf(model: Model, runs: Run[]): number | null {
  if (model.synthetic || !runs.some((run) => run.date)) return null;
  const change = methodologyChangeTime(runs);
  return change >= Math.min(...runs.map((run) => time(run.date || "2000-01-01"))) ? change : null;
}

/**
 * How one question's ensemble forecast has moved, run by run, plotted as dots
 * (matching AIRO) with paired condition ensembles behind them.
 */
export function History({ model, id, tooltipId = "forecast-tooltip", height = 230 }: { model: Model; id: string; tooltipId?: string; height?: number }) {
  // The plot ends 36 units above the bottom edge; the run dates sit below it.
  const yBottom = height - 36;
  const tooltip = useAnchoredTooltip<number | "methodology-change">(tooltipId);
  const runs = runsWith(model, id);
  if (!runs.length) return <p className="definition">Forecast history will appear after the first run.</p>;

  const times = runs.map((run) => time(run.date || "2000-01-01"));
  const changeTime = changeOf(model, runs);
  const firstTime = Math.min(...times);
  const lastTime = Math.max(...times);
  const showMethodologyChange = changeTime != null;

  const scale = runs.some((run) => run.answers[id]?.probability != null) ? "probability" : unit(model, id) === "%" ? "percent" : "other";
  const grid = gridOf(
    runs.flatMap((run) => [run.answers, ...run.arms.map((arm) => arm.answers)].map((answers) => value(answers, id)).filter((v): v is number => v != null)),
    scale,
  );
  const x = linear([firstTime, changeTime == null ? lastTime : Math.max(lastTime, changeTime)], [X_MIN, X_MAX], 380);
  const y = linear([grid[0]!, grid.at(-1)!], [yBottom, Y_TOP]);
  const dateOf = (run: Run) => (run.date ? formatDate(run.date) : "Example");

  // Runs on the same day share an x: one hover target shows them together.
  const clusters = new Map<number, Run[]>();
  runs.forEach((run, index) => {
    const cx = x(times[index]!);
    if (!clusters.has(cx)) clusters.set(cx, []);
    clusters.get(cx)!.push(run);
  });
  const grouped = Array.from(clusters, ([cx, cluster]) => ({ cx, cluster }));
  const ends = [...new Set([0, runs.length - 1])].filter((index) => !index || times[index] !== times[0]);
  const labelledXs = new Set(ends.map((index) => x(times[index]!)));
  const shown = typeof tooltip.active === "number" ? grouped[tooltip.active] : undefined;
  const showMethodologyTooltip = tooltip.active === "methodology-change";
  const allPoints = grouped.flatMap(({ cx, cluster }) =>
    cluster.flatMap((run) => [
      [cx, y(value(run.answers, id)!)] as const,
      ...(run.arms.length > 1
        ? run.arms
            .map((arm) => value(arm.answers, id))
            .filter((p): p is number => p != null)
            .map((p) => [cx, y(p)] as const)
        : []),
    ]),
  );

  const changeX = changeTime == null ? 0 : x(changeTime);
  const changeFlip = changeX + LABEL_WIDTH + 6 > GRID_X2;
  const changeTextX = changeFlip ? changeX - 8 : changeX + 8;
  const changeAnchor = changeFlip ? "end" : "start";
  const labelLeft = changeFlip ? changeX - LABEL_WIDTH - 4 : changeX + 4;
  const labelRight = changeFlip ? changeX - 4 : changeX + LABEL_WIDTH + 4;
  const topCollides = showMethodologyChange && bandCollides(allPoints, labelLeft - 8, labelRight + 8, Y_TOP - 4, 52);
  const bottomCollides = showMethodologyChange && bandCollides(allPoints, labelLeft - 8, labelRight + 8, yBottom - 36, yBottom + 4);
  const changeTextY = topCollides && !bottomCollides ? yBottom - 19 : TOP_LABEL_Y;

  return (
    <>
      <ChartFrame width={760} height={height} className="history-chart" label={scale === "probability" ? `${id} probability by run date, condition medians and overall median` : `${id} ensemble forecast by run date`}>
        <GridY values={grid} y={y} x1={48} x2={GRID_X2} format={(v) => format(model, v, id)} stroke={GRID} fill="#4a5e57" />
        {grouped.map(({ cx }) => (
          <line
            key={`date-line-${cx}`}
            className="chart-date-line"
            x1={cx}
            x2={cx}
            y1={Y_TOP}
            y2={yBottom}
            stroke={GRID}
            strokeWidth={1}
            opacity={labelledXs.has(cx) ? 0.65 : 0.45}
          />
        ))}
        <AxisX y={height - 8} labels={ends.map((index) => ({ x: x(times[index]!), text: dateOf(runs[index]!) }))} />
        {showMethodologyChange && (
          <g
            data-methodology-change="sees-last-forecast"
            className="methodology-change-target"
            tabIndex={0}
            role="button"
            aria-label={`Methodology change (${formatDate(METHODOLOGY_CHANGE_DATE)})`}
            {...tooltip.target("methodology-change")}
          >
            <title>{METHODOLOGY_CHANGE_TOOLTIP}</title>
            <line
              x1={changeX}
              x2={changeX}
              y1={Y_TOP}
              y2={yBottom}
              stroke={METHODOLOGY_CHANGE_COLOR}
              strokeWidth="1.75"
              strokeDasharray="4 3"
              strokeLinecap="round"
            />
            <rect x={changeX - 7} y={Y_TOP} width={14} height={yBottom - Y_TOP} fill="transparent" />
            <rect className="methodology-label-hit" x={labelLeft} y={changeTextY - 13} width={LABEL_WIDTH} height={19} rx={4} fill="transparent" />
            <text x={changeTextX} y={changeTextY} textAnchor={changeAnchor} fill={METHODOLOGY_CHANGE_COLOR} fontSize="11.5" fontWeight="500">
              {METHODOLOGY_CHANGE_LABEL}
            </text>
          </g>
        )}
        {grouped.map(({ cx, cluster }, index) => {
          const isActive = tooltip.active === index;
          const marks = cluster.map((run) => ({
            run,
            arms: run.arms.length > 1 ? run.arms.map((arm) => value(arm.answers, id)).filter((p): p is number => p != null) : [],
            overall: value(run.answers, id)!,
          }));
          const values = marks.flatMap((mark) => [...mark.arms, mark.overall]);
          const top = y(Math.max(...values)) - 14;
          const bottom = y(Math.min(...values)) + 14;
          return (
            <Fragment key={cx}>
              {isActive && (
                <line
                  className="chart-active-line"
                  x1={cx}
                  x2={cx}
                  y1={Y_TOP}
                  y2={yBottom}
                  stroke={FAINT}
                  strokeWidth={1}
                  strokeDasharray="3 3"
                  opacity={0.75}
                  pointerEvents="none"
                />
              )}
              {marks.map((mark) => (
                <Fragment key={mark.run.id}>
                  {isActive && (
                    <circle
                      className="chart-active-ring"
                      cx={cx}
                      cy={y(mark.overall)}
                      r={ACTIVE_RING_RADIUS}
                      fill="none"
                      stroke={INK}
                      strokeOpacity={0.3}
                      strokeWidth={1.75}
                      pointerEvents="none"
                    />
                  )}
                  {mark.arms.map((p, n) => (
                    <circle
                      key={n}
                      className="chart-dot chart-dot-arm"
                      cx={cx}
                      cy={y(p)}
                      r={DOT_RADIUS}
                      fill={FAINT}
                      fillOpacity={0.85}
                      pointerEvents="none"
                    />
                  ))}
                  <circle
                    className="chart-dot chart-dot-ensemble"
                    cx={cx}
                    cy={y(mark.overall)}
                    r={DOT_RADIUS}
                    fill={INK}
                    stroke="#ffffff"
                    strokeWidth={1}
                    pointerEvents="none"
                  />
                </Fragment>
              ))}
              <HitTarget label={`${dateOf(cluster[0]!)} · Compare forecasts`} x={cx - 15} y={top} width={30} height={bottom - top} rx={8} {...tooltip.target(index)} />
            </Fragment>
          );
        })}
      </ChartFrame>
      <div className="forecast-tooltip" data-note={showMethodologyTooltip ? "" : undefined} {...tooltip.tooltip}>
        {showMethodologyTooltip && METHODOLOGY_CHANGE_TOOLTIP}
        {shown && (
          <>
            <div className="label">{dateOf(shown.cluster[0]!)}</div>
            {shown.cluster.map((run) => (
              <Fragment key={run.id}>
                {shown.cluster.length > 1 && <div className="label">{run.id}</div>}
                <strong>
                  {(run.method ? "Historical ensemble · " : run.arms.length > 1 ? "Median across ensembles · " : "Ensemble · ") +
                    format(model, value(run.answers, id), id)}
                </strong>
                <Comparison model={model} run={run} id={id} />
                {run.method && <small>{run.method}</small>}
              </Fragment>
            ))}
          </>
        )}
      </div>
    </>
  );
}
