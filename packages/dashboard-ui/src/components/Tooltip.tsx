// The floating tooltip surface: React renders the content, Popper places it
// beside its reference and keeps it inside the viewport. One surface for a
// chart's point tooltip (PointTooltip) and for plain hover help (useHoverTooltip).
import { createPopper, type Instance, type Placement, type VirtualElement } from "@popperjs/core";
import { type KeyboardEvent, type ReactNode, type RefObject, useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";

export interface PointTooltipProps {
  /** Place beside this element … */
  anchor?: Element | null;
  /** … or beside the point (x, y), in the user units of the <svg> inside `box`. */
  box?: RefObject<Element | null>;
  x?: number;
  y?: number;
  children?: ReactNode;
  maxWidth?: number;
  /** The pointer can enter the tooltip (to scroll or select its content). */
  interactive?: boolean;
  /** Glide between positions instead of jumping, and fade in. */
  motion?: boolean;
  placement?: Placement;
  /** For the reference's aria-describedby. */
  id?: string;
}

interface Position {
  anchor?: Element | null;
  box?: RefObject<Element | null>;
  x: number;
  y: number;
}

function referenceRect(position: Position): DOMRect {
  if (position.anchor) return position.anchor.getBoundingClientRect();
  const svg = position.box?.current?.querySelector("svg");
  // Not laid out (or not a browser that lays SVG out): the box's own corner.
  const matrix = typeof svg?.getScreenCTM === "function" ? svg.getScreenCTM() : null;
  if (!svg || !matrix) return position.box?.current?.getBoundingClientRect() ?? new DOMRect(0, 0, 0, 0);
  const point = svg.createSVGPoint();
  point.x = position.x;
  point.y = position.y;
  const screen = point.matrixTransform(matrix);
  return new DOMRect(screen.x, screen.y, 0, 0);
}

/**
 * A tooltip that is open for as long as it is mounted: the caller owns
 * visibility (hover, focus, a pinned selection). Coordinates given through
 * `box` are SVG user units, mapped through the drawing's real screen matrix,
 * so they stay right when the chart is resized.
 */
export function PointTooltip({ anchor, box, x = 0, y = 0, children, maxWidth = 360, interactive = false, motion = false, placement = "right", id }: PointTooltipProps) {
  const root = useRef<HTMLDivElement>(null);
  const arrow = useRef<HTMLDivElement>(null);
  const popper = useRef<Instance | null>(null);
  const position = useRef<Position>({ anchor, box, x, y });
  position.current = { anchor, box, x, y };

  useLayoutEffect(() => {
    const element = root.current;
    if (!element) return;
    // The context is whose scrolling moves the reference. A tooltip mounted in
    // the same commit as its chart has no box yet, and is placed all the same.
    const reference: VirtualElement = { getBoundingClientRect: () => referenceRect(position.current), contextElement: anchor ?? box?.current ?? undefined };
    const instance = createPopper(reference, element, {
      placement,
      strategy: "absolute",
      modifiers: [
        { name: "offset", options: { offset: [0, 8] } },
        // A point tooltip may be wider than the space beside its point, so it
        // is also kept on screen along the axis it was placed on.
        { name: "preventOverflow", options: box && !anchor ? { altAxis: true, padding: 8 } : { padding: { top: 2, bottom: 2, left: 5, right: 5 } } },
        { name: "flip", options: { padding: 5 } },
        { name: "computeStyles", options: { adaptive: !motion } },
        { name: "arrow", options: { element: arrow.current, padding: 3 } },
      ],
    });
    instance.forceUpdate();
    popper.current = instance;
    return () => {
      instance.destroy();
      popper.current = null;
    };
  }, [anchor, box, motion, placement]);
  // After every render: the content or the point may have changed.
  useLayoutEffect(() => {
    popper.current?.forceUpdate();
  });

  return createPortal(
    <div ref={root} className="ui-tip" data-motion={motion ? "" : undefined} style={{ pointerEvents: interactive ? undefined : "none" }}>
      <div className="ui-tip-box" id={id} role="tooltip" style={{ maxWidth }}>
        <div className="ui-tip-content">{children}</div>
        <div ref={arrow} className="ui-tip-arrow" />
      </div>
    </div>,
    document.body,
  );
}

export interface HoverTooltip<K> {
  /** What is hovered or focused, or null. Render a PointTooltip with `anchor` while set. */
  active: { key: K; anchor: Element } | null;
  /** The id to give that PointTooltip. */
  id: string;
  hide: () => void;
  /** Props for the element that shows the tooltip for `key`. */
  target: (key: K) => {
    "aria-describedby": string | undefined;
    onMouseEnter: (event: { currentTarget: Element }) => void;
    onMouseLeave: () => void;
    onFocus: (event: { currentTarget: Element }) => void;
    onBlur: () => void;
    onKeyDown: (event: KeyboardEvent<Element>) => void;
  };
}

/**
 * Help that shows while the pointer is over a mark or the mark has keyboard
 * focus, and goes on Escape or a press elsewhere.
 */
export function useHoverTooltip<K = true>(): HoverTooltip<K> {
  const id = useId();
  const [active, setActive] = useState<{ key: K; anchor: Element } | null>(null);
  const hide = useCallback(() => setActive(null), []);
  const anchor = active?.anchor;
  useEffect(() => {
    if (!anchor) return;
    const onPress = (event: Event) => {
      if (!(event.target instanceof Node && anchor.contains(event.target))) hide();
    };
    document.addEventListener("pointerdown", onPress, true);
    return () => document.removeEventListener("pointerdown", onPress, true);
  }, [anchor, hide]);
  return {
    active,
    id,
    hide,
    target: (key) => {
      const show = (event: { currentTarget: Element }) => setActive({ key, anchor: event.currentTarget });
      return {
        "aria-describedby": active && Object.is(active.key, key) ? id : undefined,
        onMouseEnter: show,
        onMouseLeave: hide,
        onFocus: show,
        onBlur: hide,
        onKeyDown: (event) => {
          if (event.key === "Escape") hide();
        },
      };
    },
  };
}
