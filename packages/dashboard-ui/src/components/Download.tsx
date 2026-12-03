import type { ReactNode } from "react";
import { type FileContent, saveFile } from "../csv.ts";

/**
 * The "Download the data" control. Give it `href` for a file published beside
 * the page (EEAI's and AIRO's zip), or `file` to make one in the browser from
 * the data the page already holds (RSI's CSV).
 */
export function Download({
  children,
  href,
  file,
  disabled,
  id,
}: {
  children: ReactNode;
  href?: string;
  file?: () => FileContent;
  disabled?: boolean;
  id?: string;
}) {
  if (href !== undefined && !disabled) {
    return (
      <a className="download" id={id} href={href} download>
        {children}
      </a>
    );
  }
  return (
    <button className="download" id={id} type="button" disabled={disabled} onClick={() => file && saveFile(file())}>
      {children}
    </button>
  );
}
