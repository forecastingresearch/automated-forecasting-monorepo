import { type ReactNode, useState } from "react";

export interface RationaleColumn {
  heading: ReactNode;
  text: ReactNode;
}

/**
 * A model's own words: pick a model, read its rationale under each condition
 * side by side.
 */
export function Rationales({
  models,
  columns,
  intro,
}: {
  models: { id: string; label: ReactNode }[];
  /** The columns to show for the chosen model. */
  columns: (modelId: string) => RationaleColumn[];
  intro?: ReactNode;
}) {
  const [chosen, setChosen] = useState(models[0]?.id);
  return (
    <>
      {intro != null && <p className="rationale-intro">{intro}</p>}
      <div className="model-choices">
        {models.map((model) => (
          <button key={model.id} type="button" aria-pressed={model.id === chosen} onClick={() => setChosen(model.id)}>
            {model.label}
          </button>
        ))}
      </div>
      <div className="rationale-columns">
        {chosen !== undefined &&
          columns(chosen).map((column, index) => (
            <section key={index}>
              <h3>{column.heading}</h3>
              <p className="survey-text">{column.text}</p>
            </section>
          ))}
      </div>
    </>
  );
}
