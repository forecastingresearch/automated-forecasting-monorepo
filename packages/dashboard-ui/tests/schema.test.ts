import { describe, expect, expectTypeOf, it } from "vitest";
import * as s from "../src/schema.ts";

const Run = s.object({
  id: s.string,
  date: s.nullable(s.string),
  answers: s.record(s.object({ p50: s.optional(s.number) })),
  tags: s.array(s.literal("a", "b")),
  method: s.optional(s.string),
});

describe("schema", () => {
  it("returns the value itself, typed", () => {
    const value = { id: "r1", date: null, answers: { "Q1.1": { p50: 3 } }, tags: ["a"], extra: true };
    const run = Run.parse(value);
    expect(run).toBe(value);
    expectTypeOf(run).toEqualTypeOf<{
      id: string;
      date: string | null;
      answers: Record<string, { p50?: number }>;
      tags: ("a" | "b")[];
      method?: string;
    }>();
  });

  it("keeps keys it does not name, so a builder can add a field", () => {
    expect(() => Run.parse({ id: "r", date: "2026-01-01", answers: {}, tags: [], added_later: 1 })).not.toThrow();
  });

  it.each([
    [{ date: null, answers: {}, tags: [] }, "run.id: expected a value, got undefined"],
    [{ id: 7, date: null, answers: {}, tags: [] }, "run.id: expected string, got 7"],
    [{ id: "r", date: 2026, answers: {}, tags: [] }, "run.date: expected string, got 2026"],
    [{ id: "r", date: null, answers: { "Q1.1": { p50: "3" } }, tags: [] }, 'run.answers.Q1.1.p50: expected number, got "3"'],
    [{ id: "r", date: null, answers: [], tags: [] }, "run.answers: expected object, got array"],
    [{ id: "r", date: null, answers: {}, tags: ["a", "c"] }, 'run.tags[1]: expected "a" | "b", got "c"'],
    [{ id: "r", date: null, answers: {}, tags: [], method: null }, "run.method: expected string, got null"],
    [null, "run: expected object, got null"],
  ])("names the path of what is wrong: %#", (value, message) => {
    expect(() => Run.parse(value, "run")).toThrow(new s.SchemaError("", "", 0).constructor as typeof s.SchemaError);
    expect(() => Run.parse(value, "run")).toThrow(message);
  });

  it("rejects numbers JSON cannot hold", () => {
    expect(() => s.number.parse(NaN)).toThrow("expected number");
    expect(() => s.number.parse(Infinity)).toThrow("expected number");
  });

  it("tries each shape of a union and reports them all", () => {
    const either = s.union(s.string, s.array(s.number));
    expect(either.parse("x")).toBe("x");
    expect(either.parse([1])).toEqual([1]);
    expect(() => either.parse([true], "v")).toThrow(/v: expected one of 2 shapes \(v: expected string.*v\[0\]: expected number/);
    expectTypeOf(either.parse("x")).toEqualTypeOf<string | number[]>();
  });

  it("prints itself as JSON Schema", () => {
    expect(Run.json()).toEqual({
      type: "object",
      properties: {
        id: { type: "string" },
        date: { anyOf: [{ type: "string" }, { type: "null" }] },
        answers: { type: "object", additionalProperties: { type: "object", properties: { p50: { type: "number" } }, required: [] } },
        tags: { type: "array", items: { enum: ["a", "b"] } },
        method: { type: "string" },
      },
      required: ["id", "date", "answers", "tags"],
    });
    expect(s.unknown.json()).toEqual({});
    expect(s.union(s.boolean, s.string).json()).toEqual({ anyOf: [{ type: "boolean" }, { type: "string" }] });
  });
});
