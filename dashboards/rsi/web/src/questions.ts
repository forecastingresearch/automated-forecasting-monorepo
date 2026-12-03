// Opening a question's detail dialog from anything that shows its forecast.
import { type HoverHint, opensDialog } from "@fri/dashboard-ui";
import type { MouseEvent } from "react";

export type OpenQuestion = (id: string, opener: HTMLElement) => void;

/**
 * Props for a control that is its own click target (a headline card's button).
 */
export function questionButton(id: string, hint: HoverHint, open: OpenQuestion) {
  return {
    ...hint.row,
    ...hint.trigger,
    "aria-haspopup": "dialog" as const,
    onClick: (event: MouseEvent<HTMLElement>) => open(id, event.currentTarget),
  };
}

/**
 * Props for a table row that opens the dialog wherever it is clicked, and for
 * the button inside it that keyboard users reach: [row, trigger].
 */
export function questionRow(id: string, hint: HoverHint, open: OpenQuestion) {
  return [
    {
      ...hint.row,
      onClick(event: MouseEvent<HTMLElement>) {
        const trigger = event.currentTarget.querySelector<HTMLElement>(".question-trigger");
        if (trigger && opensDialog(event, trigger)) open(id, trigger);
      },
    },
    { ...hint.trigger, "aria-haspopup": "dialog" as const },
  ] as const;
}
