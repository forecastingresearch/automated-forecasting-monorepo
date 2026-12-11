import { type Model, modelRange, weekChange, withInterval } from "./model.ts";
import { type OpenQuestion, questionRow } from "./questions.ts";

const COLUMNS: [label: string, note: string][] = [
  ["Forecast", "P50 (P10–P90) or probability"],
  ["Models", "Min–max of P50 or probability"],
  ["Change", "Week-on-week"],
];

/** Every question, section by section, with the latest ensemble forecast. */
export function Questions({ model, open }: { model: Model; open: OpenQuestion }) {
  return (
    <>
      {model.sections.map((section) => (
        <section key={section.id} className="chart-card questions" id={"section-" + section.id}>
          <h3>{section.id + ". " + section.title}</h3>
          <div className="table-wrap">
              <table className="table">
                <thead>
                  <tr>
                    <th>Question</th>
                    {COLUMNS.map(([label, note]) => (
                      <th key={label} className="n">
                        {label}
                        <small>{note}</small>
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {section.questions.map((q) => {
                    const [row, trigger] = questionRow(q.id, open);
                    return (
                      <tr key={q.id} {...row}>
                        <td>
                          <button type="button" className="question-trigger" {...trigger}>
                            {q.id + " · " + q.label}
                          </button>
                        </td>
                        <td className="n">{withInterval(model, model.latest?.answers[q.id], q.id)}</td>
                        <td className="n">{modelRange(model, q.id)}</td>
                        <td className="n">{weekChange(model, q.id)}</td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
          </div>
        </section>
      ))}
    </>
  );
}
