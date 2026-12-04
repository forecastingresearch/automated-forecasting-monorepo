// Runtime schemas for the blobs a page reads. A schema checks a value, gives
// its TypeScript type (Infer), and prints itself as JSON Schema so the Python
// builders can be checked against the same contract (schemas/*.schema.json).
//
// Objects are open: a key the schema does not name is allowed and kept, so a
// builder can add a field without breaking a published page.

export type JsonSchema = { [key: string]: unknown };

export interface Schema<T> {
  /** Returns `value` itself, typed, or throws SchemaError naming the path. */
  parse(value: unknown, path?: string): T;
  json(): JsonSchema;
}

export type Infer<S> = S extends Schema<infer T> ? T : never;

export class SchemaError extends Error {
  readonly path: string;
  readonly expected: string;
  readonly value: unknown;

  constructor(path: string, expected: string, value: unknown) {
    super(`${path}: expected ${expected}, got ${describe(value)}`);
    this.name = "SchemaError";
    this.path = path;
    this.expected = expected;
    this.value = value;
  }
}

function describe(value: unknown): string {
  if (value === null) return "null";
  if (Array.isArray(value)) return "array";
  if (typeof value === "string") return JSON.stringify(value.length > 40 ? value.slice(0, 40) + "…" : value);
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  return typeof value;
}

function primitive<T>(type: "string" | "number" | "boolean", ok: (value: unknown) => boolean): Schema<T> {
  return {
    parse(value, path = "$") {
      if (!ok(value)) throw new SchemaError(path, type, value);
      return value as T;
    },
    json: () => ({ type }),
  };
}

export const string: Schema<string> = primitive("string", (v) => typeof v === "string");
/** A finite number: JSON has no NaN or Infinity. */
export const number: Schema<number> = primitive("number", (v) => typeof v === "number" && Number.isFinite(v));
export const boolean: Schema<boolean> = primitive("boolean", (v) => typeof v === "boolean");

/** Anything JSON can hold. For fields a page passes through or does not read. */
export const unknown: Schema<unknown> = { parse: (value) => value, json: () => ({}) };

export function literal<const T extends string | number | boolean | null>(...values: T[]): Schema<T> {
  return {
    parse(value, path = "$") {
      if (!values.includes(value as T)) throw new SchemaError(path, values.map((v) => JSON.stringify(v)).join(" | "), value);
      return value as T;
    },
    json: () => ({ enum: values }),
  };
}

export function array<T>(item: Schema<T>): Schema<T[]> {
  return {
    parse(value, path = "$") {
      if (!Array.isArray(value)) throw new SchemaError(path, "array", value);
      value.forEach((entry, index) => item.parse(entry, `${path}[${index}]`));
      return value as T[];
    },
    json: () => ({ type: "array", items: item.json() }),
  };
}

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** An object used as a map: every value has the same schema. */
export function record<T>(item: Schema<T>): Schema<Record<string, T>> {
  return {
    parse(value, path = "$") {
      if (!isObject(value)) throw new SchemaError(path, "object", value);
      for (const [key, entry] of Object.entries(value)) item.parse(entry, `${path}.${key}`);
      return value as Record<string, T>;
    },
    json: () => ({ type: "object", additionalProperties: item.json() }),
  };
}

const OPTIONAL = Symbol("optional");
export interface Optional<T> extends Schema<T> {
  readonly [OPTIONAL]: true;
}

/** A key an object may leave out (a published blob from before the key existed). */
export function optional<T>(schema: Schema<T>): Optional<T> {
  return { parse: (value, path) => schema.parse(value, path), json: () => schema.json(), [OPTIONAL]: true };
}

type Shape = Record<string, Schema<unknown>>;
type OptionalKeys<S extends Shape> = { [K in keyof S]: S[K] extends Optional<unknown> ? K : never }[keyof S];
type Simplify<T> = { [K in keyof T]: T[K] } & {};
export type InferShape<S extends Shape> = Simplify<
  { [K in Exclude<keyof S, OptionalKeys<S>>]: Infer<S[K]> } & { [K in OptionalKeys<S>]?: Infer<S[K]> }
>;

export function object<S extends Shape>(shape: S): Schema<InferShape<S>> {
  const keys = Object.keys(shape);
  const required = keys.filter((key) => !(OPTIONAL in shape[key]!));
  return {
    parse(value, path = "$") {
      if (!isObject(value)) throw new SchemaError(path, "object", value);
      for (const key of keys) {
        if (key in value) shape[key]!.parse(value[key], `${path}.${key}`);
        else if (required.includes(key)) throw new SchemaError(`${path}.${key}`, "a value", undefined);
      }
      return value as InferShape<S>;
    },
    json: () => ({
      type: "object",
      properties: Object.fromEntries(keys.map((key) => [key, shape[key]!.json()])),
      required,
    }),
  };
}

export function nullable<T>(schema: Schema<T>): Schema<T | null> {
  return {
    parse: (value, path) => (value === null ? null : schema.parse(value, path)),
    json: () => ({ anyOf: [schema.json(), { type: "null" }] }),
  };
}

export function union<const S extends Schema<unknown>[]>(...options: S): Schema<Infer<S[number]>> {
  return {
    parse(value, path = "$") {
      const failures: string[] = [];
      for (const option of options) {
        try {
          return option.parse(value, path) as Infer<S[number]>;
        } catch (error) {
          if (!(error instanceof SchemaError)) throw error;
          failures.push(error.message);
        }
      }
      throw new SchemaError(path, `one of ${options.length} shapes (${failures.join("; ")})`, value);
    },
    json: () => ({ anyOf: options.map((option) => option.json()) }),
  };
}
