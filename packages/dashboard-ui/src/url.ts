// Links whose address comes from data (a model's cited source, a reference in
// a blob) go through here before they reach an href.

/**
 * `value` if it is an absolute http(s) URL, else undefined. Anything else a
 * blob might carry (javascript:, data:, a relative path, a non-string) is not
 * a link the page will follow.
 */
export function safeUrl(value: unknown): string | undefined {
  if (typeof value !== "string" || !/^https?:\/\//i.test(value)) return undefined;
  try {
    const url = new URL(value);
    return url.protocol === "http:" || url.protocol === "https:" ? value : undefined;
  } catch {
    return undefined;
  }
}
