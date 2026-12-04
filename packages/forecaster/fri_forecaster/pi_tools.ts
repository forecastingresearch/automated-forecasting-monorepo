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
//   max_turns          the turn limit: from the last turn, only
//                      submit_forecast is offered and the model is asked for it
//                      in words, for up to two more turns; then no tools. Also
//                      turns a reply in prose into a nudge to research or submit
//   flat_context       true or {carry?: [cell fields], carry_chars?: characters,
//                      compact_at?: tokens}: for a call that delivers more than
//                      a context holds (EEAI's economy model, 2026-12-03). Once
//                      a turn is over, each cell of its submit_cells calls is
//                      cut down in the conversation to its key fields, its
//                      `carry` fields (a rationale, say) and whatever else the
//                      cell schema requires, so the call stays within the
//                      tool's schema (each result says so, and what was
//                      received; the cells are on disk, whole). Never to
//                      {forecasts: []}: a model that reads its own deliveries
//                      as empty calls starts to make them (2026-12-04, 54 of
//                      70). A call that delivers nothing (no cells, or cells
//                      with their key fields only) is refused, and
//                      STRIKE_LIMIT of them in a row, or a reply the provider
//                      refused, replace the conversation with the ledger
//                      (below) and go on, while cells keep arriving and at
//                      most RESET_LIMIT times each; after that the call
//                      stops. A reply in prose is answered with what is still
//                      missing, not with a request for the final answer.
//                      Compaction is ours, without a model call: the prompt
//                      again (prompt.txt) and a ledger of what is received and
//                      missing, plus the `carry` fields of the received cells,
//                      `carry_chars` characters of them per field (default
//                      CARRY_CHARS; past that the longest are shortened to one
//                      length, none is dropped). It runs when the provider's
//                      own token counts near the window (or pass
//                      `compact_at`), and whenever pi compacts on its own
//                      account, so pi's summary call, which can fail, is never
//                      made. flat.json counts the refused calls, the refused
//                      replies and the resets
//   debrief            {tool: {name, description, parameters}, prompt, retries,
//                      validator?: {file, function, kwargs}}: after the final
//                      answer, one more user turn offering only the debrief
//                      tool; deliveries merge, the validator's problems go back
//                      for up to `retries` more tries; written to debrief.json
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
// PINNED_PI_VERSION; package.json: @earendil-works/pi-coding-agent 0.99.2).
//
// Tools: the research tools shell out to the Python implementations
// (tools.py, via tool_cli.py) so every harness shares one search
// stack; submit_cells appends pieces to pieces.jsonl; submit_forecast writes
// final.json. The driver merges them.
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";
import { execFileSync } from "node:child_process";
import { appendFileSync, readFileSync, writeFileSync } from "node:fs";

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
const flat: { carry?: string[]; carry_chars?: number; compact_at?: number } | null =
  spec.flat_context ? (typeof spec.flat_context === "object" ? spec.flat_context : {}) : null;
const carry: string[] = Array.isArray(flat?.carry) ? flat!.carry! : [];
// flat_context: the ledger's room for each carried field, in characters, and
// for any one cell's text within it.
const CARRY_CHARS = 60000;
const CARRY_ITEM_CHARS = 2000;
const carryChars = Number(flat?.carry_chars) > 0 ? Math.floor(Number(flat!.carry_chars)) : CARRY_CHARS;
// flat_context: submit_cells calls in a row that may deliver nothing before the
// conversation is replaced by the ledger; and how many times that, or the reset
// after a refused reply, is tried in one call (each needs cells received since
// the one before: a reset that changed nothing is not made twice).
const STRIKE_LIMIT = 3;
const RESET_LIMIT = 3;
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
const py = (tool: string, args: any) => runPy([tool, JSON.stringify(args)]);
// A debrief can outgrow one argv string (128 KB on Linux): it goes on stdin.
const validated = (value: any): string[] =>
  (runPy(["validate"], JSON.stringify({ ...debrief.validator, value })).problems || []).map(String);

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

// flat_context: what is left of a delivered cell in the conversation. Its key
// fields, the carried ones, and whatever else the tool's schema requires of a
// cell: what stands there is then still a call the schema allows, which a
// provider may hold the conversation's earlier calls to (Gemini). A dashboard
// whose cells are to shrink requires only their key fields (EEAI).
const cellRequired: string[] = spec.tools.submit_cells?.parameters?.properties?.forecasts?.items?.required
  || spec.cell_schema?.required || [];
const shownFields = [...new Set([...keyFields, ...carry, ...cellRequired])];
const shorten = (f: any) => Object.fromEntries(Object.entries(f).filter(([k]) => shownFields.includes(k)));
// ...and a cell that is nothing but its key: no field beyond the key fields
// holds anything. A carried field is a value like any other: a cell may be
// its rationale and nothing else (EEAI's {question_id, rationale}), and that is
// also how it still reads once cut down, so sending it again changes nothing.
const blank = (v: any) => v == null || (typeof v === "string" && !v.trim()) ||
  (typeof v === "object" && !Object.keys(v).length);
const bare = (f: any) => !Object.entries(f).some(([k, v]) => !keyFields.includes(k) && !blank(v));
const ticked = (names: string[]) => names.map((k) => `\`${k}\``).join(", ");
// Said in the result of every submit_cells call that was run: the note is in
// the result, not in the arguments, which stay a call the model could have made.
const CUT = `The harness now cuts this call's cells in the conversation down to ${ticked(shownFields)} to save room.`;
const SHORTENED = `${CUT} They were sent whole, and what was accepted is saved on disk whole and need not be sent again: ` +
  "every call you make must still carry whole cells.";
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
      ? " What you delivered with submit_cells is saved on disk: it is not shown again and need not be sent again." : ""),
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
// run, by tool call id (null: the call delivered nothing and stays as sent).
const ran = new Map<string, any[] | null>();
let strikes = 0;         // submit_cells calls in a row that delivered nothing
let struckOut = false;   // ...STRIKE_LIMIT of them, with no reset left: the call stops at the turn's end
let resetDue = false;    // ...or with one: the turn's end replaces the conversation with the ledger
// Counted for the driver (flat.json), and to bound the resets: `at` is how many
// cells were received when the last one was made.
const stats = { empty_calls: 0, empty_call_resets: 0, refusals: 0, refusal_resets: 0 };
const resets = { strikes: { n: 0, at: -1 }, refusals: { n: 0, at: -1 } };
const saveStats = () => { if (flat) writeFileSync(`${OUT}/flat.json`, JSON.stringify(stats, null, 1)); };
function mayReset(r: { n: number; at: number }) {
  if (r.n >= RESET_LIMIT || (r.n > 0 && received.size <= r.at)) return false;
  r.n += 1;
  r.at = received.size;
  return true;
}

// flat_context: a submit_cells call with nothing in it. An error, and without
// the sentence about what is saved: answered like a delivery, it is one more
// example of a call that "worked" (2026-12-04).
function nothing(id: string, cells: number) {
  ran.set(id, null);
  stats.empty_calls += 1;
  // Not while a reset is already due at this turn's end: the calls of one
  // reply are answered together, and those after the third would count
  // against a ledger the model has not read yet.
  if (!resetDue && !struckOut) strikes += 1;
  let then = "";
  if (strikes >= STRIKE_LIMIT) {
    strikes = 0;
    if (mayReset(resets.strikes)) {
      resetDue = true;
      stats.empty_call_resets += 1;
      then = ` That is ${STRIKE_LIMIT} such calls in a row: the conversation is now replaced by a note of your progress.`;
    } else {
      struckOut = true;
      then = ` That is ${STRIKE_LIMIT} such calls in a row again: the call stops here.`;
    }
  }
  saveStats();
  const miss = missing();
  return refuse({
    error: `${NOTHING}: ` + (cells ? `its ${cells} cell(s) held only ${ticked(keyFields)} and no values` : "`forecasts` was empty") +
      ". Earlier submit_cells calls look short in this conversation only because the harness cuts them down once they are accepted: " +
      "each was sent with whole cells. Call submit_cells again with whole cells, every field the task asks for, for what is still missing." + then,
    accepted: 0, received: received.size, of: allowed.size, missing: miss.length, missing_first: miss.slice(0, 20) });
}

export default function (pi: ExtensionAPI) {
  const research_tools: string[] = spec.research_tools;
  const submitTools = [...(spec.tools.submit_cells ? ["submit_cells"] : []), "submit_forecast"];
  const offer = () => pi.setActiveTools(unlocked() || !withholdFinal ? [...research_tools, ...submitTools] : research_tools);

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
  if (spec.tools.submit_cells) pi.registerTool({
    name: "submit_cells", label: "submit_cells",
    description: spec.tools.submit_cells.description,
    parameters: paramsOf("submit_cells", Type.Object({ forecasts: cells })),
    async execute(id, params: any) {
      if (!unlocked()) return notYet("submit_cells");
      const sent: any[] = Array.isArray(params.forecasts) ? params.forecasts : [];
      // flat_context: a cell that is only its key is not a delivery. It is what
      // the model reads of its earlier calls, sent back (2026-12-04).
      const empty = flat ? sent.filter((f) => f && typeof f === "object" && bare(f)) : [];
      if (flat && empty.length === sent.length) return nothing(id, sent.length);
      const taken: any[] = [];
      for (const f of sent) {
        if (f && typeof f === "object" && allowed.has(keyOf(f)) && !empty.includes(f)) {
          received.set(keyOf(f), f);
          taken.push(f);
        }
      }
      const n = taken.length;
      // flat_context: what the turn's end leaves of the call. With nothing
      // accepted (no key that was asked for), the keys it sent, and an error:
      // never an empty call that reads as a delivery.
      const none = !!flat && !n;
      if (flat) {
        ran.set(id, (n ? taken : sent.filter((f) => f && typeof f === "object")).map(shorten));
        if (n) strikes = 0;
      }
      // The cells without values are not written among the pieces: the driver
      // takes the last cell written for a key, and would take an empty one.
      appendFileSync(`${OUT}/pieces.jsonl`, JSON.stringify({ t: Date.now(), accepted: n,
        forecasts: empty.length ? sent.filter((f) => !empty.includes(f)) : params.forecasts,
        ...(empty.length ? { without_values: empty.map(keyOf) } : {}) }) + "\n");
      const miss = missing();
      const r = { accepted: n, received: received.size, of: allowed.size, missing: miss.length, missing_first: miss.slice(0, 20),
        ...(empty.length ? { not_accepted_without_values: empty.map(keyOf).slice(0, 20) } : {}) };
      if (none) {
        return { content: [{ type: "text" as const, text: JSON.stringify({ error: "None of this call's cells was accepted: " +
          "their keys are not among those asked for (missing_first has the next ones that are).", ...r }) + ` ${CUT}` }], details: r, isError: true };
      }
      return { content: [{ type: "text", text: JSON.stringify(r) + (flat ? ` ${SHORTENED}` : "") }], details: r };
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
      // that is only its key (what the model reads of its deliveries) would
      // replace a delivered one with nothing. Such cells are left out.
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
  let phase: "forecast" | "debrief" | "done" = "forecast";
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
    const emptied = !!flat && m.toolName === "submit_cells" && ![EMPTIED, NOTHING, CUT].some((said) => text.includes(said));
    if (!echoed && !emptied) return;
    const said = echoed
      ? `${cap(text.slice(0, at), 4000)}\n\nNothing in this call was saved. Call ${m.toolName} again with this fixed` +
        (m.toolName === "submit_cells" ? ", in smaller pieces if it was too large." : ".")
      : text;
    return { message: { ...m, content: [{ type: "text" as const, text: said + (emptied ? ` ${EMPTIED}` : "") }] } };
  });

  // flat_context, at the end of a turn: its submit_cells calls are cut down
  // (each result has said so: SHORTENED, or EMPTIED for a call that was not
  // run), and if the conversation is near the window, it is compacted to the
  // ledger. One edit for each reply, made before the next request and never
  // again: what the provider has read, and cached, is never changed under it.
  // The provider's token counts are the measure: once a context is
  // edited pi estimates its size from characters, which reads a table of
  // numbers at a third of its tokens and reasoning at less.
  function flatten(event: any, ctx: any) {
    const m = event.message;
    if (!flat || m?.role !== "assistant" || m.stopReason === "error" || m.stopReason === "aborted") return [];
    const out: any[] = [];
    const content = Array.isArray(m.content) ? m.content : [];
    const mine = (b: any) => b.type === "toolCall" && b.name === "submit_cells";
    // A call that delivered nothing stays as it was sent (ran: null).
    if (event.messageEntryId && content.some((b: any) => mine(b) && ran.get(b.id) !== null)) {
      out.push({ type: "context_edit", targetId: event.messageEntryId, replacement: { content: content.map((b: any) =>
        mine(b) && ran.get(b.id) !== null ? { ...b, arguments: { forecasts: ran.get(b.id) || [] } } : b) } });
    }
    for (const b of content) if (mine(b)) ran.delete(b.id);
    const u = m.usage || {};
    const used = u.totalTokens || (u.input || 0) + (u.output || 0) + (u.cacheRead || 0) + (u.cacheWrite || 0);
    const results = (event.toolResults || []).reduce((n: number, r: any) =>
      n + (r.content || []).reduce((k: number, c: any) => k + (c.type === "text" ? c.text.length : 0), 0), 0);
    const window = ctx?.model?.contextWindow || 0;
    const at = flat.compact_at || (window > 0 ? Math.max(window / 2, window - (ctx.model.maxTokens || 0) - RESULT_ROOM) : 0);
    // Only between a tool call and the model's next reply: the kept turn must
    // end in a tool result for the run to go on from it.
    if (at && event.messageEntryId && (event.toolResults || []).length && used + Math.ceil(results / 3) > at) {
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

  pi.on("turn_end", async (event: any, ctx: any) => {
    const m = event?.message || {};
    last = { stop: m.stopReason, error: m.errorMessage, refusal: isRefusal(m) };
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
    saveModel(ctx);
    const pre = fatal ? [] : flatten(event, ctx);
    // The ledger in place of the conversation, for one of two reasons: pi's own
    // compaction failed, or (flat_context) call after call delivered nothing,
    // which the conversation itself teaches once it holds enough of them.
    if (!fatal && (rescueDue || resetDue) && !errored && event.messageEntryId && (event.toolResults || []).length) {
      const reason = resetDue ? `${STRIKE_LIMIT} submit_cells calls in a row delivered nothing` : "pi's compaction failed";
      rescueDue = resetDue = false;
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
      // flat_context: the ledger did not end the empty calls. More of them would not.
      fail(`${STRIKE_LIMIT} submit_cells calls in a row delivered nothing (no cells, or cells without values), again after ` +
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
        return { entries: [{ type: "compaction" as const, summary: ledger(), firstKeptEntryId: null,
          details: { by: "fri-forecaster", reason: "the provider refused the reply", received: received.size, of: allowed.size } }], continue: true };
      }
    }
    if (phase === "debrief") return { entries: [say(`Now call ${debrief.tool.name} with the debrief.`)], continue: true };
    if (phase !== "forecast" || finalDone || !maxTurns || turns >= limit || forcing) return;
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
