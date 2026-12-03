import { Card, type HoverHint } from "@fri/dashboard-ui";
import { format, interval, type Model, point } from "./model.ts";
import { type OpenQuestion, questionButton } from "./questions.ts";

/** The headline tiles: one quantity each, at 2027 and at 2030. */
function headlines(model: Model): { title: string; ids: [string | null, string | null] }[] {
  return [
    { title: "Public fast year", ids: ["Q3.1", "Q3.2"] },
    { title: "AL5 share of AI R&D", ids: ["Q1.1", "Q1.2"] },
    { title: "Internal lead over public models (ECI points)", ids: ["Q4.1", "Q4.2"] },
    // Q3.5 joined the survey after the first runs; 2027 stays blank without it.
    { title: "If a public fast year: caused by AI R&D automation", ids: [model.questions.has("Q3.5") ? "Q3.5" : null, "Q3.4"] },
  ];
}

export function Cards({ model, hint, open }: { model: Model; hint: HoverHint; open: OpenQuestion }) {
  return (
    <section className="cards" aria-label="Headline forecasts" id="cards">
      {headlines(model).map(({ title, ids }) => (
        <Card key={title} label={title}>
          {(["2027", "2030"] as const).map((year, index) => {
            const id = ids[index]!;
            const answer = id ? model.latest?.answers[id] : undefined;
            const value = format(model, point(answer), id);
            const body = (
              <>
                <span>{year}</span>
                <span className="number">{value}</span>
                <small>{interval(model, answer, id)}</small>
              </>
            );
            return id ? (
              <button key={year} className="metric" aria-label={`${year} · ${value} · Open ${id} · ${model.questions.get(id)?.label}`} {...questionButton(id, hint, open)}>
                {body}
              </button>
            ) : (
              <div key={year} className="metric">
                {body}
              </div>
            );
          })}
        </Card>
      ))}
    </section>
  );
}
