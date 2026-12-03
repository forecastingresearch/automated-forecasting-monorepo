// The chart frame: an SVG with a fixed viewBox, and the marks every dashboard
// draws in it. Marks take pixel coordinates; the dashboard owns the scales
// (scale.ts), so a chart is its data mapped through two functions.
import { Fragment, type ReactNode, type SVGProps } from "react";
import { cx } from "../cx.ts";
import { type Scale, spread } from "./scale.ts";

export type Point = readonly [x: number, y: number];

export function ChartFrame({
  width,
  height,
  label,
  className,
  children,
}: {
  width: number;
  height: number;
  /** What the chart shows, for assistive technology. */
  label: string;
  className?: string;
  children?: ReactNode;
}) {
  return (
    <svg viewBox={`0 0 ${width} ${height}`} className={cx("chart", className)} role="group" aria-label={label}>
      {children}
    </svg>
  );
}

/** Horizontal gridlines with their values down the left edge. */
export function GridY({
  values,
  y,
  x1,
  x2,
  labelX = 4,
  format = String,
  stroke,
  fill,
  fontSize = 12,
}: {
  values: number[];
  y: Scale;
  x1: number;
  x2: number;
  labelX?: number;
  format?: (value: number) => string;
  stroke?: string;
  fill?: string;
  fontSize?: number;
}) {
  return (
    <>
      {values.map((value) => (
        <Fragment key={value}>
          <line className="chart-grid" x1={x1} x2={x2} y1={y(value)} y2={y(value)} stroke={stroke} />
          <text className="chart-tick" x={labelX} y={y(value) + 4} fill={fill} fontSize={fontSize}>
            {format(value)}
          </text>
        </Fragment>
      ))}
    </>
  );
}

/** Labels along the bottom edge, centred on their x. */
export function AxisX({ labels, y, fontSize = 12, fill }: { labels: { x: number; text: string }[]; y: number; fontSize?: number; fill?: string }) {
  return (
    <>
      {labels.map((label) => (
        <text key={`${label.x}:${label.text}`} className="chart-axis" x={label.x} y={y} textAnchor="middle" fontSize={fontSize} fill={fill}>
          {label.text}
        </text>
      ))}
    </>
  );
}

const path = (points: readonly Point[]) => points.map(([x, y]) => `${x},${y}`).join(" ");

/** A series as straight segments through its points. */
export function Line({ points, stroke, width = 2, dashed }: { points: readonly Point[]; stroke?: string; width?: number; dashed?: boolean }) {
  return <polyline className="chart-line" points={path(points)} fill="none" stroke={stroke} strokeWidth={width} strokeDasharray={dashed ? "5 4" : undefined} />;
}

/** The area between two series (an interval around a median), x ascending in both. */
export function Band({ upper, lower, fill, opacity = 0.14 }: { upper: readonly Point[]; lower: readonly Point[]; fill?: string; opacity?: number }) {
  return <polygon className="chart-band" points={path([...upper, ...[...lower].reverse()])} fill={fill} fillOpacity={opacity} stroke="none" />;
}

/** One observation. `hollow` draws a ring: a forecast whose outcome is in. */
export function Dot({ x, y, r = 3.5, fill, hollow }: { x: number; y: number; r?: number; fill?: string; hollow?: boolean }) {
  return hollow ? (
    <circle className="chart-dot" cx={x} cy={y} r={r} fill="none" stroke={fill} strokeWidth={1.5} />
  ) : (
    <circle className="chart-dot" cx={x} cy={y} r={r} fill={fill} />
  );
}

/** A name at the right-hand end of each line, nudged apart where lines converge. */
export function EndLabels({ labels, x, gap = 14, fontSize = 12 }: { labels: { y: number; text: string; color?: string }[]; x: number; gap?: number; fontSize?: number }) {
  const placed = spread(
    labels.map((label) => label.y),
    gap,
  );
  return (
    <>
      {labels.map((label, index) => (
        <text key={label.text} className="chart-end-label" x={x} y={placed[index]! + 4} fill={label.color} fontSize={fontSize}>
          {label.text}
        </text>
      ))}
    </>
  );
}

/**
 * An invisible, focusable region over a group of marks, for hover and
 * keyboard. Spread a tooltip's `target(key)` props onto it.
 */
export function HitTarget({ label, ...rect }: { label: string } & SVGProps<SVGRectElement>) {
  return <rect className="cluster-target" tabIndex={0} role="button" aria-label={label} {...rect} />;
}
