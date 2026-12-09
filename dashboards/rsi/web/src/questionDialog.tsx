import { type DialogContent, type DialogView, Rationales } from "@fri/dashboard-ui";
import { formatDate } from "@fri/dashboard-ui/shell";
import { Comparison } from "./Comparison.tsx";
import { History } from "./History.tsx";
import { accessLabel, format, interval, type Model, modelsOf, point } from "./model.ts";
import { SurveyBlocks, SurveyText } from "./SurveyText.tsx";

/** Every question in survey order, for Previous and Next. */
export const questionIds = (model: Model) => model.sections.flatMap((section) => section.questions.map((q) => q.id));

/** What the dialog shows for one question: its forecasts, its definition, the models' reasons. */
export function questionDialog(model: Model, id: string, go: (id: string) => void): DialogContent | null {
  const q = model.questions.get(id);
  const section = model.sections.find((s) => q && s.questions.includes(q));
  if (!q || !section) return null;
  const latest = model.latest;
  const answer = latest?.answers[id];
  const range = interval(model, answer, id);
  const ids = questionIds(model);
  const index = ids.indexOf(id);
  const step = (other: string | undefined) => other && { label: other + " · " + model.questions.get(other)!.label, go: () => go(other) };
  const earlier = model.runs.filter((run) => run !== latest && run.answers[id]).reverse();

  const views: DialogView[] = [
    {
      name: "Forecasts",
      render() {
        if (!latest || !answer) return <p>Awaiting the first forecast for this question.</p>;
        return (
          <>
            <div className="table-wrap">
              <Comparison model={model} run={latest} id={id} />
            </div>
            <p className="meta">
              {latest.date ? `Run of ${formatDate(latest.date)}.` : "Example run."}
              {earlier.length > 0 && " Earlier runs open below."}
            </p>
            {earlier.map((run) => (
              <details key={run.id}>
                <summary>{(run.date ? formatDate(run.date) : "Example") + (run.method ? " · Historical forecasts" : "")}</summary>
                {run.method && <p className="meta">{run.method}</p>}
                <div className="table-wrap">
                  <Comparison model={model} run={run} id={id} />
                </div>
              </details>
            ))}
          </>
        );
      },
    },
    {
      name: "Definition",
      render: () => (
        <>
          <h3>Question</h3>
          <SurveyBlocks text={q.prompt} />
          <h3>Answer format</h3>
          <SurveyBlocks text={q.answer} />
          <h3>Resolution</h3>
          <SurveyBlocks text={q.resolution} />
          <h3>Section definitions</h3>
          <SurveyBlocks text={section.intro} />
        </>
      ),
    },
  ];
  if (latest && answer) {
    views.push({
      name: "Rationales",
      render: () => (
        <Rationales
          intro="Model rationales for this survey section."
          models={modelsOf(latest)}
          columns={(modelId) =>
            latest.arms.map((arm) => ({
              heading: accessLabel(model, arm),
              text: arm.models.find((m) => m.id === modelId)?.rationales?.[section.id] || "—",
            }))
          }
        />
      ),
    });
  }
  return {
    label: id + " · " + section.title,
    title: <SurveyText text={q.label} />,
    value: answer ? format(model, point(answer), id) : undefined,
    meta: answer && latest ? ["Ensemble forecast", latest.date ? "run of " + formatDate(latest.date) : "example run", range && "P10 to P90: " + range.replace("–", " to ")].filter(Boolean).join(" · ") : undefined,
    chart: answer ? <History model={model} id={id} tooltipId="question-tooltip" height={150} /> : undefined,
    views,
    steps: { previous: step(ids[index - 1]) || undefined, next: step(ids[index + 1]) || undefined, position: `${index + 1} of ${ids.length}` },
  };
}
