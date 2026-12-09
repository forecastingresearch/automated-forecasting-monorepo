import { ChartFrame } from "../charts/Chart.tsx";
import { linear } from "../charts/scale.ts";

const W = 460;
const H = 180;
const M = { l: 8, r: 64, t: 16, b: 24 };
const INK = "#102b23";
const LINE = "#d6ded9";
const CHANGE = "#cf222e";

/**
 * A small history of one forecast: a dot per run, the latest ringed and
 * labelled, and the method change as a dashed line. For a featured forecast.
 */
export function Spark({
  points,
  domain,
  format,
  label,
  change,
}: {
  /** Run time (ms) and value, oldest first. */
  points: { t: number; v: number; date: string }[];
  domain: readonly [number, number];
  format: (value: number) => string;
  label: string;
  change?: { t: number; label: string };
}) {
  const last = points.at(-1);
  if (!last) return null;
  const first = points[0]!;
  const end = Math.max(last.t, change?.t ?? last.t);
  const x = linear([first.t, end], [M.l + 6, W - M.r], (M.l + W - M.r) / 2);
  const y = linear(domain, [H - M.b, M.t]);
  const showChange = change != null && change.t > first.t && change.t <= end;
  return (
    <ChartFrame width={W} height={H} className="spark" label={label}>
      <line x1={M.l} x2={W - M.r} y1={H - M.b} y2={H - M.b} stroke={LINE} />
      <text x={M.l} y={H - 6} fontSize="12" fill="#4a5e57">
        {first.date}
      </text>
      {first !== last && (
        <text x={x(last.t)} y={H - 6} fontSize="12" fill="#4a5e57" textAnchor="end">
          {last.date}
        </text>
      )}
      {showChange && (
        <g>
          <line x1={x(change.t)} x2={x(change.t)} y1={M.t} y2={H - M.b} stroke={CHANGE} strokeWidth="1.5" strokeDasharray="4 3" />
          <text x={x(change.t) - 6} y={M.t + 4} fontSize="11.5" fill={CHANGE} textAnchor="end">
            {change.label}
          </text>
        </g>
      )}
      {points.slice(0, -1).map((p, index) => (
        <circle key={index} cx={x(p.t)} cy={y(p.v)} r={3.5} fill={INK} fillOpacity={0.55} />
      ))}
      <circle cx={x(last.t)} cy={y(last.v)} r={5.5} fill="#fff" stroke={INK} strokeWidth={2} />
      {/* Above the ring when the method line is close on its right. */}
      <text
        {...(showChange && change.t > last.t && x(change.t) - x(last.t) < 70
          ? { x: x(last.t), y: y(last.v) - 12, textAnchor: "middle" }
          : { x: x(last.t) + 10, y: y(last.v) + 4 })}
        fontSize="13"
        fontWeight="600"
        fill={INK}
      >
        {format(last.v)}
      </text>
    </ChartFrame>
  );
}
