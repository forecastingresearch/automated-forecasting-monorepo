import { type FocusEvent, type PointerEvent, type ReactElement, useCallback, useEffect, useMemo, useRef } from "react";

export interface HoverHint {
  /** Render once, anywhere in the page. */
  element: ReactElement;
  hide: () => void;
  /** Spread on the element the pointer hovers (a card row, a table row). */
  row: { onPointerMove: (event: PointerEvent) => void; onPointerLeave: () => void };
  /** Spread on the control inside it that keyboard focus lands on. */
  trigger: { "aria-describedby": string; onFocus: (event: FocusEvent<HTMLElement>) => void; onBlur: () => void };
}

function focusVisible(node: Element): boolean {
  try {
    return node.matches(":focus-visible");
  } catch {
    return true;
  }
}

/**
 * One line of help that follows the pointer over anything that opens a
 * dialog, and sits under the control on keyboard focus. Not shown for touch.
 */
export function useHoverHint(text: string, id = "forecast-detail-hint"): HoverHint {
  const ref = useRef<HTMLDivElement>(null);
  const hide = useCallback(() => {
    if (ref.current) ref.current.hidden = true;
  }, []);
  const show = useCallback((x: number, y: number, above: number) => {
    const hint = ref.current;
    if (!hint) return;
    hint.hidden = false;
    hint.style.left = Math.max(8, Math.min(x, innerWidth - hint.offsetWidth - 8)) + "px";
    hint.style.top = (y + hint.offsetHeight + 8 <= innerHeight ? y : Math.max(8, above - hint.offsetHeight)) + "px";
  }, []);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") hide();
    };
    document.addEventListener("keydown", onKey);
    window.addEventListener("resize", hide);
    return () => {
      document.removeEventListener("keydown", onKey);
      window.removeEventListener("resize", hide);
    };
  }, [hide]);

  return useMemo(
    () => ({
      // `hidden` is only ever changed through the ref, so React leaves it alone.
      element: (
        <div ref={ref} id={id} role="tooltip" className="detail-hint" hidden>
          {text}
        </div>
      ),
      hide,
      row: {
        onPointerMove(event) {
          if (event.pointerType !== "touch") show(event.clientX + 12, event.clientY + 18, event.clientY - 8);
        },
        onPointerLeave: hide,
      },
      trigger: {
        "aria-describedby": id,
        onFocus(event) {
          if (!focusVisible(event.currentTarget)) return;
          const rect = event.currentTarget.getBoundingClientRect();
          show(rect.left, rect.bottom + 6, rect.top - 6);
        },
        onBlur: hide,
      },
    }),
    [hide, id, show, text],
  );
}
