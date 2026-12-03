import type { CSSProperties, ReactNode } from "react";
import { cx } from "../cx.ts";

/** A bordered surface for a chart and its controls (AIRO's Panel). */
export function Panel({ children, className, style }: { children?: ReactNode; className?: string; style?: CSSProperties }) {
  return (
    <div className={cx("ui-panel", className)} style={style}>
      {children}
    </div>
  );
}

/** The small uppercase line above a heading. */
export function Eyebrow({ children }: { children?: ReactNode }) {
  return <div className="ui-eyebrow">{children}</div>;
}

/** A labelled figure. */
export function Stat({ label, value, color }: { label: ReactNode; value: ReactNode; color?: string }) {
  return (
    <div className="ui-stat">
      <div className="ui-stat-label">{label}</div>
      <div className="ui-stat-value" style={color ? { color } : undefined}>
        {value}
      </div>
    </div>
  );
}
