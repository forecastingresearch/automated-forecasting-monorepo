import type { ReactNode } from "react";
import { type FileContent, saveFile } from "../csv.ts";
import { cx } from "../cx.ts";

/**
 * The "Download the data" control. Give it `href` for a file published beside
 * the page (EEAI's and AIRO's zip), or `file` to make one in the browser from
 * the data the page already holds (RSI's CSV). A page that is not on the shell
 * yet uses components/Download.tsx, which has no `saveAs` and no `className`.
 */
export function Download({
  children,
  href,
  saveAs,
  file,
  disabled,
  id,
  className,
}: {
  children: ReactNode;
  href?: string;
  /** The name the browser saves `href` under, when it differs from the address. */
  saveAs?: string;
  file?: () => FileContent;
  disabled?: boolean;
  id?: string;
  className?: string;
}) {
  if (href !== undefined && !disabled) {
    return (
      <a className={cx("download", className)} id={id} href={href} download={saveAs || true}>
        {children}
      </a>
    );
  }
  return (
    <button className={cx("download", className)} id={id} type="button" disabled={disabled} onClick={() => file && saveFile(file())}>
      {children}
    </button>
  );
}
