import { ChartFrame } from "../charts/Chart.tsx";
import { linear } from "../charts/scale.ts";
import { formatDate } from "./site.ts";

const M = { r: 12, t: 22, b: 24 };
const SHOWN = 6;
const INK = "#102b23";
const MUTED = "#4a5e57";
const LINE = "#d6ded9";
const CHANGE = "#cf222e";

/**
 * One forecast over its last six runs, for a featured forecast. Runs are evenly
 * spaced; each dot has its value above and its date below. The latest is ringed.
 * A dashed line between two runs marks a method change.
 */
export function Spark({
  points,
  domain,
  format,
  label,
  change,
  width: W = 440,
  height: H = 136,
}: {
  /** Run time (ms), value and ISO date, oldest first. */
  points: { t: number; v: number; date: string }[];
  domain: readonly [number, number];
  format: (value: number) => string;
  label: string;
  change?: { t: number; label: string };
  /** The drawing's size: 440 by 136 beside a featured forecast, wider in a dialog. */
  width?: number;
  height?: number;
}) {
  const shown = points.slice(-SHOWN);
  if (!shown.length) return null;
  const ticks = [domain[0], (domain[0] + domain[1]) / 2, domain[1]];
  // Room on the left for the longest axis label: 34 for "100%".
  const left = 10 + 6 * Math.max(...ticks.map((v) => format(v).length));
  const [x0, x1] = [left + 26, W - M.r - 24];
  const x = (index: number) => (shown.length === 1 ? x1 : x0 + ((x1 - x0) * index) / (shown.length - 1));
  const y = linear(domain, [H - M.b, M.t]);
  const after = change ? shown.findIndex((p) => p.t > change.t) : -1;
  const changeX = after > 0 ? (x(after - 1) + x(after)) / 2 : null;
  // The change label sits right of its line, or left of it near the right edge.
  const flip = changeX != null && changeX + 4 + 6 * (change?.label.length ?? 0) > W;
  // The year shows on the first date and wherever it changes.
  const dateOf = (index: number) => {
    const date = formatDate(shown[index]!.date);
    return index > 0 && shown[index - 1]!.date.slice(0, 4) === shown[index]!.date.slice(0, 4) ? date.slice(0, -5) : date;
  };
  return (
    <ChartFrame width={W} height={H} className="spark" label={label}>
      {ticks.map((v) => (
        <g key={v}>
          <line x1={left} x2={W - M.r} y1={y(v)} y2={y(v)} stroke={LINE} />
          <text x={left - 4} y={y(v) + 4} fontSize="11" fill={MUTED} textAnchor="end">
            {format(v)}
          </text>
        </g>
      ))}
      {changeX != null && (
        <g>
          <line x1={changeX} x2={changeX} y1={M.t - 10} y2={H - M.b} stroke={CHANGE} strokeWidth="1.5" strokeDasharray="4 3" />
          <text x={changeX + (flip ? -4 : 4)} y={M.t - 12} fontSize="11" fill={CHANGE} textAnchor={flip ? "end" : undefined}>
            {change!.label}
          </text>
        </g>
      )}
      {shown.map((p, index) => {
        const latest = index === shown.length - 1;
        return (
          <g key={p.t}>
            {latest ? <circle cx={x(index)} cy={y(p.v)} r={5} fill="#fff" stroke={INK} strokeWidth={2} /> : <circle cx={x(index)} cy={y(p.v)} r={3.5} fill={INK} fillOpacity={0.55} />}
            <text x={x(index)} y={y(p.v) - 10} fontSize="12" fontWeight={latest ? 600 : 400} fill={latest ? INK : MUTED} textAnchor="middle" stroke="#fff" strokeWidth={3} paintOrder="stroke">
              {format(p.v)}
            </text>
            <text x={x(index)} y={H - 6} fontSize="11" fontWeight={latest ? 600 : 400} fill={latest ? INK : MUTED} textAnchor="middle">
              {dateOf(index)}
            </text>
          </g>
        );
      })}
    </ChartFrame>
  );
}
