// A chart lays itself out in the width its column actually has, so text stays
// at CSS-pixel size on a phone instead of scaling down with a fixed viewBox.
import { type RefObject, useEffect, useLayoutEffect, useState } from "react";

/** The measured width of `ref`'s element, rounded; `fallback` until it is laid out. */
export function useContainerWidth(ref: RefObject<Element | null>, fallback: number): number {
  const [width, setWidth] = useState(fallback);
  useLayoutEffect(() => {
    const element = ref.current;
    if (!element) return;
    const read = () => {
      const measured = element.getBoundingClientRect().width;
      if (measured > 0) setWidth(Math.round(measured));
    };
    read();
    if (typeof ResizeObserver === "undefined") {
      window.addEventListener("resize", read);
      return () => window.removeEventListener("resize", read);
    }
    const observer = new ResizeObserver(read);
    observer.observe(element);
    return () => observer.disconnect();
  }, [ref]);
  return width;
}

/** True while the viewport is at most `px` wide; follows rotation and resizes. */
export function useNarrow(px = 760): boolean {
  const query = `(max-width: ${px}px)`;
  const matches = () => typeof window !== "undefined" && !!window.matchMedia && window.matchMedia(query).matches;
  const [narrow, setNarrow] = useState(matches);
  useEffect(() => {
    if (typeof window === "undefined" || !window.matchMedia) return;
    const media = window.matchMedia(query);
    const onChange = (event: MediaQueryListEvent) => setNarrow(event.matches);
    setNarrow(media.matches);
    media.addEventListener("change", onChange);
    return () => media.removeEventListener("change", onChange);
  }, [query]);
  return narrow;
}
