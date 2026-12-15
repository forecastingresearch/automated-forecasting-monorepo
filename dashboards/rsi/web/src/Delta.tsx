import type { DeltaDirection, QuestionDelta } from "./model.ts";

/** Directional delta pill with an aria-hidden SVG arrow so textContent stays exact (e.g. "+5 pp"). */
export function DeltaBadge({
  direction,
  text,
  compact = false,
  className = "",
}: {
  direction: DeltaDirection;
  text: string;
  compact?: boolean;
  className?: string;
}) {
  const classes = ["delta-badge", `delta-${direction}`, compact ? "delta-compact" : "", className].filter(Boolean).join(" ");
  return (
    <span className={classes}>
      {direction !== "flat" && (
        <svg aria-hidden="true" className="delta-arrow" width="8" height="8" viewBox="0 0 8 8" fill="currentColor">
          {direction === "up" ? <path d="M4 1.2 7.2 6.4H.8Z" /> : <path d="M4 6.8.8 1.6h6.4Z" />}
        </svg>
      )}
      {text}
    </span>
  );
}

/** Compact centered diverging bar showing relative magnitude and direction of a week-on-week move. */
export function DivergingBar({ direction, ratio }: { direction: DeltaDirection; ratio: number }) {
  const clamped = Math.max(0, Math.min(1, ratio));
  const halfWidth = direction === "flat" ? 0 : Math.max(8, Math.round(clamped * 50));
  return (
    <span className="delta-bar" aria-hidden="true">
      <span className="delta-bar-axis" />
      {direction === "up" && <span className="delta-bar-fill delta-up" style={{ left: "50%", width: `${halfWidth}%` }} />}
      {direction === "down" && <span className="delta-bar-fill delta-down" style={{ right: "50%", width: `${halfWidth}%` }} />}
      {direction === "flat" && <span className="delta-bar-flat-dot" />}
    </span>
  );
}

function clampPct(value: number): number {
  return Math.max(3, Math.min(97, value));
}

/** Inline before -> after track showing where the forecast moved (0-100% scale for probabilities, proportional scale for quantities). */
export function ShiftTrack({ item }: { item: QuestionDelta }) {
  let priorPos: number;
  let currentPos: number;
  if (item.isPercent) {
    priorPos = clampPct(item.prior);
    currentPos = clampPct(item.current);
  } else {
    const hi = Math.max(Math.abs(item.prior), Math.abs(item.current), 1);
    const lo = Math.min(0, item.prior, item.current);
    const span = Math.max(hi * 1.15 - lo, 1);
    priorPos = clampPct(((item.prior - lo) / span) * 100);
    currentPos = clampPct(((item.current - lo) / span) * 100);
  }
  const segLeft = Math.min(priorPos, currentPos);
  const segWidth = Math.max(Math.abs(currentPos - priorPos), 1.5);

  return (
    <span className="shift-track" aria-hidden="true">
      <span className="shift-rail" />
      <span className={`shift-segment delta-${item.direction}`} style={{ left: `${segLeft}%`, width: `${segWidth}%` }} />
      <span className="shift-dot shift-dot-prior" style={{ left: `${priorPos}%` }} />
      <span className={`shift-dot shift-dot-current delta-${item.direction}`} style={{ left: `${currentPos}%` }} />
    </span>
  );
}
