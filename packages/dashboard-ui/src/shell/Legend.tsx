import type { CSSProperties, ReactNode } from "react";

export interface LegendItem {
  label: ReactNode;
  /** Any CSS colour. Without one the theme colours the first two entries. */
  color?: string;
  /** An outlined marker, for a series drawn as rings. */
  hollow?: boolean;
  /** The mark's shape; a dot without one. "ring" is `hollow`. "none" draws no marker: the label brings its own. */
  marker?: "dot" | "ring" | "line" | "dash" | "band" | "none";
}

/** What a chart's marks mean. A page that is not on the shell yet uses components/Legend.tsx, which has no `marker`. */
export function Legend({ items }: { items: LegendItem[] }) {
  return (
    <div className="chart-legend">
      {items.map((item, index) => (
        <span
          key={index}
          className={item.hollow ? "hollow" : undefined}
          data-marker={item.marker}
          style={item.color ? ({ "--legend-color": item.color } as CSSProperties) : undefined}
        >
          {item.label}
        </span>
      ))}
    </div>
  );
}
