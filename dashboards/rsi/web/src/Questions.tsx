import type { HoverHint } from "@fri/dashboard-ui";
import { DeltaBadge, DivergingBar } from "./Delta.tsx";
import { type Model, modelRange, type WeekMovement, weekMovement, withInterval } from "./model.ts";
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
  const movement = weekMovement(model, model.latest, model.weekAgo);
  return (
    <div id="questions">
      {model.sections.map((section) => (
        <SectionTable key={section.id} model={model} section={section} movement={movement} hint={hint} open={open} />
      ))}
    </div>
  );
}

function SectionTable({
  model,
  section,
  movement,
  hint,
  open,
}: {
  model: Model;
  section: Model["sections"][number];
  movement: WeekMovement | undefined;
  hint: HoverHint;
  open: OpenQuestion;
}) {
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
              const change = movement?.byId.get(q.id);
              const ratio = change && movement && movement.maxMagnitude > 0 ? change.magnitude / movement.maxMagnitude : 0;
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
                  <td className="change-cell">
                    {change ? (
                      <div className="change-stack">
                        <DeltaBadge direction={change.direction} text={change.deltaText} />
                        <DivergingBar direction={change.direction} ratio={ratio} />
                      </div>
                    ) : (
                      "—"
                    )}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </>
  );
}
