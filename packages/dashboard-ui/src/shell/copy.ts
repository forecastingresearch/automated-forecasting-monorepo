import { useEffect, useState } from "react";

/** Copy text to the clipboard; `copied` is true for a moment after. */
export function useCopy(): [copied: boolean, copy: (text: string) => void] {
  const [copied, setCopied] = useState(false);
  useEffect(() => {
    if (!copied) return;
    const timer = setTimeout(() => setCopied(false), 1200);
    return () => clearTimeout(timer);
  }, [copied]);
  const copy = (text: string) => {
    navigator.clipboard?.writeText(text).then(() => setCopied(true), () => {});
  };
  return [copied, copy];
}

/** The address of this page with an anchor, for a "copy link". */
export const linkTo = (id: string) => location.origin + location.pathname + location.search + "#" + id;
