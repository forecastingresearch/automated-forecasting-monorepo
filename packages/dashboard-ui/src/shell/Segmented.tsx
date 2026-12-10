import type { ReactNode } from "react";
import { cx } from "../cx.ts";

/**
 * One choice out of a few, as a row of pills: a horizon, a scale. `joined`
 * draws one box, for a pair inside a card. The label always names the group;
 * `showLabel={false}` hides its text.
 */
export function Segmented<K extends string>({
  label,
  showLabel = true,
  options,
  value,
  onChange,
  small,
  joined,
}: {
  label: string;
  showLabel?: boolean;
  options: { id: K; label: ReactNode }[];
  value: K;
  onChange: (id: K) => void;
  small?: boolean;
  joined?: boolean;
}) {
  return (
    <div className={cx("segmented", small && "small", joined && "joined")} role="group" aria-label={label}>
      {showLabel && <span className="lab">{label}</span>}
      {options.map((option) => (
        <button key={option.id} type="button" aria-pressed={option.id === value} onClick={() => onChange(option.id)}>
          {option.label}
        </button>
      ))}
    </div>
  );
}
