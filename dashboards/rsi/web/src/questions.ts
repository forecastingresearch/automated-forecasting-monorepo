// Opening a question's detail dialog from anything that shows its forecast.
import { opensDialog } from "@fri/dashboard-ui";
import type { MouseEvent } from "react";

export type OpenQuestion = (id: string, opener: HTMLElement) => void;

/**
 * Props for a table row that opens the dialog wherever it is clicked, and for
 * the button inside it that keyboard users reach: [row, trigger].
 */
export function questionRow(id: string, open: OpenQuestion) {
  return [
    {
      onClick(event: MouseEvent<HTMLElement>) {
        const trigger = event.currentTarget.querySelector<HTMLElement>(".question-trigger");
        if (trigger && opensDialog(event, trigger)) open(id, trigger);
      },
    },
    { "aria-haspopup": "dialog" as const },
  ] as const;
}
