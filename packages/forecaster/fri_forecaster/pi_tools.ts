// FRI Forecaster: the pi extension. Generic over what is being forecast.
//
// Factored out of code/pi_harness/redlines_tools.ts (2026-10-05). The
// driver (harness.py) writes $FORECASTER_OUT/spec.json:
//
//   tool_cli        absolute path of tool_cli.py (the research tools)
//   research_tools  which of web_search / read_page to offer ([] = no research)
//   min_research    research calls that must return before submitting
//   tools           {name: {description, parameters?}} for every tool offered;
//                   `parameters`, a JSON schema, replaces the built-in one
//   cell_schema     JSON schema of ONE forecast cell
//   key_fields      fields of a cell that identify it, e.g. ["question_id","horizon"]
//   allowed_keys    every wanted key, fields joined by "|"
//   final_extra     {name: JSON schema} extra properties of submit_forecast
//
// Optional, each off by default (what the ForecastBench driver runs). AIRO's
// loop (redlines.llm.call_tools) sets them all:
//
//   floor_counts       "successful" (default): only research calls without an
//                      error count toward min_research; "returned": every call
//   coverage           question-group keys: submission waits for a web_search
//                      with `cause` = each key and `recent_days` set
//   withhold_final     the submit tools are not declared until the floor and
//                      coverage are met (default: declared, and refused)
//   warn_missing_keys  false: accept the final answer as sent (default true:
//                      one warning for unknown or missing keys)
//   max_turns          the turn limit (0 or omitted = unlimited): when > 0, from
//                      the last turn only submit_forecast is offered and the model
//                      is asked for it in words, for up to two more turns; then no
//                      tools. A reply in prose or output-limit cutoff gets a nudge
//                      when max_turns > 0 or withhold_final is set (with at most
//                      DEAD_LIMIT consecutive prose-only nudges when max_turns = 0)
//   flat_context       true or {carry?: [cell fields], carry_chars?: characters,
//                      compact_at?: tokens, keep_last?: deliveries,
//                      readback?: boolean}: for a call that delivers more than
//                      a context holds (EEAI's economy model, 2026-12-03).
//                      Keeps the latest `keep_last` (default 1) accepted
//                      submit_cells delivery turns whole so an intact example
//                      stays in context; older accepted calls (or every turn
//                      when keep_last=0) have each cell cut down to its key
//                      fields, `carry` fields, required fields, and an explicit
//                      `_omitted_by_harness` saved-to-disk marker (when the
//                      schema allows extra properties and fields were omitted).
//                      Never to {forecasts: []}: a model that reads its own
//                      deliveries as empty calls starts to make them
//                      (2026-12-04, 54 of 70). Each submit_cells result returns
//                      per-cell delivery receipts (new / updated / unchanged
//                      plus a generic payload summary). A call that delivers
//                      nothing (no cells, or cells with key/marker fields only)
//                      or a pure identical resend is refused and increments
//                      strikes; repeated overwrites without new cells while
//                      cells are still missing also trigger a stall reset once
//                      they repeat (saving the updated values on disk).
//                      STRIKE_LIMIT such calls in a row (or STALL_LIMIT
//                      consecutive no-new-cell calls while missing > 0), or a
//                      reply the provider refused, replace the conversation
//                      with the ledger (below) and go on, while cells keep
//                      arriving and at most RESET_LIMIT times each; after that
//                      the call stops. A built-in `get_cells` readback tool is
//                      offered (unless readback: false) to inspect saved cells;
//                      its toolResult is kept for one turn and then pruned. A
//                      reply in prose is answered with what is still missing,
//                      not with a request for the final answer. Compaction is
//                      ours, without a model call: the prompt again
//                      (prompt.txt) and a ledger of what is received and
//                      missing, plus the `carry` fields of the received cells,
//                      `carry_chars` characters of them per field (default
//                      CARRY_CHARS; past that the longest are shortened to one
//                      length, none is dropped). It runs when the provider's
//                      own token counts near the window (or pass
//                      `compact_at`), and whenever pi compacts on its own
//                      account, so pi's summary call, which can fail, is never
//                      made. flat.json counts empty calls, resend calls,
//                      refused replies and resets
//   debrief            {tool: {name, description, parameters}, prompt, retries,
//                      validator?: {file, function, kwargs}}: after the final
//                      answer, one more user turn offering only the debrief
//                      tool; deliveries merge, the validator's problems go back
//                      for up to `retries` more tries; written to debrief.json
//   extra_tools        [{name, description, parameters, handler: {module|file,
//                      function, kwargs?}, prune_result?, timeout_seconds?}]:
//                      declarative dashboard-defined tools executed via async
//                      `tool_cli.py call` (with timeout + AbortSignal). Active
//                      during normal forecast turns only (dropped on forcing
//                      and debrief); do not count toward min_research/coverage
//                      or pollute evidence. Under flat_context, prune_result:
//                      true delays toolResult pruning by 1 turn.
//
// Whatever the options, when pi's own compaction fails the conversation is
// compacted to that ledger instead (at the next turn's end, or once at the
// settle if the context was already full), and model.json records the model as
// pi resolved it. A call that still cannot go on stops at once and says why in
// fatal.json ({error, ...}; harness.run returns it as "fatal"): the context is
// full and compaction did not mend it, or DEAD_LIMIT replies in a row failed
// (each after pi's own retries of it) or were cut off, while the answer is still
// owed. A reply that ends in a provider error is not counted as a turn.
//
// Imports match the pi the harness is pinned to (harness.py
// PINNED_PI_VERSION; package.json: @earendil-works/pi-coding-agent 1.10.0).
//
// Tools: the research tools shell out to the Python implementations
// (tools.py, via tool_cli.py) so every harness shares one search
// stack; submit_cells appends pieces to pieces.jsonl; submit_forecast writes
// final.json. The driver merges them.
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";
import { execFile, execFileSync } from "node:child_process";
import { appendFileSync, readFileSync, realpathSync, statSync, writeFileSync } from "node:fs";
import { extname, resolve, sep } from "node:path";

const OUT = process.env.FORECASTER_OUT;
if (!OUT) throw new Error("FORECASTER_OUT is not set (the driver sets it)");
const PY = process.env.FORECASTER_PY || "python3";
const spec = JSON.parse(readFileSync(`${OUT}/spec.json`, "utf8"));
const keyFields: string[] = spec.key_fields;
const allowed = new Set<string>(spec.allowed_keys);
const minResearch: number = spec.min_research;
const countsAll = spec.floor_counts === "returned";
const coverage: string[] = spec.coverage || [];
const withholdFinal = !!spec.withhold_final;
const warnMissing = spec.warn_missing_keys !== false;
const maxTurns: number = spec.max_turns || 0;
const debrief = spec.debrief || null;
const submitValidator = spec.submit_validator || null;
type ExtraToolSpec = {
  name: string;
  description: string;
  parameters: any;
  handler: { module?: string; file?: string; function: string; kwargs?: Record<string, any> };
  prune_result?: boolean;
  timeout_seconds?: number;
};
const extraTools: ExtraToolSpec[] = Array.isArray(spec.extra_tools) ? spec.extra_tools : [];
const extraToolNames: string[] = extraTools.map((t) => t.name);
const DEFAULT_EXTRA_TIMEOUT_SECONDS = 60;
const EXTRA_TOOL_MAX_CHARS = 128 * 1024;
const EXTRA_TOOL_MAX_IMAGES = 4;
const EXTRA_TOOL_MAX_IMAGE_BYTES = 5 * 1024 * 1024;
const IMAGE_EQUIV_CHARS = 4800;
const ALLOWED_IMAGE_MIMES = new Set(["image/png", "image/jpeg", "image/webp", "image/gif"]);
const EXT_TO_MIME: Record<string, string> = {
  ".png": "image/png",
  ".jpg": "image/jpeg",
  ".jpeg": "image/jpeg",
  ".webp": "image/webp",
  ".gif": "image/gif",
};

function extractExtraImages(value: any): {
  cleanValue: any;
  images: Array<{ type: "image"; data: string; mimeType: string }>;
} {
  if (!value || typeof value !== "object" || Array.isArray(value) || !Array.isArray(value._pi_images)) {
    return { cleanValue: value, images: [] };
  }
  const cleanValue = { ...value };
  delete cleanValue._pi_images;
  const images: Array<{ type: "image"; data: string; mimeType: string }> = [];
  let outReal: string;
  try {
    outReal = realpathSync(OUT!);
  } catch {
    return { cleanValue, images };
  }
  const outPrefix = outReal.endsWith(sep) ? outReal : outReal + sep;
  for (const item of value._pi_images.slice(0, EXTRA_TOOL_MAX_IMAGES)) {
    if (!item || typeof item !== "object" || typeof item.path !== "string" || !item.path.trim()) continue;
    try {
      const candidate = resolve(outReal, item.path);
      const real = realpathSync(candidate);
      if (!real.startsWith(outPrefix)) continue;
      const st = statSync(real);
      if (!st.isFile() || st.size <= 0 || st.size > EXTRA_TOOL_MAX_IMAGE_BYTES) continue;
      const rawMime = typeof item.mimeType === "string" ? item.mimeType.trim().toLowerCase() : "";
      const mimeType = ALLOWED_IMAGE_MIMES.has(rawMime)
        ? rawMime
        : (EXT_TO_MIME[extname(real).toLowerCase()] || "image/png");
      const data = readFileSync(real).toString("base64");
      images.push({ type: "image", data, mimeType });
    } catch {
      // Ignore unreadable or out-of-bounds image entries rather than failing the tool call.
    }
  }
  return { cleanValue, images };
}
const flat: {
  carry?: string[];
  carry_chars?: number;
  compact_at?: number;
  keep_last?: number;
  readback?: boolean;
} | null = spec.flat_context ? (typeof spec.flat_context === "object" ? spec.flat_context : {}) : null;
const carry: string[] = Array.isArray(flat?.carry) ? flat!.carry! : [];
const rawKeepLast = flat && "keep_last" in flat && flat.keep_last !== undefined ? Number(flat.keep_last) : 1;
const keepLast = Number.isFinite(rawKeepLast) ? Math.max(0, Math.floor(rawKeepLast)) : 1;
const readbackEnabled = !!flat && !!spec.tools.submit_cells && flat.readback !== false;
// flat_context: the ledger's room for each carried field, in characters, and
// for any one cell's text within it.
const CARRY_CHARS = 60000;
const CARRY_ITEM_CHARS = 2000;
const carryChars = Number(flat?.carry_chars) > 0 ? Math.floor(Number(flat!.carry_chars)) : CARRY_CHARS;
// flat_context: submit_cells calls in a row that may deliver nothing (or pure
// resends / repeated same-key overwrites) before the conversation is replaced
// by the ledger; STALL_LIMIT caps consecutive no-new-cell calls even across
// different keys while cells are still missing. Each reset needs new cells
// received since the one before and is tried at most RESET_LIMIT times.
const STRIKE_LIMIT = 3;
const STALL_LIMIT = 4;
const RESET_LIMIT = 3;
const MAX_RECEIPTS = 50;
const READBACK_MAX_KEYS = 16;
const READBACK_MAX_BYTES = 64 * 1024;
const OMITTED_KEY = "_omitted_by_harness";
// A reply the provider's safety system refused or cut off, as pi 0.99.2 hands
// it on: stopReason "error", the provider's own stop reason kept in
// rawStopReason (Anthropic "refusal" and "sensitive", OpenAI "content_filter",
// Gemini "SAFETY" and its kin), and for Anthropic the refusal's explanation as
// the error message. harness.py (is_refusal) reads the trace the same way.
const REFUSAL_STOPS = new Set(["refusal", "sensitive", "content_filter", "safety", "prohibited_content", "blocklist", "spii", "recitation"]);
const REFUSAL_TEXT = /the model refused to complete|finish_reason: content_filter|stopped with: (sensitive|safety|prohibited_content|blocklist|spii|recitation)\b/i;
const isRefusal = (m: any) => m?.stopReason === "error" &&
  (REFUSAL_STOPS.has(String(m.rawStopReason || "").toLowerCase().split(".").pop()!) || REFUSAL_TEXT.test(m.errorMessage || ""));
// Replies in a row that may fail (a provider error pi's own retries did not
// outlast) or be cut off at the output limit before the call is given up: each is answered with a nudge, and without
// a bound a full context is nudged to the turn limit (441 times, 2026-12-03).
const DEAD_LIMIT = 3;
// Room kept under the context window, beyond one whole reply, for the tool
// results of the turn that triggers our compaction.
const RESULT_ROOM = 50000;
// Anthropic thinking-block binding beta header: lets Anthropic drop retained
// thinking blocks whose conversation prefix changed (compaction or context_edit)
// instead of failing with HTTP 400 "invalid thinking signature bound to a
// different conversation". Paired with client-side stripping of invalidated
// retained thinking blocks in the `context` hook below so protection holds on
// every Anthropic model (with or without supportsMidConvoEffort, adaptive or
// budget-based, native compaction or flat_context history rewrites).
const ANTHROPIC_THINKING_BINDING_BETA = "thinking-binding-controls-2026-08-01";

function isAnthropicMessagesModel(model: any): boolean {
  return model?.api === "anthropic-messages";
}

function isThinkingContentBlock(block: any): boolean {
  return block?.type === "thinking" || block?.type === "redacted_thinking";
}

// Identify assistant session entries whose conversation prefix (or own content)
// changed after they were produced:
//   1. Any assistant message preceding the latest `compaction` entry (retained
//      tail entries kept from `firstKeptEntryId` onward sit behind the new
//      compaction summary instead of their original prefix).
//   2. Any assistant message at `targetIdx <= i < editIdx` for any
//      `context_edit` entry targeting `targetIdx` (flat_context call shortening
//      or delayed tool-result pruning).
// Ordinary unmodified history and assistant messages produced AFTER a
// compaction/context_edit are never invalidated.
function invalidatedAnthropicAssistants(sessionManager: any): {
  invalidatedIds: Set<string>;
  projectedAssistantIds: string[];
} {
  const empty = { invalidatedIds: new Set<string>(), projectedAssistantIds: [] as string[] };
  if (!sessionManager || typeof sessionManager.getBranch !== "function") return empty;
  const branch: any[] = sessionManager.getBranch() || [];
  if (!branch.length) return empty;

  const indexById = new Map<string, number>();
  let latestCompactionIdx = -1;
  for (let i = 0; i < branch.length; i++) {
    const entry = branch[i];
    if (entry?.id) indexById.set(entry.id, i);
    if (entry?.type === "compaction") latestCompactionIdx = i;
  }

  const invalidatedIds = new Set<string>();
  if (latestCompactionIdx >= 0) {
    for (let i = 0; i < latestCompactionIdx; i++) {
      const entry = branch[i];
      if (entry?.type === "message" && entry.message?.role === "assistant" && entry.id) {
        invalidatedIds.add(entry.id);
      }
    }
  }
  for (let editIdx = 0; editIdx < branch.length; editIdx++) {
    const entry = branch[editIdx];
    if (entry?.type !== "context_edit" || !entry.targetId) continue;
    const targetIdx = indexById.get(entry.targetId);
    if (targetIdx === undefined) continue;
    for (let i = targetIdx; i < editIdx; i++) {
      const target = branch[i];
      if (target?.type === "message" && target.message?.role === "assistant" && target.id) {
        invalidatedIds.add(target.id);
      }
    }
  }

  const contextEntries: any[] = typeof sessionManager.buildContextEntries === "function"
    ? (sessionManager.buildContextEntries() || [])
    : branch;
  const latestEdits = new Map<string, any>();
  for (const entry of contextEntries) {
    if (entry?.type === "context_edit" && entry.targetId) {
      latestEdits.set(entry.targetId, entry);
    }
  }
  const projectedAssistantIds: string[] = [];
  for (const entry of contextEntries) {
    if (entry?.type !== "message" || entry.message?.role !== "assistant") continue;
    const edit = entry.id ? latestEdits.get(entry.id) : undefined;
    if (edit && edit.replacement === null) continue;
    if (entry.id) projectedAssistantIds.push(entry.id);
  }
  return { invalidatedIds, projectedAssistantIds };
}

// What providers say when the prompt no longer fits (pi-ai utils/overflow.js has
// the full list; pi's own verdict reaches us through session_compact_failed).
const OVERFLOW = /prompt is too long|input is too long|context[ _]length|context window|maximum context|exceeds? the (model'?s? )?(context|maximum)/i;
let research = 0;        // research calls that returned without an error
let researchFailed = 0;  // ...and those that did: they count toward the floor only under floor_counts "returned"
const covered = new Set<string>();
const received = new Map<string, any>();
const cap = (s: string, n = 8000) => (s.length > n ? s.slice(0, n) : s);
const keyOf = (f: any) => keyFields.map((k) => String(f?.[k])).join("|");
const counted = () => (countsAll ? research + researchFailed : research);
const uncovered = () => coverage.filter((k) => !covered.has(k));
let forcing = false;     // past the turn limit: submit_forecast is offered regardless
const unlocked = () => forcing || (counted() >= minResearch && uncovered().length === 0);

function runPy(args: string[], input?: string) {
  return JSON.parse(execFileSync(PY, [spec.tool_cli, ...args],
    { input, encoding: "utf8", maxBuffer: 64 * 1024 * 1024, env: process.env }));
}
function runPyAsync(
  args: string[],
  input: string,
  timeoutMs: number,
  signal?: AbortSignal,
): Promise<{ stdout: string; stderr: string }> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      const err: any = new Error("Aborted");
      err.name = "AbortError";
      err.code = "ABORT_ERR";
      reject(err);
      return;
    }
    const child = execFile(
      PY,
      [spec.tool_cli, ...args],
      {
        encoding: "utf8",
        maxBuffer: 64 * 1024 * 1024,
        env: process.env,
        timeout: timeoutMs,
        killSignal: "SIGKILL",
        signal,
      },
      (err, stdout, stderr) => {
        if (err) {
          (err as any).stdout = stdout;
          (err as any).stderr = stderr;
          reject(err);
        } else {
          resolve({ stdout: String(stdout ?? ""), stderr: String(stderr ?? "") });
        }
      },
    );
    if (child.stdin) {
      child.stdin.on("error", () => { /* ignore EPIPE if child exits before consuming stdin */ });
      child.stdin.end(input);
    }
  });
}
const py = (tool: string, args: any) => runPy([tool, JSON.stringify(args)]);
// A debrief or submit_validator payload can outgrow one argv string (128 KB on Linux): it goes on stdin.
const validated = (value: any, validator = debrief.validator): string[] =>
  (runPy(["validate"], JSON.stringify({ ...validator, value })).problems || []).map(String);

// A refused call: the model reads `body` as the tool's result.
function refuse(body: any) {
  return { content: [{ type: "text" as const, text: JSON.stringify(body) }], details: {}, isError: true };
}

function notYet(name: string) {
  const parts: string[] = [];
  if (counted() < minResearch) {
    parts.push(countsAll
      ? `${minResearch - counted()} more research call(s) must return first (${counted()} of ${minResearch} so far)`
      : `${minResearch - research} more successful research call(s) must return first (${research} of ${minResearch} so far; ${researchFailed} failed)`);
  }
  const missingCover = uncovered();
  if (missingCover.length) {
    parts.push(`a web_search with recent_days set and cause=<group> is still needed for: ${missingCover.join(", ")}`);
  }
  return refuse({ error: `${name} is not offered yet: ${parts.join("; ")}` });
}

function missing() {
  return [...allowed].filter((k) => !received.has(k));
}

function say(text: string) {
  return { type: "custom_message" as const, customType: "forecaster", content: text, display: true };
}

// flat_context: what is left of a delivered cell in the conversation once cut
// down. Its key fields, the carried ones, whatever else the tool's schema
// requires of a cell, and (when fields were actually omitted and the schema
// allows additional properties) an explicit `_omitted_by_harness` marker so
// pruned history cannot be mistaken for a bare-id call the model sent.
const cellItemSchema = spec.tools.submit_cells?.parameters?.properties?.forecasts?.items || spec.cell_schema || {};
const cellRequired: string[] = cellItemSchema.required || [];
const allowsMarker = cellItemSchema.additionalProperties !== false;
const shownFields = [...new Set([...keyFields, ...carry, ...cellRequired])];
// ...and a cell that is nothing but its key (or harness marker): no field
// beyond the key fields holds anything. A carried field is a value like any
// other: a cell may be its rationale and nothing else (EEAI's {question_id,
// rationale}), and that is also how it still reads once cut down.
const blank = (v: any) => v == null || (typeof v === "string" && !v.trim()) ||
  (typeof v === "object" && !Object.keys(v).length);
const bare = (f: any) => !Object.entries(f).some(([k, v]) => !keyFields.includes(k) && k !== OMITTED_KEY && !blank(v));
const stripMarker = (f: any) => {
  if (!f || typeof f !== "object" || !(OMITTED_KEY in f)) return f;
  const copy = { ...f };
  delete copy[OMITTED_KEY];
  return copy;
};
const ticked = (names: string[]) => names.map((k) => `\`${k}\``).join(", ");
const keyHint = keyFields.length === 1 ? `\`${keyFields[0]}\`` : `${ticked(keyFields)} joined by \`|\``;

// Key-order-insensitive JSON serialization for detecting unchanged resends.
function canonical(v: any): string {
  if (v === null || typeof v !== "object") return JSON.stringify(v);
  if (Array.isArray(v)) return "[" + v.map(canonical).join(",") + "]";
  return "{" + Object.keys(v).filter((k) => v[k] !== undefined).sort()
    .map((k) => JSON.stringify(k) + ":" + canonical(v[k])).join(",") + "}";
}

// Generic, schema-agnostic summary of a cell's payload fields (used in
// per-cell receipts and `_omitted_by_harness` markers).
function countLeaves(v: any): { sets: number; numbers: number; primitives: number } {
  if (v === null || typeof v !== "object") {
    return { sets: 0, numbers: typeof v === "number" ? 1 : 0, primitives: 1 };
  }
  if (Array.isArray(v)) {
    let sets = 0, numbers = 0, primitives = 0;
    let allPrim = v.length > 0;
    for (const x of v) {
      if (x !== null && typeof x === "object") allPrim = false;
      const c = countLeaves(x);
      sets += c.sets; numbers += c.numbers; primitives += c.primitives;
    }
    return { sets: allPrim ? 1 : sets, numbers, primitives };
  }
  const vals = Object.values(v).filter((x) => x !== undefined);
  if (!vals.length) return { sets: 0, numbers: 0, primitives: 0 };
  if (vals.every((x) => x === null || typeof x !== "object")) {
    return { sets: 1, numbers: vals.filter((x) => typeof x === "number").length, primitives: vals.length };
  }
  let sets = 0, numbers = 0, primitives = 0;
  for (const x of vals) {
    const c = countLeaves(x);
    sets += c.sets; numbers += c.numbers; primitives += c.primitives;
  }
  return { sets, numbers, primitives };
}

function summarizeField(name: string, v: any): string {
  if (typeof v === "string") return `${name}: ${v.length} chars`;
  if (typeof v === "number" || typeof v === "boolean") return `${name}: 1 value`;
  if (Array.isArray(v)) {
    const c = countLeaves(v);
    return c.numbers && c.numbers === c.primitives
      ? `${name}: ${v.length} items (${c.numbers} numbers)`
      : `${name}: ${v.length} items`;
  }
  if (v && typeof v === "object") {
    const c = countLeaves(v);
    if (c.sets > 0) {
      const unit = c.sets === 1 ? "set" : "sets";
      return c.numbers > 0
        ? `${name}: ${c.sets} ${unit} (${c.numbers} numbers)`
        : `${name}: ${c.sets} ${unit} (${c.primitives} values)`;
    }
    return `${name}: empty`;
  }
  return `${name}: empty`;
}

function summarizeFields(f: any, fields: string[]): string {
  return fields.filter((k) => f[k] !== undefined && !blank(f[k])).map((k) => summarizeField(k, f[k])).join(", ");
}

function summarizeCell(f: any): string {
  const nonKey = Object.keys(f).filter((k) => !keyFields.includes(k) && k !== OMITTED_KEY);
  return summarizeFields(f, nonKey);
}

function shorten(f: any, mode: "saved" | "duplicate" | "unknown" = "saved") {
  const kept = Object.fromEntries(Object.entries(f).filter(([k]) => shownFields.includes(k)));
  const omittedKeys = Object.keys(f).filter((k) => !shownFields.includes(k) && k !== OMITTED_KEY);
  if (omittedKeys.length && allowsMarker) {
    const summary = summarizeFields(f, omittedKeys) || omittedKeys.join(", ");
    if (mode === "saved") {
      kept[OMITTED_KEY] = `SAVED TO DISK (${summary}). Values removed from history; include full fields in new calls.`;
    } else if (mode === "duplicate") {
      kept[OMITTED_KEY] = `DUPLICATE RESEND (already saved on disk: ${summary}). Values removed from history; do not resend saved cells.`;
    } else {
      kept[OMITTED_KEY] = "NOT SAVED (unknown key). Values removed from history.";
    }
  }
  return kept;
}

// Said in the result of every submit_cells call that was run.
const CUT = `The harness now cuts this call's cells in the conversation down to ${ticked(shownFields)} to save room.`;
const READBACK_HINT = readbackEnabled ? " Use get_cells to inspect saved cells." : "";
const SHORTENED = `${CUT} They were sent whole, and what was accepted is saved on disk whole and need not be sent again: ` +
  `every call you make must still carry whole cells.${READBACK_HINT}`;
const KEPT_LATEST = `The harness keeps your latest ${keepLast === 1 ? "delivery" : `${keepLast} deliveries`} whole and cuts ` +
  `older submit_cells calls down to ${ticked(shownFields)} to save room. What was accepted is saved on disk whole and need not be ` +
  `sent again: every call you make must still carry whole cells.${READBACK_HINT}`;
const DELIVERY_NOTE = keepLast > 0 ? KEPT_LATEST : SHORTENED;
// ...and of one that was not (pi refused its arguments, or it was cut off): nothing of it is kept.
const EMPTIED = "The harness now empties this call's `forecasts` in the conversation to save room.";
// ...and of one that delivered nothing, which stays as it was sent.
const NOTHING = "Nothing was delivered by this call";

// flat_context: the whole of a compaction. pi puts it where the conversation
// was, so it carries the prompt (the first user message goes with the rest).
function ledger() {
  let prompt = "";
  try { prompt = readFileSync(`${OUT}/prompt.txt`, "utf8").trim(); } catch { /* a caller without prompt.txt */ }
  const miss = missing();
  const lines = [
    ...(prompt ? ["The task, as first given:", "", prompt, ""] : []),
    "===== PROGRESS (written by the harness, not by you) =====", "",
    "The conversation up to here was removed to make room." + (spec.tools.submit_cells
      ? ` What you delivered with submit_cells is saved on disk: it is not shown again and need not be sent again.${READBACK_HINT}` : ""),
    `Received so far: ${received.size} of ${allowed.size}.`,
    miss.length
      ? `Still missing (${miss.length}): ${miss.slice(0, 400).join(", ")}${miss.length > 400 ? `, and ${miss.length - 400} more (submit_cells lists them as you go)` : ""}.`
      : "Nothing is missing.",
    ...(research + researchFailed
      ? [`Research so far: ${research + researchFailed} tool call(s). Their results are no longer shown; search again for anything you need.`]
      : []),
  ];
  for (const field of carry) {
    const kept = [...received].filter(([, f]) => typeof f?.[field] === "string" && f[field].trim())
      .map(([k, f]) => [k, cap(String(f[field]).trim(), CARRY_ITEM_CHARS)] as [string, string]);
    if (!kept.length) continue;
    // Every cell keeps its line. Past the room, the longest texts are cut to
    // one length (the shorter ones stay whole): dropping the tail instead left
    // out the groups delivered last, the ones the next cells build on.
    const room = carryChars - kept.reduce((n, [k]) => n + k.length + 2, 0);
    const level = fit(kept.map(([, text]) => text.length), room);
    const cut = kept.filter(([, text]) => text.length > level).length;
    lines.push("", `Your ${field} for what you delivered` + (cut ? ` (${cut} of ${kept.length} shortened for length)` : "") + ":");
    for (const [k, text] of kept) lines.push(level > 0 ? `${k}: ${text.length > level ? text.slice(0, level - 1).trimEnd() + "…" : text}` : k);
  }
  lines.push("", finalDone ? "The final answer has been submitted."
    : !spec.tools.submit_cells && allowed.size === 0
      ? "Your work is in the workspace files on disk. Inspect them with ls/read, finish any remaining work and pass validation, then call submit_forecast once."
    : miss.length && spec.tools.submit_cells ? "Go on delivering what is missing with submit_cells, in small pieces, then call submit_forecast once."
    : "Now call submit_forecast with your final answer.");
  return lines.join("\n");
}

// The longest length to which every text can be cut for all of them to fit in
// `room` characters: texts no longer than it stay whole.
function fit(lengths: number[], room: number) {
  const total = lengths.reduce((a, b) => a + b, 0);
  if (total <= room) return Infinity;
  let left = Math.max(0, room), n = lengths.length;
  for (const len of [...lengths].sort((a, b) => a - b)) {
    if (len * n > left) return Math.floor(left / n);
    left -= len;
    n -= 1;
  }
  return Infinity;
}

let finalDone = false;   // one final answer per call
let finalWarned = false; // one chance to fix unknown/missing keys, then accepted as is
const cells = Type.Array(Type.Unsafe<any>(spec.cell_schema));
const paramsOf = (name: string, builtin: any) =>
  spec.tools[name]?.parameters ? Type.Unsafe<any>(spec.tools[name].parameters) : builtin;

// flat_context: what the turn's end leaves of each submit_cells call that was
// run, by tool call id ("keep": stays as sent; "immediate": pruned at this
// turn's end; "delivery": eligible to stay whole for `keepLast` deliveries).
type RanAction = { mode: "keep" } | { mode: "immediate" | "delivery"; forecasts: any[] };
const ran = new Map<string, RanAction>();
// Delayed context edits: `pendingCallEdits` holds the last `keepLast` accepted
// delivery turns waiting to be pruned when a newer delivery arrives;
// `pruneResults` / `pendingResultEdits` delay toolResult pruning (e.g.
// get_cells) by 1 turn so the model reads the result before it is shortened.
const pendingCallEdits: Array<{ targetId: string; replacement: any }> = [];
const pruneResults = new Map<string, string>();
const pendingResultEdits: Array<{ targetId: string; text: string }> = [];
let strikes = 0;         // consecutive empty calls, identical resends, or repeated same-key overwrites
let stallStrikes = 0;    // consecutive submit_cells calls with new === 0 while missing() > 0
let sameKeyStreak = 0;   // consecutive no-new-cell calls hitting the same accepted key set
let lastNoNewKeys: string | null = null;
let struckOut = false;   // ...hit the strike/stall limit with no reset left: the call stops at the turn's end
let resetDue = false;    // ...or with one: the turn's end replaces the conversation with the ledger
let resetReason = "";
let struckOutReason = "";
// Counted for the driver (flat.json), and to bound the resets: `at` is how many
// cells were received when the last one was made.
const stats = { empty_calls: 0, empty_call_resets: 0, resend_calls: 0, stall_resets: 0, refusals: 0, refusal_resets: 0 };
const resets = { strikes: { n: 0, at: -1 }, refusals: { n: 0, at: -1 } };
const saveStats = () => { if (flat) writeFileSync(`${OUT}/flat.json`, JSON.stringify(stats, null, 1)); };
function mayReset(r: { n: number; at: number }) {
  if (r.n >= RESET_LIMIT || (r.n > 0 && received.size <= r.at)) return false;
  r.n += 1;
  r.at = received.size;
  return true;
}
function resetProgressStreaks() {
  strikes = 0;
  stallStrikes = 0;
  sameKeyStreak = 0;
  lastNoNewKeys = null;
}

// flat_context: a submit_cells call with nothing in it. An error, and without
// the sentence about what is saved: answered like a delivery, it is one more
// example of a call that "worked" (2026-12-04).
function nothing(id: string, cells: number) {
  ran.set(id, { mode: "keep" });
  stats.empty_calls += 1;
  const miss = missing();
  // Not while a reset is already due at this turn's end: the calls of one
  // reply are answered together, and those after the third would count
  // against a ledger the model has not read yet.
  if (!resetDue && !struckOut) {
    strikes += 1;
    if (miss.length > 0) stallStrikes += 1;
    sameKeyStreak = 0;
    lastNoNewKeys = null;
  }
  let then = "";
  if (strikes >= STRIKE_LIMIT || (miss.length > 0 && stallStrikes >= STALL_LIMIT)) {
    const emptyStreak = strikes >= STRIKE_LIMIT;
    resetProgressStreaks();
    if (mayReset(resets.strikes)) {
      resetDue = true;
      resetReason = emptyStreak
        ? `${STRIKE_LIMIT} submit_cells calls in a row delivered nothing`
        : `${STALL_LIMIT} submit_cells calls in a row added no new cells`;
      if (emptyStreak) stats.empty_call_resets += 1; else stats.stall_resets += 1;
      then = emptyStreak
        ? ` That is ${STRIKE_LIMIT} such calls in a row: the conversation is now replaced by a note of your progress.`
        : ` That is ${STALL_LIMIT} no-progress calls in a row: the conversation is now replaced by a note of your progress.`;
    } else {
      struckOut = true;
      struckOutReason = emptyStreak
        ? `${STRIKE_LIMIT} submit_cells calls in a row delivered nothing (no cells, or cells without values), ` +
          `again after the conversation was replaced by the ledger (${stats.empty_calls} such calls in all)`
        : `${STALL_LIMIT} submit_cells calls in a row added no new cells, ` +
          `again after the conversation was replaced by the ledger (${stats.empty_calls} empty and ${stats.resend_calls} resend calls in all)`;
      then = emptyStreak
        ? ` That is ${STRIKE_LIMIT} such calls in a row again: the call stops here.`
        : ` That is ${STALL_LIMIT} no-progress calls in a row again: the call stops here.`;
    }
  }
  saveStats();
  return refuse({
    error: `${NOTHING}: ` + (cells ? `its ${cells} cell(s) held only ${ticked(keyFields)} and no values` : "`forecasts` was empty") +
      ". Earlier submit_cells calls look short in this conversation only because the harness cuts them down once they are accepted: " +
      "each was sent with whole cells. Call submit_cells again with whole cells, every field the task asks for, for what is still missing." + then,
    accepted: 0, received: received.size, of: allowed.size, missing: miss.length, missing_first: miss.slice(0, 20) });
}

export default function (pi: ExtensionAPI) {
  const research_tools: string[] = spec.research_tools;
  const submitTools = [...(spec.tools.submit_cells ? ["submit_cells"] : []), "submit_forecast"];
  const unlockedTools = [...submitTools, ...(readbackEnabled ? ["get_cells"] : [])];
  let phase: "forecast" | "debrief" | "done" = "forecast";
  const offer = () => pi.setActiveTools(
    unlocked() || !withholdFinal
      ? [...research_tools, ...extraToolNames, ...unlockedTools]
      : [...research_tools, ...extraToolNames],
  );

  function researched(params: any, r: any, isSearch: boolean) {
    const ok = r && !r.error;
    if (ok) research += 1; else researchFailed += 1;
    if (isSearch && params?.cause != null && params?.recent_days && (ok || countsAll)) covered.add(String(params.cause));
    if (withholdFinal) offer();
  }

  if (research_tools.includes("web_search")) pi.registerTool({
    name: "web_search", label: "web_search",
    description: spec.tools.web_search.description,
    parameters: paramsOf("web_search", Type.Object({
      query: Type.String(),
      max_results: Type.Optional(Type.Integer({ minimum: 1, maximum: 10 })),
      recent_days: Type.Optional(Type.Integer({ minimum: 1 })),
    })),
    async execute(_id, params) {
      const r = py("web_search", params);
      researched(params, r, true);
      return { content: [{ type: "text", text: cap(JSON.stringify(r)) }], details: r };
    },
  });
  if (research_tools.includes("read_page")) pi.registerTool({
    name: "read_page", label: "read_page",
    description: spec.tools.read_page.description,
    parameters: paramsOf("read_page", Type.Object({ url: Type.String(), offset: Type.Optional(Type.Integer({ minimum: 0 })) })),
    async execute(_id, params) {
      const r = py("read_page", params);
      researched(params, r, false);
      return { content: [{ type: "text", text: cap(JSON.stringify(r)) }], details: r };
    },
  });
  for (const t of extraTools) {
    const timeoutSec = Number(t.timeout_seconds) > 0 ? Number(t.timeout_seconds) : DEFAULT_EXTRA_TIMEOUT_SECONDS;
    const timeoutMs = Math.max(1, Math.round(timeoutSec * 1000));
    pi.registerTool({
      name: t.name,
      label: t.name,
      description: t.description,
      parameters: Type.Unsafe<any>(t.parameters),
      async execute(id, params: any, signal) {
        if (phase !== "forecast" || forcing) {
          return refuse({ error: `${t.name} is only available during normal forecast turns` });
        }
        const payload = JSON.stringify({ handler: t.handler, params: params ?? {}, workdir: OUT });
        let stdout: string;
        try {
          ({ stdout } = await runPyAsync(["call"], payload, timeoutMs, signal));
        } catch (err: any) {
          if (signal?.aborted || err?.name === "AbortError" || err?.code === "ABORT_ERR") {
            return refuse({ error: `${t.name} aborted` });
          }
          if (err?.killed && err?.signal === "SIGKILL") {
            return refuse({ error: `${t.name} timed out after ${timeoutSec}s` });
          }
          if (typeof err?.stdout === "string" && err.stdout.trim()) {
            try {
              const parsed = JSON.parse(err.stdout);
              if (parsed && typeof parsed === "object" && parsed.error) {
                return refuse({ error: String(parsed.error) });
              }
            } catch { /* fall through to generic failure message */ }
          }
          const detail = cap(String(err?.stderr || err?.message || err).trim() || "subprocess failed", 1000);
          return refuse({ error: `${t.name} failed: ${detail}` });
        }
        let envelope: any;
        try {
          envelope = JSON.parse(stdout);
        } catch {
          return refuse({ error: `${t.name} returned invalid JSON: ${cap(stdout.trim() || "(empty stdout)", 500)}` });
        }
        if (!envelope || typeof envelope !== "object" || typeof envelope.ok !== "boolean") {
          return refuse({ error: `${t.name} returned malformed response` });
        }
        if (!envelope.ok) {
          return refuse({ error: String(envelope.error || `${t.name} failed`) });
        }
        const rawValue = envelope.result === undefined ? null : envelope.result;
        const { cleanValue, images } = extractExtraImages(rawValue);
        const rawText = typeof cleanValue === "string" ? cleanValue : JSON.stringify(cleanValue);
        const text = rawText.length > EXTRA_TOOL_MAX_CHARS
          ? `${rawText.slice(0, EXTRA_TOOL_MAX_CHARS)}... [truncated; ${rawText.length} chars total]`
          : rawText;
        if (flat && t.prune_result) {
          const imgNote = images.length ? ` + ${images.length} image(s)` : "";
          pruneResults.set(id, `[${t.name} result (${rawText.length} chars${imgNote}) omitted after reading; call ${t.name} again if needed]`);
        }
        const content: Array<{ type: "text"; text: string } | { type: "image"; data: string; mimeType: string }> = [
          { type: "text" as const, text },
          ...images,
        ];
        return { content, details: cleanValue };
      },
    });
  }
  if (spec.tools.submit_cells) pi.registerTool({
    name: "submit_cells", label: "submit_cells",
    description: spec.tools.submit_cells.description,
    parameters: paramsOf("submit_cells", Type.Object({ forecasts: cells })),
    async execute(id, params: any) {
      if (!unlocked()) return notYet("submit_cells");
      const rawSent: any[] = Array.isArray(params.forecasts) ? params.forecasts : [];
      // flat_context: strip any echoed `_omitted_by_harness` marker so it never
      // pollutes stored cells or counts as a value.
      const sent: any[] = flat ? rawSent.map(stripMarker) : rawSent;
      // flat_context: a cell that is only its key is not a delivery. It is what
      // the model reads of its earlier calls, sent back (2026-12-04).
      const empty = flat ? sent.filter((f) => f && typeof f === "object" && bare(f)) : [];
      if (flat && empty.length === sent.length) return nothing(id, sent.length);
      const taken: any[] = [];
      const receipts: Array<{ key: string; status: "new" | "updated" | "unchanged"; stored: string }> = [];
      let nNew = 0, nUpdated = 0, nUnchanged = 0;
      for (const f of sent) {
        if (f && typeof f === "object" && allowed.has(keyOf(f)) && !empty.includes(f)) {
          const k = keyOf(f);
          if (flat) {
            const prev = received.get(k);
            let status: "new" | "updated" | "unchanged";
            if (!prev) {
              status = "new";
              nNew += 1;
            } else if (canonical(prev) === canonical(f)) {
              status = "unchanged";
              nUnchanged += 1;
            } else {
              status = "updated";
              nUpdated += 1;
            }
            receipts.push({ key: k, status, stored: summarizeCell(f) });
            if (status !== "unchanged") received.set(k, f);
          } else {
            received.set(k, f);
          }
          taken.push(f);
        }
      }
      const n = taken.length;
      const miss = missing();

      // flat_context: pure identical resend (all accepted cells already saved
      // identically on disk). Refuse without duplicating pieces.jsonl, and
      // count it toward the 3-strike reset rule.
      if (flat && n > 0 && nNew === 0 && nUpdated === 0) {
        const keySig = [...new Set(taken.map(keyOf))].sort().join(",");
        stats.resend_calls += 1;
        if (!resetDue && !struckOut) {
          strikes += 1;
          if (miss.length > 0) stallStrikes += 1;
          sameKeyStreak = keySig === lastNoNewKeys ? sameKeyStreak + 1 : 1;
          lastNoNewKeys = keySig;
        }
        let then = "";
        if (strikes >= STRIKE_LIMIT || (miss.length > 0 && (sameKeyStreak >= STRIKE_LIMIT || stallStrikes >= STALL_LIMIT))) {
          resetProgressStreaks();
          if (mayReset(resets.strikes)) {
            resetDue = true;
            resetReason = `${STRIKE_LIMIT} submit_cells calls in a row made no progress (pure resends)`;
            stats.stall_resets += 1;
            then = ` That is ${STRIKE_LIMIT} no-progress calls in a row: the conversation is now replaced by a note of your progress.`;
          } else {
            struckOut = true;
            struckOutReason = `${STRIKE_LIMIT} submit_cells calls in a row made no progress (pure resends), ` +
              `again after the conversation was replaced by the ledger (${stats.resend_calls} resend calls in all)`;
            then = ` That is ${STRIKE_LIMIT} no-progress calls in a row again: the call stops here.`;
          }
        }
        saveStats();
        ran.set(id, { mode: "immediate", forecasts: taken.map((f) => shorten(f, "duplicate")) });
        const errBody: any = {
          error: `Pure resend: all ${nUnchanged} cell(s) were already saved identically on disk — do not resend them; ` +
            (miss.length ? "proceed to missing_first." : "nothing is missing — call submit_forecast.") + then,
          accepted: 0, new: 0, updated: 0, unchanged: nUnchanged,
          received: received.size, of: allowed.size, missing: miss.length,
          receipts: receipts.slice(0, MAX_RECEIPTS),
          ...(receipts.length > MAX_RECEIPTS ? { receipts_omitted: receipts.length - MAX_RECEIPTS } : {}),
          missing_first: miss.slice(0, 20),
          ...(empty.length ? { not_accepted_without_values: empty.map(keyOf).slice(0, 20) } : {}),
        };
        return refuse(errBody);
      }

      // flat_context: track progress and detect repeated same-key / jittered
      // overwrites when cells are still missing, while always saving the
      // updated values so intentional revisions are never lost.
      let note = "";
      let pruneImmediately = false;
      if (flat) {
        if (nNew > 0) {
          resetProgressStreaks();
          if (nUnchanged > 0) {
            note = "Unchanged cells were already saved identically on disk — no need to resend them.";
          }
        } else if (nUpdated > 0) {
          if (miss.length > 0) {
            const keySig = [...new Set(taken.map(keyOf))].sort().join(",");
            if (!resetDue && !struckOut) {
              stallStrikes += 1;
              sameKeyStreak = keySig === lastNoNewKeys ? sameKeyStreak + 1 : 1;
              lastNoNewKeys = keySig;
              if (sameKeyStreak >= 2) {
                stats.resend_calls += 1;
                strikes += 1;
                saveStats();
              }
            }
            if (sameKeyStreak >= STRIKE_LIMIT || strikes >= STRIKE_LIMIT || stallStrikes >= STALL_LIMIT) {
              pruneImmediately = true;
              resetProgressStreaks();
              if (mayReset(resets.strikes)) {
                resetDue = true;
                resetReason = "submit_cells calls in a row overwrote existing cells without adding any new cells";
                stats.stall_resets += 1;
                note = "Repeated overwrites without adding any new cells: your updates were saved, and the conversation is now replaced by a note of your progress so you can move on to missing_first.";
              } else {
                struckOut = true;
                struckOutReason = `submit_cells calls in a row added no new cells (repeated overwrites), again after the conversation was replaced by the ledger (${stats.resend_calls} resend calls in all)`;
                note = "Repeated overwrites without adding any new cells again after the ledger reset: your updates were saved, and the call stops here.";
              }
              saveStats();
            } else if (sameKeyStreak >= 2) {
              pruneImmediately = true;
              note = "You are repeatedly overwriting the same already-saved cell(s) without adding new cells; your updates are saved on disk — proceed to missing_first.";
            } else if (nUnchanged > 0) {
              note = "No new cells were added; unchanged cells were already saved identically on disk — do not resend them; proceed to missing_first.";
            }
          } else {
            // Nothing is missing: intentional post-delivery revision is allowed.
            resetProgressStreaks();
          }
        }
      }

      // flat_context: what the turn's end leaves of the call. With nothing
      // accepted (no key that was asked for), the keys it sent, and an error:
      // never an empty call that reads as a delivery.
      const none = !!flat && !n;
      if (flat) {
        if (none) {
          ran.set(id, { mode: "immediate", forecasts: sent.filter((f) => f && typeof f === "object").map((f) => shorten(f, "unknown")) });
        } else {
          ran.set(id, { mode: pruneImmediately ? "immediate" : "delivery", forecasts: taken.map((f) => shorten(f, "saved")) });
        }
      }
      // The cells without values are not written among the pieces: the driver
      // takes the last cell written for a key, and would take an empty one.
      const toWrite = flat
        ? (empty.length ? sent.filter((f) => !empty.includes(f)) : sent)
        : params.forecasts;
      appendFileSync(`${OUT}/pieces.jsonl`, JSON.stringify({ t: Date.now(), accepted: n,
        forecasts: toWrite,
        ...(empty.length ? { without_values: empty.map(keyOf) } : {}) }) + "\n");
      const r: any = flat
        ? {
            accepted: n, new: nNew, updated: nUpdated, unchanged: nUnchanged,
            received: received.size, of: allowed.size, missing: miss.length,
            ...(receipts.length ? { receipts: receipts.slice(0, MAX_RECEIPTS) } : {}),
            ...(receipts.length > MAX_RECEIPTS ? { receipts_omitted: receipts.length - MAX_RECEIPTS } : {}),
            missing_first: miss.slice(0, 20),
            ...(empty.length ? { not_accepted_without_values: empty.map(keyOf).slice(0, 20) } : {}),
            ...(note ? { note } : {}),
          }
        : {
            accepted: n, received: received.size, of: allowed.size, missing: miss.length, missing_first: miss.slice(0, 20),
            ...(empty.length ? { not_accepted_without_values: empty.map(keyOf).slice(0, 20) } : {}),
          };
      if (none) {
        return { content: [{ type: "text" as const, text: JSON.stringify({ error: "None of this call's cells was accepted: " +
          "their keys are not among those asked for (missing_first has the next ones that are).", ...r }) + ` ${CUT}` }], details: r, isError: true };
      }
      return { content: [{ type: "text", text: JSON.stringify(r) + (flat ? ` ${DELIVERY_NOTE}` : "") }], details: r };
    },
  });
  if (readbackEnabled) pi.registerTool({
    name: "get_cells", label: "get_cells",
    description: `Read back full values of cells you already submitted with submit_cells (saved on disk, even after older calls are shortened in conversation). Pass up to ${READBACK_MAX_KEYS} keys (${keyHint}). Results are shown for one turn and then shortened in history to save context.`,
    parameters: Type.Object({
      keys: Type.Array(Type.String(), {
        minItems: 1,
        maxItems: READBACK_MAX_KEYS,
        description: `Keys of previously submitted cells to read back (${keyHint}).`,
      }),
    }),
    async execute(id, params: any) {
      if (!unlocked()) return notYet("get_cells");
      const reqKeys: string[] = Array.isArray(params?.keys) ? [...new Set<string>(params.keys.map(String))] : [];
      const outCells: Record<string, any> = {};
      const miss: string[] = [];
      const unknown: string[] = [];
      const omittedForSize: string[] = [];
      let bytes = 0;
      for (const k of reqKeys) {
        if (!allowed.has(k)) {
          unknown.push(k);
        } else if (!received.has(k)) {
          miss.push(k);
        } else {
          const cell = received.get(k);
          const sz = Buffer.byteLength(JSON.stringify(cell), "utf8");
          if (Object.keys(outCells).length > 0 && bytes + sz > READBACK_MAX_BYTES) {
            omittedForSize.push(k);
          } else {
            outCells[k] = cell;
            bytes += sz;
          }
        }
      }
      const body: any = {
        cells: outCells,
        missing: miss,
        unknown,
        ...(omittedForSize.length ? { omitted_for_size: omittedForSize } : {}),
      };
      const foundKeys = Object.keys(outCells);
      pruneResults.set(id, `[get_cells result for ${foundKeys.length ? foundKeys.join(", ") : "no saved cells"} omitted after reading; call get_cells again if needed]`);
      return { content: [{ type: "text", text: JSON.stringify(body) }], details: { keys: foundKeys, missing: miss, unknown } };
    },
  });
  const finalProps: Record<string, any> = {
    forecasts: Type.Optional(cells),
    rationale: Type.String(),
    key_sources: Type.Optional(Type.Array(Type.String())),
  };
  for (const [k, s] of Object.entries(spec.final_extra || {})) finalProps[k] = Type.Unsafe<any>(s);
  pi.registerTool({
    name: "submit_forecast", label: "submit_forecast",
    description: spec.tools.submit_forecast.description,
    parameters: paramsOf("submit_forecast", Type.Object(finalProps)),
    async execute(_id, params: any) {
      if (!unlocked()) return notYet("submit_forecast");
      if (finalDone) return refuse({ error: "submit_forecast was already called; stop here." });
      // flat_context: the final answer's cells replace the pieces', and a cell
      // that is only its key (or harness marker) would replace a delivered one
      // with nothing. Strip echoed markers and leave out valueless cells.
      if (flat && Array.isArray(params.forecasts)) {
        params = { ...params, forecasts: params.forecasts.map(stripMarker) };
      }
      const valueless = flat && Array.isArray(params.forecasts)
        ? params.forecasts.filter((f: any) => f && typeof f === "object" && bare(f)) : [];
      if (valueless.length) params = { ...params, forecasts: params.forecasts.filter((f: any) => !valueless.includes(f)) };
      const unknown = (params.forecasts || []).filter((f: any) => !allowed.has(keyOf(f))).map(keyOf);
      const have = new Set([...received.keys(), ...(params.forecasts || []).map(keyOf).filter((k: string) => allowed.has(k))]);
      const stillMissing = [...allowed].filter((k) => !have.has(k));
      if (warnMissing && (unknown.length || stillMissing.length) && !finalWarned) {
        finalWarned = true;
        return refuse({ error: "not submitted: fix and call submit_forecast again", unknown_keys: unknown, missing_keys: stillMissing });
      }
      if (submitValidator && !forcing) {
        let problems: string[] = [];
        try {
          problems = validated(params, submitValidator);
        } catch (e: any) {
          return refuse({ error: `submission validator failed: ${cap(String(e?.message || e), 500)}` });
        }
        if (problems.length) {
          return refuse({
            error: "submission validation failed: fix these issues and call submit_forecast again",
            total_problems: problems.length,
            problems: problems.slice(0, 50),
          });
        }
      }
      finalDone = true;
      writeFileSync(`${OUT}/final.json`, JSON.stringify({ t: Date.now(), research, research_failed: researchFailed, forced: forcing, answer: params,
        ...(valueless.length ? { without_values: valueless.map(keyOf) } : {}) }, null, 1));
      const r = { ok: true, received: received.size, of: allowed.size, in_final: (params.forecasts || []).length,
        ...(valueless.length ? { not_accepted_without_values: valueless.map(keyOf).slice(0, 20) } : {}) };
      return { content: [{ type: "text", text: JSON.stringify(r) + (debrief ? "" : " Done: stop here.") }], details: r };
    },
  });

  // The debrief: deliveries merge; the merged whole is validated.
  const d = { result: null as any, complete: false, attempts: 0, problems: [] as string[], error: null as string | null };
  let debriefCalled = false;
  const saveDebrief = () => writeFileSync(`${OUT}/debrief.json`, JSON.stringify(d, null, 1));
  const parsed = (args: any) => {
    if (!args || typeof args !== "object" || Array.isArray(args)) return args;
    const out: Record<string, any> = {};
    for (const [k, v] of Object.entries(args)) {
      let x: any = v;
      if (typeof v === "string" && v.trim().startsWith("{")) { try { x = JSON.parse(v); } catch { /* not JSON: kept */ } }
      out[k] = x;
    }
    return out;
  };
  if (debrief) pi.registerTool({
    name: debrief.tool.name, label: debrief.tool.name,
    description: debrief.tool.description,
    parameters: Type.Unsafe<any>(debrief.tool.parameters),
    async execute(_id, params: any) {
      if (phase !== "debrief") return refuse({ error: `${debrief.tool.name} is offered after submit_forecast` });
      debriefCalled = true;
      const args = parsed(params);
      d.result = d.result && typeof d.result === "object" && args && typeof args === "object" ? { ...d.result, ...args } : args;
      try {
        d.problems = debrief.validator ? validated(d.result) : [];
      } catch (e: any) {
        d.problems = [];
        d.error = `validator failed: ${String(e?.message || e).slice(0, 300)}`;
      }
      d.complete = d.problems.length === 0;
      saveDebrief();
      const r = { accepted: d.complete, problems: d.problems };
      return { content: [{ type: "text", text: cap(JSON.stringify(r)) + (d.complete ? " Done: stop here." : "") }], details: r };
    },
  });

  let turns = 0;
  const limit = maxTurns ? maxTurns + 2 : 0;
  const nudgeOnSettle = Boolean(maxTurns || withholdFinal);
  let proseNudges = 0;
  const askFinal = "Now call submit_forecast with your final answer. Include any remaining forecast cells and required summary fields; previously accepted cells are retained.";
  // The run of replies that failed or were cut off, and how the last reply ended.
  let dead = 0;
  let last: { stop?: string; error?: string; refusal?: boolean } = {};
  let overflow: string | null = null;   // pi could not mend a full context
  let fatal: string | null = null;      // the call cannot go on: fatal.json says why

  function fail(error: string) {
    if (fatal) return;
    fatal = error;
    writeFileSync(`${OUT}/fatal.json`, JSON.stringify({ t: Date.now(), error, turns, received: received.size, of: allowed.size,
      last_stop: last.stop || null, last_error: last.error ? cap(last.error, 600) : null,
      last_refused: !!last.refusal, refusals: stats.refusals }, null, 1));
    pi.setActiveTools([]);
  }

  pi.on("session_start", async () => {
    if (debrief) pi.setActiveTools(pi.getActiveTools().filter((t) => t !== debrief.tool.name));
    if (withholdFinal) offer();
  });

  // Anthropic post-compaction & history-rewrite protection (layer 1):
  // Remove signed `thinking` / `redacted_thinking` blocks from retained
  // Anthropic assistant messages whose prefix was rewritten by compaction or
  // `context_edit`. Leaves ordinary history, post-compaction assistant turns,
  // and all non-Anthropic providers completely untouched.
  pi.on("context", async (event: any, ctx: any) => {
    if (!isAnthropicMessagesModel(ctx?.model)) return;
    const messages: any[] = Array.isArray(event?.messages) ? event.messages : [];
    if (!messages.length) return;
    const { invalidatedIds, projectedAssistantIds } = invalidatedAnthropicAssistants(ctx?.sessionManager);
    if (!invalidatedIds.size) return;

    let assistantIdx = 0;
    let changed = false;
    const updated = messages.map((m: any) => {
      if (m?.role !== "assistant") return m;
      const entryId = projectedAssistantIds[assistantIdx++];
      if (!entryId || !invalidatedIds.has(entryId) || !Array.isArray(m.content)) return m;
      if (!m.content.some(isThinkingContentBlock)) return m;
      changed = true;
      return { ...m, content: m.content.filter((b: any) => !isThinkingContentBlock(b)) };
    });
    return changed ? { messages: updated } : undefined;
  });

  // Anthropic post-compaction & history-rewrite protection (layer 2):
  // For any Anthropic Messages request using adaptive thinking, guarantee
  // `thinking.block_binding.prefix_mismatch_behavior = "drop_block"` and the
  // `thinking-binding-controls-2026-08-01` beta header (pi 1.10.0 only adds
  // these when model.compat.supportsMidConvoEffort is true, leaving older
  // built-in adaptive Claude models, custom models.json entries, or header
  // overrides exposed). Never modifies disabled thinking (rejected by
  // Anthropic), budget-based `type: "enabled"` thinking, or other providers.
  pi.on("before_provider_request", async (event: any, ctx: any) => {
    if (!isAnthropicMessagesModel(ctx?.model)) return;
    const payload = event?.payload;
    if (!payload || typeof payload !== "object" || Array.isArray(payload)) return;
    const thinking = payload.thinking;
    if (!thinking || typeof thinking !== "object" || thinking.type !== "adaptive") return;

    const currentBehavior = thinking.block_binding?.prefix_mismatch_behavior;
    const existingBetas: string[] = Array.isArray(payload.betas)
      ? payload.betas.filter((b: any): b is string => typeof b === "string" && b.trim().length > 0)
      : [];
    const hasBindingBeta = existingBetas.includes(ANTHROPIC_THINKING_BINDING_BETA);
    if (currentBehavior === "drop_block" && hasBindingBeta) return;

    return {
      ...payload,
      thinking: {
        ...thinking,
        block_binding: {
          ...(thinking.block_binding && typeof thinking.block_binding === "object" ? thinking.block_binding : {}),
          prefix_mismatch_behavior: "drop_block",
        },
      },
      betas: hasBindingBeta ? existingBetas : [...existingBetas, ANTHROPIC_THINKING_BINDING_BETA],
    };
  });

  // A refused answer call carries the whole call back ("Received arguments:"
  // and the arguments, re-indented): for cells that doubles a payload the model
  // has to send again anyway. The reasons stay; the echo goes. Under
  // flat_context a submit_cells call that was not run (refused by pi, or cut
  // off) is emptied in the conversation, and its result says so.
  pi.on("message_end", async (event: any) => {
    const m = event.message;
    if (m?.role !== "toolResult" || !m.isError || !submitTools.includes(m.toolName)) return;
    const text = (m.content || []).map((c: any) => (c.type === "text" ? c.text : "")).join("");
    const at = text.indexOf("\n\nReceived arguments:\n");
    const echoed = text.startsWith("Validation failed") && at >= 0;
    const emptied = !!flat && m.toolName === "submit_cells" && !ran.has(m.toolCallId) && !text.includes(EMPTIED);
    if (!echoed && !emptied) return;
    const said = echoed
      ? `${cap(text.slice(0, at), 4000)}\n\nNothing in this call was saved. Call ${m.toolName} again with this fixed` +
        (m.toolName === "submit_cells" ? ", in smaller pieces if it was too large." : ".")
      : text;
    return { message: { ...m, content: [{ type: "text" as const, text: said + (emptied ? ` ${EMPTIED}` : "") }] } };
  });

  // flat_context, at the end of a turn:
  //   1. Flush 1-turn-delayed toolResult edits (e.g. get_cells) from prior turns.
  //   2. Prune submit_cells calls: unrun/invalid/unknown/resend calls are cut
  //      immediately; accepted deliveries stay whole for `keepLast` turns
  //      (default 1) and are pruned when a newer delivery arrives.
  //   3. Queue any new toolResult edits from this turn (pruned at next turn end).
  //   4. Compact to the ledger if the provider's token count nears the window.
  // With keep_last=0, each reply is edited once before the next request and
  // never again, preserving a strict byte-identical prefix for prompt caching.
  function flatten(event: any, ctx: any, willReset: boolean) {
    const m = event.message;
    if (!flat || m?.role !== "assistant" || m.stopReason === "error" || m.stopReason === "aborted") return [];
    const out: any[] = [];
    const content = Array.isArray(m.content) ? m.content : [];
    const toolResults = Array.isArray(event.toolResults) ? event.toolResults : [];
    const toolResultEntryIds = Array.isArray(event.toolResultEntryIds) ? event.toolResultEntryIds : [];
    const u = m.usage || {};
    const used = u.totalTokens || (u.input || 0) + (u.output || 0) + (u.cacheRead || 0) + (u.cacheWrite || 0);
    const results = toolResults.reduce((n: number, r: any) =>
      n + (r.content || []).reduce((k: number, c: any) => k + (c.type === "text" ? c.text.length : (c.type === "image" ? IMAGE_EQUIV_CHARS : 0)), 0), 0);
    const window = ctx?.model?.contextWindow || 0;
    const at = flat.compact_at || (window > 0 ? Math.max(window / 2, window - (ctx.model.maxTokens || 0) - RESULT_ROOM) : 0);
    // Only between a tool call and the model's next reply: the kept turn must
    // end in a tool result for the run to go on from it.
    const tokenCompact = !!(at && event.messageEntryId && toolResults.length && used + Math.ceil(results / 3) > at);
    const willCompact = tokenCompact || (willReset && !!event.messageEntryId && toolResults.length > 0);

    // 1. Prior-turn delayed toolResult edits (e.g. get_cells): flush now unless
    //    compaction is about to drop everything before this turn anyway.
    if (willCompact) {
      pendingResultEdits.length = 0;
      pendingCallEdits.length = 0;
    } else {
      while (pendingResultEdits.length) {
        const edit = pendingResultEdits.shift()!;
        out.push({ type: "context_edit", targetId: edit.targetId, replacement: { content: [{ type: "text", text: edit.text }] } });
      }
    }

    // 2. This turn's submit_cells calls.
    const mine = (b: any) => b.type === "toolCall" && b.name === "submit_cells";
    const callBlocks = content.filter(mine);
    const editableBlocks = callBlocks.filter((b: any) => ran.get(b.id)?.mode !== "keep");
    if (event.messageEntryId && editableBlocks.length) {
      const fullEditedContent = content.map((b: any) => {
        if (!mine(b)) return b;
        const act = ran.get(b.id);
        if (act?.mode === "keep") return b;
        return { ...b, arguments: { forecasts: act ? act.forecasts : [] } };
      });
      const hasDelivery = editableBlocks.some((b: any) => ran.get(b.id)?.mode === "delivery");
      const hasImmediate = editableBlocks.some((b: any) => ran.get(b.id)?.mode !== "delivery");
      if (hasDelivery && keepLast > 0) {
        // If this same turn also had an unrun/invalid/resend call, prune that
        // call immediately while keeping the accepted delivery call whole.
        if (hasImmediate) {
          const partialContent = content.map((b: any) => {
            if (!mine(b)) return b;
            const act = ran.get(b.id);
            if (act?.mode === "keep" || act?.mode === "delivery") return b;
            return { ...b, arguments: { forecasts: act ? act.forecasts : [] } };
          });
          out.push({ type: "context_edit", targetId: event.messageEntryId, replacement: { content: partialContent } });
        }
        pendingCallEdits.push({ targetId: event.messageEntryId, replacement: { content: fullEditedContent } });
        while (pendingCallEdits.length > keepLast) {
          const old = pendingCallEdits.shift()!;
          out.push({ type: "context_edit", targetId: old.targetId, replacement: old.replacement });
        }
      } else {
        out.push({ type: "context_edit", targetId: event.messageEntryId, replacement: { content: fullEditedContent } });
      }
    }
    for (const b of callBlocks) ran.delete(b.id);

    // 3. Queue this turn's delayed toolResult edits (pruned at next turn end).
    if (toolResults.length === toolResultEntryIds.length) {
      for (let i = 0; i < toolResults.length; i++) {
        const cid = toolResults[i]?.toolCallId;
        if (cid && pruneResults.has(cid)) {
          pendingResultEdits.push({
            targetId: toolResultEntryIds[i],
            text: pruneResults.get(cid)!,
          });
          pruneResults.delete(cid);
        }
      }
    }
    pruneResults.clear();

    // 4. Token-threshold compaction.
    if (tokenCompact) {
      out.push({ type: "compaction", summary: ledger(), firstKeptEntryId: event.messageEntryId,
        details: { by: "fri-forecaster", tokens: used, received: received.size, of: allowed.size } });
    }
    return out;
  }

  // Whenever pi compacts on its own account (its threshold, or a reply the
  // context cut short), the summary is the ledger too: always under
  // flat_context, and for any call once pi's own summary has failed in it. pi's
  // summary call sends the whole conversation to the model with a 13k output
  // cap that reasoning shares; on 2026-12-03 it failed both times it was tried.
  let ownFailed = false;    // pi's own compaction has failed in this call
  let rescueDue = false;    // ...on its threshold: the next turn's end compacts to the ledger
  let rescues = 0;          // ...on a full context: ledger compactions made at the settle, this run of failures
  pi.on("session_before_compact", async (event: any) => {
    if (!flat && !ownFailed) return;
    return { compaction: { summary: ledger(), firstKeptEntryId: event.preparation.firstKeptEntryId,
      tokensBefore: event.preparation.tokensBefore, details: { by: "fri-forecaster", reason: event.reason } } };
  });

  // pi could not compact. Its own summary failing is mended with the ledger, for
  // any caller: at the next turn's end when it was the threshold, at the settle
  // when the context was already full (once; after that nothing a nudge can mend).
  pi.on("session_compact_failed", async (event: any) => {
    if (event.aborted) return;
    if (!event.fromExtension) {
      ownFailed = true;
      if (event.reason !== "overflow") rescueDue = true;
    }
    if (event.reason === "overflow") overflow = event.errorMessage || "context overflow recovery failed";
  });

  // The model as pi resolved it, once, for the driver (model.json): a model
  // pi does not know takes the limits of its provider's default model, and one
  // that a models.json defines without limits takes 128,000 and 16,384.
  let modelSaved = false;
  function saveModel(ctx: any) {
    if (modelSaved || !ctx?.model) return;
    modelSaved = true;
    const m = ctx.model;
    writeFileSync(`${OUT}/model.json`, JSON.stringify({ provider: m.provider, id: m.id, api: m.api,
      context_window: m.contextWindow ?? null, max_tokens: m.maxTokens ?? null, reasoning: !!m.reasoning }, null, 1));
  }

  // Raw provider stream diagnostics: pi-ai drops Anthropic's `stop_details.category`
  // inside mapStopReason() and skips `input_transformations` diagnostics when a
  // turn throws on refusal/error. Subscribing to `provider_stream_event` captures
  // both without patching pi, writing NDJSON records to stream_diagnostics.jsonl
  // (which harness.py folds into events.jsonl and surfaces in usage).
  type StreamMeta = {
    provider?: string;
    api?: string;
    model?: string;
    response_id?: string;
    response_model?: string;
    stop_reason?: string;
    stop_details?: any;
    input_transformations?: any[];
    flushed: boolean;
  };
  let responseSeq = 0;
  let streamMeta: StreamMeta | null = null;
  function writeStreamDiagnostic(rec: Record<string, any>) {
    appendFileSync(`${OUT}/stream_diagnostics.jsonl`, JSON.stringify({
      type: "provider_stream_diagnostic",
      ts: new Date().toISOString(),
      ...rec,
    }) + "\n");
  }
  function extractStopCategory(sd: any): string | null {
    if (!sd || typeof sd !== "object") return null;
    if (typeof sd.category === "string" && sd.category) return sd.category;
    if (typeof sd.type === "string" && sd.type && sd.type !== "refusal") return sd.type;
    return null;
  }
  function flushStreamMeta(sm: StreamMeta, extra?: Record<string, any>) {
    sm.flushed = true;
    const sd = sm.stop_details ?? null;
    const rec: Record<string, any> = {
      reply: responseSeq + 1,
      provider: sm.provider ?? null,
      api: sm.api ?? null,
      model: sm.response_model ?? sm.model ?? null,
      response_id: sm.response_id ?? extra?.response_id ?? null,
      stop_reason: sm.stop_reason ?? extra?.raw_stop_reason ?? null,
    };
    if (sd != null) {
      rec.stop_details = sd;
      const cat = extractStopCategory(sd);
      if (cat) rec.stop_details_category = cat;
      if (typeof sd === "object" && typeof sd.explanation === "string" && sd.explanation) {
        rec.stop_details_explanation = sd.explanation;
      }
    }
    if (sm.input_transformations && sm.input_transformations.length > 0) {
      rec.input_transformations = sm.input_transformations;
    }
    if (extra?.diagnostics && extra.diagnostics.length > 0) {
      rec.diagnostics = extra.diagnostics;
    }
    if (extra?.error_message) rec.error_message = extra.error_message;
    if (extra?.refusal !== undefined) rec.refusal = extra.refusal;
    writeStreamDiagnostic(rec);
  }

  pi.on("provider_stream_event", async (event: any) => {
    const raw = event?.data;
    if (!raw || typeof raw !== "object") return;
    if (raw.type === "message_start") {
      const msg = raw.message || {};
      const transforms = Array.isArray(msg.input_transformations) && msg.input_transformations.length
        ? msg.input_transformations : undefined;
      streamMeta = {
        provider: event.provider,
        api: event.api,
        model: event.model,
        response_id: typeof msg.id === "string" ? msg.id : undefined,
        response_model: typeof msg.model === "string" ? msg.model : undefined,
        input_transformations: transforms,
        flushed: false,
      };
      return;
    }
    if (raw.type === "message_delta") {
      if (!streamMeta) {
        streamMeta = { provider: event.provider, api: event.api, model: event.model, flushed: false };
      }
      if (Array.isArray(raw.input_transformations) && raw.input_transformations.length) {
        streamMeta.input_transformations = raw.input_transformations;
      }
      const delta = raw.delta || {};
      if (typeof delta.stop_reason === "string" && delta.stop_reason) {
        streamMeta.stop_reason = delta.stop_reason;
      }
      if (delta.stop_details != null) {
        streamMeta.stop_details = delta.stop_details;
      }
      const isRefusalStop = REFUSAL_STOPS.has(String(streamMeta.stop_reason || "").toLowerCase().split(".").pop()!);
      if (streamMeta.stop_details != null || isRefusalStop || (streamMeta.input_transformations?.length || 0) > 0) {
        flushStreamMeta(streamMeta, isRefusalStop ? { refusal: true } : undefined);
      }
      return;
    }
    if (Array.isArray(raw.choices)) {
      if (!streamMeta) {
        streamMeta = { provider: event.provider, api: event.api, model: event.model, flushed: false };
      }
      if (typeof raw.id === "string" && raw.id && !streamMeta.response_id) {
        streamMeta.response_id = raw.id;
      }
      for (const ch of raw.choices) {
        const fr = ch?.finish_reason;
        if (typeof fr === "string" && REFUSAL_STOPS.has(fr.toLowerCase().split(".").pop()!)) {
          streamMeta.stop_reason = fr;
          if (!streamMeta.flushed) flushStreamMeta(streamMeta, { refusal: true });
        }
      }
      return;
    }
    if (Array.isArray(raw.candidates)) {
      if (!streamMeta) {
        streamMeta = { provider: event.provider, api: event.api, model: event.model, flushed: false };
      }
      for (const cand of raw.candidates) {
        const fr = cand?.finishReason;
        if (typeof fr === "string" && REFUSAL_STOPS.has(fr.toLowerCase().split(".").pop()!)) {
          streamMeta.stop_reason = fr;
          streamMeta.stop_details = { finishReason: fr, ...(cand.safetyRatings ? { safetyRatings: cand.safetyRatings } : {}) };
          if (!streamMeta.flushed) flushStreamMeta(streamMeta, { refusal: true });
        }
      }
    }
  });

  pi.on("turn_end", async (event: any, ctx: any) => {
    const m = event?.message || {};
    const sm = streamMeta;
    streamMeta = null;
    const msgRefusal = isRefusal(m);
    const msgDiags = Array.isArray(m.diagnostics) ? m.diagnostics : [];
    const hasTransformDiag = msgDiags.some((d: any) => d?.type === "anthropic_input_transformations");
    if ((!sm || !sm.flushed) && (msgRefusal || sm?.stop_details != null || (sm?.input_transformations?.length || 0) > 0 || hasTransformDiag)) {
      const target: StreamMeta = sm || {
        provider: ctx?.model?.provider,
        api: ctx?.model?.api,
        model: ctx?.model?.id,
        flushed: false,
      };
      flushStreamMeta(target, {
        response_id: m.responseId ?? null,
        raw_stop_reason: m.rawStopReason ?? null,
        error_message: m.errorMessage ? cap(String(m.errorMessage), 500) : undefined,
        diagnostics: msgDiags.length ? msgDiags : undefined,
        refusal: msgRefusal || undefined,
      });
    }
    responseSeq += 1;
    last = { stop: m.stopReason, error: m.errorMessage, refusal: msgRefusal };
    const errored = m.stopReason === "error" || m.stopReason === "aborted";
    // A reply the provider refused is not a turn the model took: it is bounded
    // by DEAD_LIMIT, not by max_turns.
    if (!errored) turns += 1;
    // A failed reply is not struck here: pi shows every failed attempt to
    // turn_end and only then makes its own retries (three, 2s, 4s and 8s
    // apart), so a strike a failure would end a call on a 429 or 529 that pi
    // was about to ride out. agent_before_settle strikes it, once pi has given up.
    if (m.stopReason === "length") dead += 1;
    else if (!errored) { dead = 0; overflow = null; rescues = 0; }
    if ((event.toolResults || []).length > 0) proseNudges = 0;
    saveModel(ctx);
    const pre = fatal ? [] : flatten(event, ctx, !!(rescueDue || resetDue));
    // The ledger in place of the conversation, for one of two reasons: pi's own
    // compaction failed, or (flat_context) call after call made no progress,
    // which the conversation itself teaches once it holds enough of them.
    if (!fatal && (rescueDue || resetDue) && !errored && event.messageEntryId && (event.toolResults || []).length) {
      const reason = resetDue ? (resetReason || `${STRIKE_LIMIT} submit_cells calls in a row delivered nothing`) : "pi's compaction failed";
      rescueDue = resetDue = false;
      resetReason = "";
      if (!pre.some((e: any) => e.type === "compaction")) {
        pre.push({ type: "compaction", summary: ledger(), firstKeptEntryId: event.messageEntryId,
          details: { by: "fri-forecaster", reason, received: received.size, of: allowed.size } });
      }
    }
    const reply = (r?: { entries?: any[]; continue?: boolean }) =>
      pre.length || r ? { entries: [...pre, ...(r?.entries || [])], ...(r?.continue ? { continue: true } : {}) } : undefined;
    if (fatal) return;
    if (phase === "forecast" && finalDone) {
      if (!debrief) { phase = "done"; return reply(); }
      phase = "debrief";
      pi.setActiveTools([debrief.tool.name]);
      saveDebrief();
      return reply({ entries: [say(debrief.prompt)], continue: true });
    }
    if (phase === "debrief") {
      d.attempts += 1;
      const called = debriefCalled;
      debriefCalled = false;
      if (!called) d.problems = [`${debrief.tool.name} was not called`];
      saveDebrief();
      if (d.complete || d.attempts >= 1 + (debrief.retries ?? 1)) {
        phase = "done";
        pi.setActiveTools([]);
        return reply();
      }
      // Not called (prose, or a refusal, which cannot continue from here): the
      // run is settling, and agent_before_settle asks again.
      if (!called) return reply();
      return reply({ entries: [say(`Call ${debrief.tool.name} again with what is still missing or wrong (entries you already sent are kept), fixing: ${d.problems.join("; ").slice(0, 4000)}`)], continue: true });
    }
    if (phase === "forecast" && !finalDone && struckOut) {
      // flat_context: the ledger did not end the no-progress calls. More of them would not.
      fail(struckOutReason || `${STRIKE_LIMIT} submit_cells calls in a row delivered nothing (no cells, or cells without values), again after ` +
        `the conversation was replaced by the ledger (${stats.empty_calls} such calls in all)`);
      ctx?.abort?.();
      return reply();
    }
    if (phase === "forecast" && !finalDone && dead >= DEAD_LIMIT) {
      // Cut off again and again with tool calls in the reply, pi goes on by
      // itself and agent_before_settle is never asked: stop the run here.
      fail(`${dead} replies in a row failed or were cut off at the output limit` + (last.error ? `; the last error: ${cap(last.error, 300)}` : ""));
      ctx?.abort?.();
      return reply();
    }
    if (phase === "forecast" && maxTurns) {
      if (turns >= limit) { pi.setActiveTools([]); return reply(); }
      if (turns >= maxTurns - 1) {
        forcing = true;
        pi.setActiveTools(["submit_forecast"]);
        return reply({ entries: [say(askFinal)], continue: true });
      }
    }
    return reply();
  });

  // A reply in prose (no tool call, or a provider refusal) ends pi's run; in the
  // debrief, and under max_turns, nudge instead. Not when a nudge cannot help:
  // the context is full and pi could not make room, or the last DEAD_LIMIT
  // replies all failed. Then the call stops and fatal.json says why.
  pi.on("agent_before_settle", async () => {
    if (fatal || phase === "done") return;
    // pi's own retries are spent by now: a run that ended in an error is a strike.
    if (last.stop === "error" || last.stop === "aborted") dead += 1;
    if (last.refusal) { stats.refusals += 1; saveStats(); }
    // Only while the answer is still owed: after it, the debrief has its own
    // bound (its attempts), and a call that delivered is not a failed one.
    if (phase === "forecast" && !finalDone) {
      const full = overflow || (last.stop === "error" && OVERFLOW.test(last.error || ""));
      if (full && rescues < 1) {
        // One try of our own before giving up: everything goes but the ledger.
        rescues += 1;
        overflow = null;
        rescueDue = false;
        pendingCallEdits.length = 0;
        pendingResultEdits.length = 0;
        return { entries: [{ type: "compaction" as const, summary: ledger(), firstKeptEntryId: null,
          details: { by: "fri-forecaster", reason: "the context is full", received: received.size, of: allowed.size } }], continue: true };
      }
      if (full) {
        fail(`the context is full and could not be compacted: ${overflow || cap(last.error || "", 300)}`);
        return;
      }
      if (dead >= DEAD_LIMIT) {
        fail(`${dead} replies in a row failed or were cut off at the output limit` +
          (last.refusal ? " (the last was refused by the provider)" : "") + (last.error ? `; the last error: ${cap(last.error, 300)}` : ""));
        return;
      }
      // flat_context: a reply the provider refused is not asked for again over
      // the same conversation (Anthropic: reset the context, do not retry).
      // Everything goes but the ledger; a refusal with no cells received since
      // the last such reset is a strike like any failed reply, nudged, and
      // DEAD_LIMIT in a row stop the call above. Not past the turn limit: there
      // the model has been asked for its final answer, and the ledger would ask
      // for cells with a tool that is no longer offered.
      if (flat && last.refusal && !forcing && !(maxTurns && turns >= limit) && mayReset(resets.refusals)) {
        stats.refusal_resets += 1;
        saveStats();
        rescueDue = resetDue = false;
        resetReason = "";
        pendingCallEdits.length = 0;
        pendingResultEdits.length = 0;
        return { entries: [{ type: "compaction" as const, summary: ledger(), firstKeptEntryId: null,
          details: { by: "fri-forecaster", reason: "the provider refused the reply", received: received.size, of: allowed.size } }], continue: true };
      }
    }
    if (phase === "debrief") return { entries: [say(`Now call ${debrief.tool.name} with the debrief.`)], continue: true };
    if (phase !== "forecast" || finalDone || !nudgeOnSettle || (maxTurns && turns >= limit) || forcing) return;
    if (!maxTurns && last.stop !== "length" && last.stop !== "error" && last.stop !== "aborted") {
      if (proseNudges >= DEAD_LIMIT) return;
      proseNudges += 1;
    }
    const missingCover = uncovered();
    const miss = missing().length;
    // Cut off at the output limit: asked for the final answer now, a model
    // gives up what it has not delivered (2026-12-03: 609 components, after
    // one reply of 128k tokens of reasoning and no call).
    const cut = last.stop === "length" && unlocked()
      ? "Your last reply was cut off at the output limit, so nothing in it was received. " +
        (spec.tools.submit_cells && miss
          ? `Go on in smaller pieces: call submit_cells with fewer cells per call (${miss} still missing), and submit_forecast once they are delivered.`
          : "Call submit_forecast with your final answer, kept short.")
      : null;
    // flat_context: with cells still owed, a reply without a call is not the
    // end of the delivery. Asked for the final answer here, the model wrote one
    // that gave up 1,400 cells (2026-12-04).
    const owed = flat && spec.tools.submit_cells && miss && unlocked()
      ? `${miss} of ${allowed.size} cells are still missing. Go on delivering them with submit_cells, whole cells and a few per call ` +
        "(each result lists what is missing next); call submit_forecast once, when nothing is missing."
      : null;
    return { entries: [say(cut || owed || (unlocked()
      ? "Now call submit_forecast with your final answer."
      : `Keep researching with the tools: submit_forecast is offered after ${minResearch} tool calls have returned (${counted()} so far)` +
        (missingCover.length ? ` and after a web_search with recent_days on each of: ${missingCover.join(", ")}` : "") + "."))], continue: true };
  });
}
