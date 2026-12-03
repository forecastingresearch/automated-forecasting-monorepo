import type { ReactNode } from "react";
import { cx } from "../cx.ts";

export interface ModelRow {
  label: ReactNode;
  /** One cell per column. */
  cells: ReactNode[];
}

/**
 * Each model's answer beside the ensemble's: one row per model, one column
 * per condition (or horizon, or scenario). By convention the last row is the
 * ensemble, and the theme sets it apart.
 */
export function ModelTable({
  columns,
  rows,
  heading = "Model",
  className,
}: {
  columns: ReactNode[];
  rows: ModelRow[];
  heading?: ReactNode;
  className?: string;
}) {
  return (
    <table className={cx("comparison", className)}>
      <thead>
        <tr>
          <th>{heading}</th>
          {columns.map((column, index) => (
            <th key={index}>{column}</th>
          ))}
        </tr>
      </thead>
      <tbody>
        {rows.map((row, index) => (
          <tr key={index}>
            <th scope="row">{row.label}</th>
            {row.cells.map((cell, column) => (
              <td key={column}>{cell}</td>
            ))}
          </tr>
        ))}
      </tbody>
    </table>
  );
}
