// Scales and the small numeric helpers every chart needs.

export type Scale = (value: number) => number;

/**
 * Maps `domain` onto `range`, both [from, to]. A domain with one value (a
 * history with one run) maps to `flat`, by default the middle of the range.
 */
export function linear(domain: readonly [number, number], range: readonly [number, number], flat?: number): Scale {
  const [d0, d1] = domain;
  const [r0, r1] = range;
  if (d1 === d0) {
    const middle = flat ?? (r0 + r1) / 2;
    return () => middle;
  }
  return (value) => r0 + ((r1 - r0) * (value - d0)) / (d1 - d0);
}

/** Like linear, on log10 of the values: for probabilities spanning orders of magnitude. */
export function log(domain: readonly [number, number], range: readonly [number, number]): Scale {
  const scale = linear([Math.log10(domain[0]), Math.log10(domain[1])], range);
  return (value) => scale(Math.log10(value));
}

/** Milliseconds for an ISO date, for a time axis. */
export const time = (date: string): number => Date.parse(date);

/** [min, max] of the values that are numbers. */
export function extent(values: Iterable<number | null | undefined>): [number, number] | null {
  let low = Infinity;
  let high = -Infinity;
  for (const value of values) {
    if (value == null || !Number.isFinite(value)) continue;
    if (value < low) low = value;
    if (value > high) high = value;
  }
  return low <= high ? [low, high] : null;
}

/** `count` evenly spaced values from 0 to a rounded top at or above `max`. */
export function ticks(max: number, count = 5): number[] {
  const step = niceStep(max / count);
  return Array.from({ length: count + 1 }, (_, index) => Number((index * step).toPrecision(12)));
}

function niceStep(raw: number): number {
  if (!(raw > 0)) return 1;
  const power = 10 ** Math.floor(Math.log10(raw));
  const unit = raw / power;
  return (unit <= 1 ? 1 : unit <= 2 ? 2 : unit <= 2.5 ? 2.5 : unit <= 5 ? 5 : 10) * power;
}

/**
 * Move label positions apart until neighbours are at least `gap` apart,
 * keeping their order: for the labels at the end of each line.
 */
export function spread(positions: number[], gap: number): number[] {
  const order = positions.map((_, index) => index).sort((a, b) => positions[a]! - positions[b]!);
  const placed = [...positions];
  for (let i = 1; i < order.length; i++) {
    const above = placed[order[i - 1]!]!;
    if (placed[order[i]!]! - above < gap) placed[order[i]!] = above + gap;
  }
  return placed;
}

/** The ticks that sit at least `minGap` px after the one kept before them (in axis order); 0 keeps all. */
export function thinTicks<T>(values: readonly T[], x: (value: T) => number, minGap: number): T[] {
  if (!minGap) return [...values];
  const kept: T[] = [];
  let last = -Infinity;
  for (const value of values) {
    const px = x(value);
    if (px - last >= minGap) {
      kept.push(value);
      last = px;
    }
  }
  return kept;
}
