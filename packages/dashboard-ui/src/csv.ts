// A download made in the browser from data the page already holds.

export type Cell = string | number | boolean | null | undefined;

/** RFC 4180 text: every field quoted, CRLF between rows, null and undefined empty. */
export function csvText(rows: Cell[][]): string {
  return rows.map((row) => row.map((value) => '"' + String(value ?? "").replaceAll('"', '""') + '"').join(",")).join("\r\n");
}

export interface FileContent {
  name: string;
  text: string;
  type?: string;
}

/** Hand the browser a file to save. */
export function saveFile({ name, text, type = "text/csv;charset=utf-8" }: FileContent): void {
  const url = URL.createObjectURL(new Blob([text], { type }));
  const link = document.createElement("a");
  link.href = url;
  link.download = name;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
