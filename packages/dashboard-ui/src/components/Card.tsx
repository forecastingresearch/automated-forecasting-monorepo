import type { ReactNode } from "react";
import { cx } from "../cx.ts";

/** A headline tile: a small label over whatever the dashboard puts in it. */
export function Card({ label, children, className }: { label: ReactNode; children?: ReactNode; className?: string }) {
  return (
    <article className={cx("card", className)}>
      <div className="label">{label}</div>
      {children}
    </article>
  );
}
