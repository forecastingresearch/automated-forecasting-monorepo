import { ForecastCard, type ForecastRow } from "@fri/dashboard-ui/shell";
import { format, implied, type Model, point, unit } from "./model.ts";
import type { OpenQuestion } from "./questions.ts";

/** The headline cards: one quantity each, at 2027 and at 2030. */
function headlines(model: Model): { title: string; ids: [string | null, string | null] }[] {
  return [
    { title: "Public fast year", ids: ["Q3.1", "Q3.2"] },
    { title: "AL5 share of AI R&D", ids: ["Q1.1", "Q1.2"] },
    { title: "Internal lead over public models, index points", ids: ["Q4.1", "Q4.2"] },
    // Q3.5 joined the survey after the first runs; 2027 stays blank without it.
    { title: "If a public fast year: caused by AI R&D automation", ids: [model.questions.has("Q3.5") ? "Q3.5" : null, "Q3.4"] },
  ];
}

/** One year of a card: the value, and its P10 to P90 range for a quantile question. */
function row(model: Model, label: string, id: string | null): ForecastRow {
  const answer = id ? model.latest?.answers[id] : undefined;
  const value = point(answer);
  const range = answer?.p10 != null && answer.p90 != null ? ([answer.p10, answer.p90] as [number, number]) : null;
  return {
    label,
    value,
    text: format(model, value, id),
    range,
    note: !id ? "Not in this version of the survey" : range ? `P10 to P90: ${format(model, range[0], id)} to ${format(model, range[1], id)}` : undefined,
  };
}

export function Headlines({ model, open }: { model: Model; open: OpenQuestion }) {
  return (
    <div className="grid2" id="cards">
      {headlines(model).map(({ title, ids }, index) => {
        const percent = ids.every((id) => !id || unit(model, id) === "%");
        return (
          <ForecastCard
            key={title}
            id={"card" + index}
            title={title}
            rows={[row(model, "2027", ids[0]), row(model, "2030", ids[1])]}
            max={percent ? 100 : undefined}
            onOpen={(opener, clicked) => open((clicked === 0 && ids[0]) || ids[1]!, opener)}
          />
        );
      })}
    </div>
  );
}

/** Two probabilities the survey does not ask, computed from the ones it does. */
export function Derived({ model }: { model: Model }) {
  const rows = implied(model);
  return (
    <div className="grid2" id="implied">
      {rows.map((r, index) => (
        <ForecastCard
          key={r.label}
          id={"implied" + index}
          title={r.label.replace(/ by 2050$/, "")}
          when="by 2050"
          rows={[{ label: "Implied", value: r.probability, text: format(model, r.probability, r.yes) }]}
          max={100}
          foot={`Q3.2 × ${r.yes} + (1 − Q3.2) × ${r.no}: the fast-year probability times the forecast with a fast year, plus the rest times the forecast without one.`}
        />
      ))}
    </div>
  );
}
