import { ModelTable } from "@fri/dashboard-ui";
import { accessLabel, type Model, modelsOf, type Run, withInterval } from "./model.ts";

/** One question in one run: each model under each web-access condition, then the ensemble. */
export function Comparison({ model, run, id }: { model: Model; run: Run; id: string }) {
  return (
    <ModelTable
      columns={run.arms.map((arm) => accessLabel(model, arm))}
      rows={[
        ...modelsOf(run).map((member) => ({
          label: member.label,
          cells: run.arms.map((arm) => withInterval(model, arm.models.find((m) => m.id === member.id)?.answers[id], id)),
        })),
        { label: "Ensemble", cells: run.arms.map((arm) => withInterval(model, arm.answers[id], id)) },
      ]}
    />
  );
}
