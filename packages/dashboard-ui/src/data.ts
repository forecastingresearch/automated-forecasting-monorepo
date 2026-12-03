// The data-access boundary. A page asks for a blob by name and gets a checked,
// typed value; it never reads window.__NAME__ itself. Where the blob comes
// from is one argument, so moving a dashboard from data embedded in its page
// to a JSON file beside it, or to an API over the warehouse, changes no view.
import { type Schema, SchemaError } from "./schema.ts";

export interface BlobSource {
  /** The raw value for a blob name, or undefined/null when there is none. */
  read(name: string): unknown | Promise<unknown>;
}

/** Today: the Python kit splices `window.__NAME__ = {...}` into the page. */
export const embedded: BlobSource = {
  read: (name) => (globalThis as Record<string, unknown>)[`__${name}__`],
};

/** Next: a JSON file per blob, published beside the page (or served by an API). */
export function http(url: (name: string) => string, init?: RequestInit): BlobSource {
  return {
    async read(name) {
      const response = await fetch(url(name), init);
      if (response.status === 404) return undefined;
      if (!response.ok) throw new Error(`${name}: ${url(name)} answered HTTP ${response.status}`);
      return response.json();
    },
  };
}

export const sidecar = (directory = "data/"): BlobSource => http((name) => `${directory}${name}.json`);

export class BlobMissingError extends Error {
  readonly blob: string;

  constructor(blob: string) {
    super(`${blob}: this page carries no data`);
    this.name = "BlobMissingError";
    this.blob = blob;
  }
}

export interface LoadOptions {
  source?: BlobSource;
  /**
   * "throw" (default) rejects a blob that does not match its schema. "warn"
   * reports the mismatch on the console and returns the blob as it is: for a
   * live page, where published data outlives the frontend that first drew it
   * and a drifted field should not blank the whole page. Tests stay strict.
   */
  onInvalid?: "throw" | "warn";
}

export async function loadBlob<T>(name: string, schema: Schema<T>, options: LoadOptions = {}): Promise<T> {
  const value = await (options.source ?? embedded).read(name);
  if (value === undefined || value === null) throw new BlobMissingError(name);
  try {
    return schema.parse(value, name);
  } catch (error) {
    if (!(error instanceof SchemaError) || options.onInvalid !== "warn") throw error;
    console.error(`Dashboard data does not match its schema. ${error.message}`);
    return value as T;
  }
}
