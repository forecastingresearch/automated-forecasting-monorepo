import { type KeyboardEvent, type PointerEvent, type RefObject, useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";

const CLOSE_DELAY_MS = 180;

interface Active<K> {
  key: K;
  anchor: Element;
}

export interface AnchoredTooltip<K> {
  /** The key whose tooltip is open, or null. Render the tooltip's content from it. */
  active: K | null;
  close: () => void;
  /** Props for the mark that opens the tooltip for `key`. */
  target: (key: K) => {
    "aria-describedby": string | undefined;
    onPointerEnter: (event: PointerEvent<Element>) => void;
    onPointerLeave: (event: PointerEvent<Element>) => void;
    onFocus: (event: { currentTarget: Element }) => void;
    onBlur: () => void;
    onClick: (event: { currentTarget: Element }) => void;
    onKeyDown: (event: KeyboardEvent<Element>) => void;
  };
  /** Props for the tooltip element itself (position: fixed). */
  tooltip: {
    ref: RefObject<HTMLDivElement>;
    id: string;
    role: "tooltip";
    hidden: boolean;
    onPointerEnter: () => void;
    onPointerLeave: () => void;
  };
}

/**
 * A tooltip anchored to a chart mark: opens on hover, focus, click or
 * Enter/Space; stays open while the pointer is in it (so its content can be
 * read and selected); closes on Escape, on a press elsewhere, and on scroll
 * unless the mark has keyboard focus. Placed above the mark when there is
 * room, otherwise below, and kept inside the viewport.
 */
export function useAnchoredTooltip<K>(id: string): AnchoredTooltip<K> {
  const [active, setActive] = useState<Active<K> | null>(null);
  const latest = useRef(active);
  latest.current = active;
  const tooltip = useRef<HTMLDivElement>(null);
  const timer = useRef<ReturnType<typeof setTimeout>>();

  const close = useCallback(() => {
    clearTimeout(timer.current);
    setActive(null);
  }, []);
  const closeSoon = useCallback(() => {
    clearTimeout(timer.current);
    timer.current = setTimeout(close, CLOSE_DELAY_MS);
  }, [close]);
  const open = useCallback((key: K, anchor: Element) => {
    clearTimeout(timer.current);
    setActive((current) => (current?.anchor === anchor ? current : { key, anchor }));
  }, []);

  const place = useCallback(() => {
    const tip = tooltip.current;
    if (!latest.current || !tip) return;
    const rect = latest.current.anchor.getBoundingClientRect();
    const width = tip.offsetWidth;
    const height = tip.offsetHeight;
    tip.style.left = Math.max(8, Math.min(innerWidth - width - 8, rect.left + (rect.width - width) / 2)) + "px";
    tip.style.top = (rect.top >= height + 12 ? rect.top - height - 8 : Math.max(8, Math.min(innerHeight - height - 8, rect.bottom + 8))) + "px";
  }, []);
  // After the content for the new mark has rendered, so its size is known.
  useLayoutEffect(place, [active, place]);

  useEffect(() => {
    const onKey = (event: globalThis.KeyboardEvent) => {
      if (event.key === "Escape") close();
    };
    const onPress = (event: Event) => {
      const current = latest.current;
      if (current && event.target !== current.anchor && !tooltip.current?.contains(event.target as Node)) close();
    };
    const onScroll = () => {
      const current = latest.current;
      if (current && document.activeElement === current.anchor) place();
      else if (current) close();
    };
    document.addEventListener("keydown", onKey);
    document.addEventListener("pointerdown", onPress);
    window.addEventListener("resize", place);
    window.addEventListener("scroll", onScroll);
    return () => {
      clearTimeout(timer.current);
      document.removeEventListener("keydown", onKey);
      document.removeEventListener("pointerdown", onPress);
      window.removeEventListener("resize", place);
      window.removeEventListener("scroll", onScroll);
    };
  }, [close, place]);

  return {
    active: active ? active.key : null,
    close,
    target: (key) => ({
      "aria-describedby": active && Object.is(active.key, key) ? id : undefined,
      onPointerEnter: (event) => open(key, event.currentTarget),
      onPointerLeave: (event) => {
        if (document.activeElement !== event.currentTarget) closeSoon();
      },
      onFocus: (event) => open(key, event.currentTarget),
      onBlur: close,
      onClick: (event) => open(key, event.currentTarget),
      onKeyDown: (event) => {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          open(key, event.currentTarget);
        }
      },
    }),
    tooltip: {
      ref: tooltip,
      id,
      role: "tooltip",
      hidden: !active,
      onPointerEnter: () => clearTimeout(timer.current),
      onPointerLeave: closeSoon,
    },
  };
}
