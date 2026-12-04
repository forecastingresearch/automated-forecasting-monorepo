import type { ReactNode } from "react";

export interface ToggleOption<K extends string> {
  key: K;
  label: ReactNode;
}

/** One choice out of a few, as a row of pressed/unpressed buttons. */
export function Toggle<K extends string>({
  options,
  value,
  onChange,
  label,
}: {
  options: ToggleOption<K>[];
  value: K;
  onChange: (key: K) => void;
  /** Names the group for assistive technology. */
  label?: string;
}) {
  return (
    <div className="ui-toggle" role={label ? "group" : undefined} aria-label={label}>
      {options.map((option) => (
        <button key={option.key} type="button" aria-pressed={value === option.key} onClick={() => onChange(option.key)}>
          {option.label}
        </button>
      ))}
    </div>
  );
}
