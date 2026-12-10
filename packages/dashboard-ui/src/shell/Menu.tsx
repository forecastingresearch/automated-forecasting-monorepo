import { type ReactNode, useEffect, useRef, useState } from "react";
import { cx } from "../cx.ts";

/**
 * A button that opens a small list under it: the dashboard picker, Reports,
 * the models list. Outside click, Escape and a choice close it.
 */
export function Menu({
  button,
  label,
  className,
  align = "left",
  kind = "menu",
  children,
}: {
  button: ReactNode;
  /** Names the list for assistive technology. */
  label: string;
  className?: string;
  align?: "left" | "right";
  /** "dialog" for a list that holds text as well as choices. */
  kind?: "menu" | "dialog";
  children: ReactNode;
}) {
  const [open, setOpen] = useState(false);
  const root = useRef<HTMLSpanElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    if (!open) return;
    const outside = (event: PointerEvent) => {
      if (!root.current?.contains(event.target as Node)) setOpen(false);
    };
    const escape = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      setOpen(false);
      trigger.current?.focus();
    };
    document.addEventListener("pointerdown", outside);
    document.addEventListener("keydown", escape);
    return () => {
      document.removeEventListener("pointerdown", outside);
      document.removeEventListener("keydown", escape);
    };
  }, [open]);

  return (
    <span className="rel" ref={root}>
      <button ref={trigger} type="button" className={className} aria-haspopup={kind} aria-expanded={open} onClick={() => setOpen(!open)}>
        {button}
      </button>
      {open && (
        <div
          className={cx("menu", align === "right" && "right")}
          role={kind}
          aria-label={label}
          onClick={(event) => {
            const choice = (event.target as Element).closest("a,button");
            if (!choice) return;
            setOpen(false);
            if (choice.tagName === "BUTTON") trigger.current?.focus();
          }}
        >
          {children}
        </div>
      )}
    </span>
  );
}
