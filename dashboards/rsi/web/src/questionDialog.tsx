import { type DialogContent, type DialogView, Rationales } from "@fri/dashboard-ui";
import { Comparison } from "./Comparison.tsx";
import { accessLabel, format, interval, type Model, modelsOf, point } from "./model.ts";
import { SurveyBlocks, SurveyText } from "./SurveyText.tsx";

/** What the dialog shows for one question: its forecasts, its definition, the models' reasons. */
export function questionDialog(model: Model, id: string, opener: HTMLElement): DialogContent | null {
  const q = model.questions.get(id);
  const section = model.sections.find((s) => q && s.questions.includes(q));
  if (!q || !section) return null;
  const latest = model.latest;
  const answer = latest?.answers[id];

  const views: DialogView[] = [
    {
      name: "Forecasts",
      render() {
        if (!latest || !answer) return <p>Awaiting the first forecast for this question.</p>;
        const range = interval(model, answer, id);
        return (
          <>
            <div className="question-median">
              <span className="label">{latest.arms.length > 1 ? "Median across ensembles" : "Ensemble forecast"}</span>
              <strong>{format(model, point(answer), id)}</strong>
              {range && <small>{"P10–P90 · " + range}</small>}
            </div>
            <Comparison model={model} run={latest} id={id} />
            {model.runs
              .filter((run) => run.method && run !== latest && run.answers[id])
              .map((run) => (
                <details key={run.id}>
                  <summary>{run.date + " · Historical forecasts"}</summary>
                  <p>{run.method}</p>
                  <Comparison model={model} run={run} id={id} />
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
  return { label: id + " · " + section.title, title: <SurveyText text={q.prompt} />, views, opener };
}
