import type { HoverHint } from "@fri/dashboard-ui";
import { type Model, modelRange, weekChange, withInterval } from "./model.ts";
import { type OpenQuestion, questionRow } from "./questions.ts";
import { SurveyText } from "./SurveyText.tsx";

const COLUMNS: [label: string, hint?: string][] = [
  ["ID"],
  ["Question"],
  ["Forecast", "P50 (P10–P90) or probability"],
  ["Models", "Min–max of P50 or probability"],
  ["Change", "Week-on-week"],
];

/** Every question, section by section, with the latest ensemble forecast. */
export function Questions({ model, hint, open }: { model: Model; hint: HoverHint; open: OpenQuestion }) {
  return (
    <div id="questions">
      {model.sections.map((section) => (
        <SectionTable key={section.id} model={model} section={section} hint={hint} open={open} />
      ))}
    </div>
  );
}

function SectionTable({ model, section, hint, open }: { model: Model; section: Model["sections"][number]; hint: HoverHint; open: OpenQuestion }) {
  return (
    <>
      <h3>{section.id + ". " + section.title}</h3>
      <div className="table-wrap">
        <table>
          <thead>
            <tr>
              {COLUMNS.map(([label, note]) => (
                <th key={label}>
                  {label}
                  {note && <small>{note}</small>}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {section.questions.map((q) => {
              const [row, trigger] = questionRow(q.id, hint, open);
              return (
                <tr key={q.id} {...row}>
                  <td>{q.id}</td>
                  <td>
                    <button className="question-trigger" {...trigger}>
                      <SurveyText text={q.prompt} />
                    </button>
                  </td>
                  <td>{withInterval(model, model.latest?.answers[q.id], q.id)}</td>
                  <td>{modelRange(model, q.id)}</td>
                  <td>{weekChange(model, q.id)}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </>
  );
}
